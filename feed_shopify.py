#!/usr/bin/env python3
"""[CHG-920] Feed Google e Meta letti da Shopify, con gli stessi codici dei feed di oggi (fonte Storeden).

Serve per il giorno dell'apertura: i feed devono passare ai link nuovi nello stesso momento dei domini.
Fino ad allora NON sostituisce i feed pubblicati: scrive in out/shopify/ e confronta.

Dati (Admin GraphQL, esportazione in blocco, solo lettura):
  - prodotti attivi: titolo, descrizione, marca (vendor), foto, varianti (codice, prezzo, prezzo barrato,
    giacenza, «continua a vendere» = su ordinazione, EAN, peso), metafield uc_scheda (numero Storeden,
    m² per confezione, giorni di consegna);
  - traduzioni di titolo e descrizione (translatableResourcesByIds) per en/fr/de/es.
Stesse regole di genera_feed.py: id = codice del prodotto, campioni / senza foto / prezzo 0 esclusi,
su ordinazione = backorder con data, Meta = «in stock» + quantità. Link: <dominio>/products/<handle>
(un mercato per dominio al passaggio). Il percorso di categoria (product_type, custom_label_1) e la
categoria Google si prendono dai feed di oggi per codice (seed/percorsi-<l>.json.gz, `percorsi`), così
non cambiano le campagne; per i prodotti nuovi la categoria Google si ricava dal titolo.

Uso:  python3 -I feed_shopify.py percorsi   salva i percorsi dai feed pubblicati di oggi
      python3 -I feed_shopify.py            scrive out/shopify/feed[-meta]-<l>.xml.gz e il confronto
      python3 -I feed_shopify.py --lingue it,en
      python3 -I feed_shopify.py chatgpt    rifà solo out/shopify/feed-chatgpt-<l>.csv dai feed già scritti"""
import argparse, datetime, gzip, hashlib, html, io, json, os, re, shutil, subprocess, sys, time, pathlib
from concurrent.futures import ThreadPoolExecutor
from xml.sax.saxutils import escape

QUI = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(QUI))
from catalogo_configuratori import Shopify  # noqa: E402
from genera_feed import categoria_google, pulisci_brand, spazi, testo, GIACENZA_MAX, GIORNI_SU_ORDINAZIONE, LINGUE  # noqa: E402

OUT = QUI / 'out' / 'shopify'
# [CHG-1221] foto del feed rifatte (almeno 500×500 px: Merchant Center non approva le più piccole dal 31/01/2027):
# pubblicate su Pages in out/foto-feed, conservate tra un giro e l'altro in stato/foto-feed (cache di GitHub Actions).
FOTO_OUT = QUI / 'out' / 'foto-feed'
FOTO_CACHE = QUI / 'stato' / 'foto-feed'
FOTO_MIN = 500
DIM = {}          # url foto → (larghezza, altezza), dall'esportazione
FOTO_FATTE = {}   # url foto originale → url della copia rifatta (o None se non si è potuta rifare)
CONTA_FOTO = {'scambiate': 0, 'rifatte': 0, 'non_rifatte': 0}
SEED = QUI / 'seed'
PAGES = 'https://cosmocolarusso-coder.github.io/uc-feed-google/'
LOCALE = {'en': 'en', 'fr': 'fr', 'de': 'de', 'es': 'es'}
# [CHG-1084] prezzi per paese: fuori dall'Italia il prezzo è quello che Shopify mostra in quel paese (IVA del paese e
# listino del mercato), letto con contextualPricing; .com (en) usa i Paesi Bassi come paese di riferimento.
PAESE = {'en': 'NL', 'fr': 'FR', 'de': 'DE', 'es': 'ES'}
# [CHG-1087] costo di spedizione per prodotto (g:shipping), all'estero: il negozio calcola a peso e per profilo, mentre le
# norme degli account Merchant Center sono a fasce di prezzo. Il valore nel feed vale più della norma dell'account.
# Tabelle = copia di assets/uc-sped.json del tema (profili veri di Shopify, shopify/tema-uc/sped_scheda.py tabelle):
# dopo ogni cambio di tariffe ricopiarla in seed/uc-sped.json. Paesi = quelli delle norme di ogni account.
PAESI_SPED = {'it': ['IT'], 'fr': ['FR', 'BE', 'NL'], 'de': ['DE', 'AT', 'BE', 'NL'], 'en': ['BE', 'NL'], 'es': ['ES']}
try:
    SPED = json.loads((SEED / 'uc-sped.json').read_text())
except (OSError, ValueError):
    SPED = None
# [CHG-1536] Italia: per Google il costo è uno solo per tutto il paese (region e postal_code non valgono per l'Italia), quindi
# si dichiara quello del continente, giusto per 96 ordini su 100; Sicilia e Sardegna pagano di più e lo vedono sul sito.
# Con IT_CONTINENTE = False si dichiara la zona più cara, isole comprese: mai meno del vero, ma niente risulta gratuito.
IT_CONTINENTE = True
ISOLE_IT = {'AG', 'CA', 'CI', 'CL', 'CT', 'EN', 'ME', 'NU', 'OG', 'OR', 'OT', 'PA', 'RG', 'SR', 'SS', 'TP', 'VS'}


# [CHG-1284.8] chiusura per ferie 20/12/2026–6/1/2027 (titolare 02/12: Merchant Center «dal nostro feed, in automatico»):
# - su ordinazione: la data di disponibilità salta i giorni di chiusura;
# - dal 19/12 al 6/1 ogni prodotto dichiara a Google i tempi di gestione fino alla riapertura (giorni lavorativi fino al 7/1
#   più i 3 di preparazione come sul sito, UC_PRONTA), così Shopping non promette consegne durante la pausa. Dopo il 6/1 sparisce da sé.
CHIUSURE = [(datetime.date(2026, 12, 20), datetime.date(2027, 1, 6))]
PREPARAZIONE = 3


def data_con_chiusura(oggi, giorni):
    d = oggi + datetime.timedelta(days=giorni)
    for a, b in CHIUSURE:
        if a <= oggi <= b:
            d = b + datetime.timedelta(days=1 + giorni)
        elif oggi < a <= d:
            d += datetime.timedelta(days=(b - a).days + 1)
    return d


def gestione_chiusura(oggi):
    for a, b in CHIUSURE:
        if a - datetime.timedelta(days=1) <= oggi <= b:
            g, d = 0, oggi
            while d < b + datetime.timedelta(days=1):
                d += datetime.timedelta(days=1)
                if d.weekday() < 5:   # Google conta i giorni lavorativi del calendario: la pausa va contata
                    g += 1
            return g + PREPARAZIONE, g + PREPARAZIONE + 2
    return None


def zone_sped(profilo, paese):
    zone = [z for z in SPED['profili'].get(profilo) or [] if paese in z['c']]
    if paese == 'IT' and IT_CONTINENTE:
        zone = [z for z in zone if not set(z['c']['IT']) <= ISOLE_IT]
    return zone


def soglia_gratis(profilo, paese):
    """[CHG-1536] Importo da cui la spedizione è gratuita in tutte le zone (riga a 0 € con un minimo d'ordine), o None."""
    if not SPED:
        return None
    s = [min((r[2] for r in SPED['tabelle'][z['t']] if r[4] == 0 and r[2]), default=None) for z in zone_sped(profilo, paese)]
    return max(s) if s and None not in s else None


def costo_sped(profilo, paese, kg, prezzo):
    """Spedizione di UN pezzo: per ogni zona del profilo che copre il paese la tariffa più bassa che vale (come il
    carrello); se il paese è diviso in più zone (province) la più alta, per non dichiarare meno del vero."""
    if not SPED or not kg:
        return None
    zone = zone_sped(profilo, paese)
    costi = []
    for z in zone:
        ok = [r[4] for r in SPED['tabelle'][z['t']]
              if (r[0] is None or r[0] <= kg) and (r[1] is None or kg <= r[1]) and (r[2] is None or prezzo >= r[2]) and (r[3] is None or prezzo <= r[3])]
        if ok:
            costi.append(min(ok))
    return max(costi) if costi else None
# [CHG-1494] varianti tolte dal Negozio online (publishableUnpublish, es. Gessi CHG-1474.2/.3): fuori dal feed. Prima restavano
# come out_of_stock col link a una finitura che sulla pagina non c'è più (+442 esauriti dal 19/12).
NEGOZIO_ONLINE = 'gid://shopify/Publication/344212373848'
NASCOSTE = {'varianti': 0}
ESPORTA = '''{ products(query: "status:active") { edges { node {
  id handle title descriptionHtml vendor tags onlineStoreUrl
  uid: metafield(namespace: "uc_scheda", key: "storeden_uid") { value }
  mq: metafield(namespace: "uc_scheda", key: "mq_confezione") { value }
  mt: metafield(namespace: "uc_scheda", key: "metri_scatola") { value }
  giorni: metafield(namespace: "uc_scheda", key: "giorni_consegna") { value }
  sped: metafield(namespace: "uc_scheda", key: "profilo_sped") { value }
  pv: metafield(namespace: "uc_scheda", key: "su_preventivo") { value }
  gf: metafield(namespace: "uc_scheda", key: "giacenza_fornitore") { value }
  media(first: 40) { edges { node { alt preview { image { url width height } } } } }
  variants { edges { node { id sku price compareAtPrice inventoryQuantity inventoryPolicy barcode image { url width height } selectedOptions { name value }
    um: unitPriceMeasurement { quantityUnit }
    gv: metafield(namespace: "uc_scheda", key: "giorni_consegna") { value }
    propria: metafield(namespace: "uc_fornitore", key: "propria") { value }
    online: publishedOnPublication(publicationId: "%s")
    %s
    inventoryItem { measurement { weight { value unit } } } } } }
} } } }''' % (NEGOZIO_ONLINE, ' '.join(f'cp_{l}: contextualPricing(context: {{country: {c}}}) {{ price {{ amount }} compareAtPrice {{ amount }} }}' for l, c in PAESE.items()))
# [CHG-1497.2] L'app del giro su GitHub non ha il permesso read_publications: con publishedOnPublication Shopify rifiuta l'intera
# esportazione (ACCESS_DENIED, giro delle 11:26 del 22/12, feed fermi). Allora si rifà senza: le varianti nascoste restano nel feed
# come prima del CHG-1494, finché all'app non si dà read_publications; da lì il controllo torna da solo.
ESPORTA_SENZA_ONLINE = ESPORTA.replace('    online: publishedOnPublication(publicationId: "%s")\n' % NEGOZIO_ONLINE, '')
assert ESPORTA_SENZA_ONLINE != ESPORTA


def log(*a):
    print(datetime.datetime.now().strftime('%H:%M:%S'), *a, flush=True)


def esporta(sp, q=ESPORTA):
    r = sp.gql('mutation($q:String!){bulkOperationRunQuery(query:$q){bulkOperation{id} userErrors{message}}}', {'q': q})
    if r['bulkOperationRunQuery']['userErrors']:
        sys.exit(r['bulkOperationRunQuery']['userErrors'])
    while True:
        op = sp.gql('{currentBulkOperation{status url errorCode objectCount}}')['currentBulkOperation']
        if op['status'] not in ('CREATED', 'RUNNING'):
            break
        time.sleep(5)
    if op['status'] != 'COMPLETED':
        if q is ESPORTA and op.get('errorCode') == 'ACCESS_DENIED':   # [CHG-1497.2] vedi ESPORTA_SENZA_ONLINE
            log('esportazione rifiutata (ACCESS_DENIED): la rifaccio senza il controllo delle varianti nascoste (manca read_publications)')
            NASCOSTE['controllo'] = False
            return esporta(sp, ESPORTA_SENZA_ONLINE)
        sys.exit(op)
    righe = subprocess.run(['curl', '-s', op['url']], capture_output=True, text=True, check=True).stdout.splitlines()
    prod = {}
    for r in righe:
        x = json.loads(r)
        if '__parentId' not in x:
            x['_media'], x['_var'] = [], []
            prod[x['id']] = x
        elif 'sku' in x:
            if x.get('online') is False:   # [CHG-1494] variante nascosta dal Negozio online
                NASCOSTE['varianti'] += 1
                continue
            prod[x['__parentId']]['_var'].append(x)
            vi = x.get('image') or {}
            if vi.get('url') and vi.get('width'):
                DIM[vi['url'].split('?')[0]] = (vi['width'], vi['height'])
        elif 'preview' in x:
            im = (x.get('preview') or {}).get('image') or {}
            u = im.get('url')
            if u and im.get('width'):
                DIM[u.split('?')[0]] = (im['width'], im['height'])
            # [CHG-1100.4] i campioni colore (alt «Campione colore: …», pallini della scheda) non sono foto del prodotto
            if u and not (x.get('alt') or '').startswith('Campione colore'):
                prod[x['__parentId']]['_media'].append(u)
    return prod


def traduzioni(sp, ids, lingue):
    """{lingua: {id prodotto: (titolo, descrizione html)}}, 250 prodotti per chiamata."""
    alias = ' '.join(f't_{l}: translations(locale:"{LOCALE[l]}"){{key value}}' for l in lingue)
    q = 'query($ids:[ID!]!){translatableResourcesByIds(resourceIds:$ids, first:250){nodes{resourceId %s}}}' % alias
    out = {l: {} for l in lingue}

    def blocco(i):
        return sp.gql(q, {'ids': ids[i:i + 250]})['translatableResourcesByIds']['nodes']
    with ThreadPoolExecutor(4) as ex:
        for nodi in ex.map(blocco, range(0, len(ids), 250)):
            for n in nodi:
                for l in lingue:
                    t = {x['key']: x['value'] for x in n['t_' + l]}
                    if t.get('title'):
                        out[l][n['resourceId']] = (t['title'], t.get('body_html') or '')
    return out


def leggi_feed(url):
    """Item di un feed pubblicato: {id: {campo: valore}} (solo i campi semplici)."""
    dati = subprocess.run(['curl', '-s', url], capture_output=True, check=True).stdout
    x = gzip.decompress(dati).decode() if dati[:2] == b'\x1f\x8b' else dati.decode()
    out = {}
    for it in re.findall(r'<item>(.*?)</item>', x, re.S):
        c = {k: html.unescape(v) for k, v in reversed(re.findall(r'<g:([a-z_0-9]+)>([^<]*)</g:\1>', it))}   # [CHG-1536] vale il primo: g:shipping ha un altro g:price
        out[c.get('id', '')] = c
    return out


def percorsi(lingue):
    SEED.mkdir(exist_ok=True)
    for l in lingue:
        f = leggi_feed(f'{PAGES}feed-{l}.xml.gz')
        d = {i: [c.get('product_type', ''), c.get('custom_label_1', ''), c.get('google_product_category', '')] for i, c in f.items()}
        with gzip.open(SEED / f'percorsi-{l}.json.gz', 'wt', encoding='utf-8') as g:
            json.dump(d, g, ensure_ascii=False, separators=(',', ':'))
        log(l, len(d), 'percorsi salvati')


# [CHG-1535.12] tipo di prodotto (product_type) anche dove il vecchio sito non lo dava: due righe su tre erano vuote.
# Chi ce l'ha gia' in percorsi-<l>.json.gz non cambia. custom_label_1 e categoria Google restano quelle di prima:
# le usano promozioni e campagne. Tabella in seed/tipi.json (categoria del sito -> percorso, nomi nelle cinque lingue).
TIPI = json.loads((SEED / 'tipi.json').read_text(encoding='utf-8')) if (SEED / 'tipi.json').exists() else None
_TIPO = {}


def tipo_mancante(p, l, perc):
    """1) la categoria piu' precisa (sd-cat-<n>); 2) il percorso delle altre finiture della stessa scheda; 3) l'etichetta dei ricambi;
    4) la voce del menu (uc-m-<voce>)."""
    if not TIPI:
        return ''
    k = (p['id'], l)
    if k in _TIPO:
        return _TIPO[k]
    nome = lambda it: it if l == 'it' or not it else TIPI['nomi'].get(it, {}).get(l, '')
    tag = p.get('tags') or []
    cat = [TIPI['categorie'][x[7:]] for x in tag if x.startswith('sd-cat-') and x[7:] in TIPI['categorie']]
    t = nome(max(cat, key=lambda c: (c.count(' > '), c))) if cat else ''
    if not t:
        conta = {}
        for x in p.get('_var') or []:
            s = perc.get(codice(x['sku'], perc)) if x.get('sku') else None
            if s and s[0]:
                conta[s[0]] = conta.get(s[0], 0) + 1
        t = max(conta, key=lambda c: (conta[c], c.count(' > '), c)) if conta else ''
    if not t:
        if p['title'].lower().startswith('set '):   # «Set vaso WC + bidet + sedile» sta nel menu dei sedili, ma e' un sanitario
            tag = [x for x in tag if x != 'uc-m-san-sedili']
        t = nome(next((v for e, v in TIPI['etichette'].items() if e in tag), '') or next((v for m, v in TIPI['menu'] if 'uc-m-' + m in tag), ''))
    _TIPO[k] = t
    return t


def tipo_da_muro(p, l, pt):
    """«Rivestimento in pasta bianca» e' solo da parete, ma 634 righe stavano sotto «Pavimenti > Gres porcellanato»."""
    if not TIPI or not p['title'].lower().startswith('rivestimento in pasta bianca') or pt.split(' > ')[0] != (TIPI['nomi']['Pavimenti'].get(l) or 'Pavimenti'):
        return pt
    cat = [TIPI['categorie'][x[7:]] for x in p.get('tags') or [] if x.startswith('sd-cat-') and x[7:] in TIPI['categorie']]
    cat = [x for x in cat if x.startswith('Rivestimenti')] or ['Rivestimenti > Moderno']
    it = max(cat, key=lambda c: (c.count(' > '), c))
    return it if l == 'it' else TIPI['nomi'].get(it, {}).get(l) or pt


# [CHG-1535.12] Salgar: una riga per finitura, come Gessi, Bellosta e Hatria. Nei cataloghi esteri i nomi delle finiture sono quelli
# gia' tradotti sul sito: prima uscivano in italiano («Cromo satinato» nel catalogo tedesco, 113.000 righe di Bellosta).
FINITURE_DI = ('Salgar', 'Bellosta', 'Hatria', 'Gessi', 'Raimondi')   # ('Salgar',) = le altre marche come prima
FINITURE = {}   # {lingua: {marca: {valore italiano: traduzione}}}


def leggi_finiture(sp, prod, lingue):
    """Ogni valore si legge una volta sola, da una scheda che ce l'ha: circa 130 schede, non 6.000."""
    visti, scelte = {m: set() for m in FINITURE_DI}, []
    for p in prod.values():
        if p.get('vendor') in visti:
            val = {o['value'] for x in p['_var'] for o in (x.get('selectedOptions') or [])}
            if val - visti[p['vendor']]:
                scelte.append(p['id'])
                visti[p['vendor']] |= val
    out = {l: {m: {} for m in FINITURE_DI} for l in lingue}
    tr = ' '.join(f'{l}: translations(locale: "{LOCALE[l]}") {{ key value }}' for l in lingue)
    q = 'query($i:[ID!]!){nodes(ids:$i){... on Product{vendor options{optionValues{name %s}}}}}' % tr
    for i in range(0, len(scelte) if lingue else 0, 25):
        for n in sp.gql(q, {'i': scelte[i:i + 25]})['nodes']:
            for v in (v for o in n['options'] for v in o['optionValues']):
                for l in lingue:
                    t = next((x['value'] for x in v[l] if x['key'] == 'name'), None)
                    if t:
                        out[l][n['vendor']][v['name']] = t
    return out


# [CHG-1535.12] «33-7312/P/E» (finitura 33 di Bellosta) diventava «33», codice di un vecchio lavabo: 2.758 finiture risultavano doppie e
# restavano fuori dal catalogo. Un codice accorciato vale solo se viene da una scheda sola e non e' gia' il codice di un'altra.
CONDIVISI = set()


def trova_condivisi(prod, perc):
    CONDIVISI.clear()
    da, propri = {}, {}
    for p in prod.values():
        for x in p.get('_var') or []:
            s = x.get('sku')
            if s:
                propri.setdefault(s, set()).add(p['id'])
                c = codice(s, perc)
                if c != s:
                    da.setdefault(c, set()).add(p['id'])
    CONDIVISI.update(c for c, i in da.items() if len(i) > 1 or propri.get(c, set()) - i)
    return len(CONDIVISI)


def variante(p):
    # un solo item per prodotto, come Storeden: la variante più economica (il prezzo «da» del modello)
    vv = [v for v in p['_var'] if v.get('sku') and not re.search(r'[_-]sample$', v['sku'], re.I)]
    con_prezzo = [v for v in vv if float(v.get('price') or 0) > 0]
    return min(con_prezzo, key=lambda v: float(v['price'])) if con_prezzo else (vv[0] if vv else None)


def codice(sku, perc):
    """Su Storeden i prodotti con colori o lato (Xilon, Goman, Vanita…) avevano un solo codice, quello del modello:
    su Shopify le varianti hanno «<modello>-<opzione>». Si riprende il codice di oggi se c'è nel feed attuale."""
    if sku in perc:
        return sku
    pezzi = sku.split('-')
    for n in range(len(pezzi) - 1, 0, -1):
        if '-'.join(pezzi[:n]) in perc and '-'.join(pezzi[:n]) not in CONDIVISI:   # [CHG-1535.12]
            return '-'.join(pezzi[:n])
    m = re.match(r'^(.+?)(?:DX|SX|[RL]|/\w+)$', sku)   # lato attaccato al codice (099.200.100R) o finitura (AN-030/01)
    if m and m.group(1) in perc and m.group(1) not in CONDIVISI:
        return m.group(1)
    return sku


def piccola(u):
    d = DIM.get(u)
    return bool(d) and min(d) < FOTO_MIN


def rifai(u):
    """Copia della foto di almeno 500×500 px: si aggiunge un bordo bianco attorno (niente ingrandimento) se il lato
    lungo arriva a 500; se entrambi i lati sono più corti si ingrandisce solo quanto basta perché il lato lungo
    arrivi a 500, poi il bordo. Ritorna l'url su Pages, o None se la foto non si scarica o non si apre."""
    if u in FOTO_FATTE:
        return FOTO_FATTE[u]
    nome = hashlib.sha1(u.encode()).hexdigest()[:20] + '.jpg'
    dest = FOTO_CACHE / nome
    if not dest.exists():
        try:
            from PIL import Image
            dati = subprocess.run(['curl', '-sfL', '--max-time', '60', u], capture_output=True, check=True).stdout
            im = Image.open(io.BytesIO(dati))
            im.load()
            if im.mode in ('RGBA', 'LA', 'P'):
                im = im.convert('RGBA')
                fondo = Image.new('RGBA', im.size, (255, 255, 255, 255))
                im = Image.alpha_composite(fondo, im)
            im = im.convert('RGB')
            w, h = im.size
            k = max(1.0, FOTO_MIN / max(w, h))
            if k > 1:
                im = im.resize((round(w * k), round(h * k)), Image.LANCZOS)
                w, h = im.size
            tela = Image.new('RGB', (max(w, FOTO_MIN), max(h, FOTO_MIN)), (255, 255, 255))
            tela.paste(im, ((tela.width - w) // 2, (tela.height - h) // 2))
            FOTO_CACHE.mkdir(parents=True, exist_ok=True)
            tela.save(dest, 'JPEG', quality=90)
        except Exception as e:   # foto che non si scarica o non si apre: resta l'originale
            log('foto non rifatta', u, type(e).__name__)
            FOTO_FATTE[u] = None
            return None
    FOTO_OUT.mkdir(parents=True, exist_ok=True)
    if not (FOTO_OUT / nome).exists():
        shutil.copy2(dest, FOTO_OUT / nome)
    FOTO_FATTE[u] = PAGES + 'foto-feed/' + nome
    return FOTO_FATTE[u]


def foto_feed(img, conta):
    """[CHG-1221] Prima foto del feed di almeno 500×500 px: se la principale è più piccola e il lato lungo arriva a 500
    si rifà con il bordo; se no si usa un'altra foto del prodotto abbastanza grande; se non c'è si rifà ingrandita."""
    if not img or not piccola(img[0]):
        return img
    if max(DIM[img[0]]) < FOTO_MIN:
        altra = next((u for u in img[1:] if u in DIM and not piccola(u)), None)
        if altra:
            if conta: CONTA_FOTO['scambiate'] += 1
            return [altra] + [u for u in img if u != altra]
    nuova = rifai(img[0])
    if conta: CONTA_FOTO['rifatte' if nuova else 'non_rifatte'] += 1
    return [nuova] + img if nuova else img


def escluso(p, v):
    if not v:
        return 'senza codice'
    if re.match(r'campion[ei]\b', p['title'], re.I) or 'campione' in [t.lower() for t in p.get('tags', [])]:
        return 'campione'
    if (p.get('pv') or {}).get('value') == 'true':   # [CHG-1563.4] oltre 150 cm: si ordina solo con un preventivo
        return 'su preventivo'
    if not p['_media']:
        return 'senza immagine'
    if not float(v.get('price') or 0) > 0:
        return 'prezzo 0 o mancante'
    return None


def metri(p, mq):
    """[CHG-1544.1] Vero se mq_confezione sono METRI: lo dice il campo metri_scatola (Marazzi, Ragno) o il titolo («2,40 m», «rotolo 50 m»)."""
    lunghi = [float(x.replace(',', '.')) for x in re.findall(r'(\d+(?:,\d+)?) m\b', p['title'])] + [float((p.get('mt') or {}).get('value') or 0)]
    return any(abs(x - mq) < 0.01 for x in lunghi)


def item(p, v, l, tr, perc, oggi, gruppo=None):
    _, dominio, valuta = LINGUE[l]
    if l == 'it':
        titolo, descr = p['title'], testo(p.get('descriptionHtml'))
    else:
        t = tr.get(p['id'])
        if not t:
            return None, 'non tradotto'
        titolo, descr = spazi(t[0]), testo(t[1])
    prezzo, barrato = float(v['price']), float(v.get('compareAtPrice') or 0)
    cp = v.get('cp_' + l)
    if cp and float((cp.get('price') or {}).get('amount') or 0) > 0:   # [CHG-1084] prezzo del paese
        prezzo, barrato = float(cp['price']['amount']), float((cp.get('compareAtPrice') or {}).get('amount') or 0)
    # merce in magazzino prima di «su ordinazione», come il feed di oggi (giacenza > 0 = in_stock)
    # [CHG-1408.5] merce solo nel deposito centrale (giacenza del fornitore, scelta del titolare 07/12): su ordinazione con la
    # data di consegna, come la scheda; in_stock solo coi pezzi nei nostri magazzini (uc_fornitore.propria)
    deposito = (p.get('gf') or {}).get('value') == 'true' and int(float((v.get('propria') or {}).get('value') or 0)) <= 0
    if (v.get('inventoryQuantity') or 0) > 0 and not deposito:
        disp, data_disp = 'in_stock', None
    elif v.get('inventoryPolicy') == 'CONTINUE' or deposito and (v.get('inventoryQuantity') or 0) > 0:
        # [CHG-1247] giorni della variante (rubinetti: cromo 10, altre finiture 45) prima di quelli del prodotto
        giorni = int(float((v.get('gv') or {}).get('value') or (p.get('giorni') or {}).get('value') or GIORNI_SU_ORDINAZIONE))
        disp, data_disp = 'backorder', data_con_chiusura(oggi, giorni).strftime('%Y-%m-%dT00:00+01:00')   # [CHG-1284.8] salta la chiusura per ferie
    else:
        disp, data_disp = 'out_of_stock', None
    cod = codice(v['sku'], perc)
    pt, cl1, gcat = perc.get(cod, ['', '', ''])
    gcat = gcat or categoria_google(p['title'], pt)
    pt = pt or tipo_mancante(p, l, perc)   # [CHG-1535.12] dopo la categoria Google, che resta quella di prima
    pt = tipo_da_muro(p, l, pt)
    brand = pulisci_brand(p.get('vendor'))
    img = [u.split('?')[0] for u in p['_media']]
    link = f"{dominio}/products/{p['handle']}"
    if gruppo:   # [CHG-1113] prodotto con le finiture unite: un item per variante, raggruppati
        opz = [(o.get('name'), o['value']) for o in (v.get('selectedOptions') or []) if o.get('value') != 'Default Title']
        nomi = FINITURE.get(l, {}).get(p.get('vendor'), {})
        opz = [(n, nomi.get(x, x)) for n, x in opz]   # [CHG-1535.12] nella lingua del catalogo
        misura = ''
        if gruppo.startswith('SAL-'):   # colore e misura in due campi
            misura = ' / '.join(x for n, x in opz if n not in ('Finitura', 'Materiale'))
        fin = ' / '.join(x for _, x in opz)
        if fin: titolo = f'{titolo}, {fin}'
        link += '?variant=' + v['id'].split('/')[-1]
        vi = ((v.get('image') or {}).get('url') or '').split('?')[0]
        if vi: img = [vi] + [u for u in img if u != vi]
    elif len(p.get('_var') or []) > 1:   # [CHG-1288] scheda con più varianti: il link apre la variante del prezzo del feed
        link += '?variant=' + v['id'].split('/')[-1]   # (prima apriva la prima variante: 1.137 prezzi diversi dalla pagina)
    img = foto_feed(img, l == 'it')
    c = [('g:id', cod), ('g:title', titolo[:150]), ('g:description', (descr or titolo)[:5000]),
         ('g:link', link), ('g:image_link', img[0])]
    if gruppo:
        c.append(('g:item_group_id', gruppo))
        if misura:
            colore = ' / '.join(x for n, x in opz if n in ('Finitura', 'Materiale'))
            c += [('g:color', colore[:100])] if colore else []
            c.append(('g:size', misura[:100]))
        elif fin: c.append(('g:color', fin[:100]))
    c += [('g:additional_image_link', i) for i in img[1:11]]
    c += [('g:condition', 'new'), ('g:availability', disp)]
    gest = gestione_chiusura(oggi)   # [CHG-1284.8] dal 19/12 al 6/1: tempi di gestione fino alla riapertura
    if gest:
        c += [('g:min_handling_time', str(gest[0])), ('g:max_handling_time', str(gest[1]))]
    if data_disp:
        c.append(('g:availability_date', data_disp))
    if barrato > prezzo + 0.009:
        c += [('g:price', f'{barrato:.2f} {valuta}'), ('g:sale_price', f'{prezzo:.2f} {valuta}')]
    else:
        c.append(('g:price', f'{prezzo:.2f} {valuta}'))
    mq = float((p.get('mq') or {}).get('value') or 0)
    # [CHG-1544.1] mq_confezione è in m² solo dove il sito ha il prezzo al m². Nei battiscopa, nei profili e nei cordoli di saldatura sono i
    # metri della confezione, e uscivano come m² (1.389 articoli in Italia il 24/12). Se non si sa, niente misura.
    if mq > 0 and (v.get('um') or {}).get('quantityUnit') == 'M2':
        c += [('g:unit_pricing_measure', f'{mq:g}sqm'), ('g:unit_pricing_base_measure', '1sqm')]
    elif mq > 0 and metri(p, mq):
        c += [('g:unit_pricing_measure', f'{round(mq, 2):g}m'), ('g:unit_pricing_base_measure', '1m')]
    if brand:
        c.append(('g:brand', brand))
    ean = re.sub(r'\D', '', v.get('barcode') or '')
    if len(ean) in (8, 12, 13, 14):
        c.append(('g:gtin', ean))
    elif brand:
        c.append(('g:mpn', cod))
    else:
        c.append(('g:identifier_exists', 'no'))
    if gcat:
        c.append(('g:google_product_category', str(gcat)))
    if pt:
        c.append(('g:product_type', pt))
    w = ((v.get('inventoryItem') or {}).get('measurement') or {}).get('weight') or {}
    if w.get('value'):
        kg = float(w['value']) * {'GRAMS': 0.001, 'POUNDS': 0.4536, 'OUNCES': 0.02835}.get(w.get('unit'), 1)
        c.append(('g:shipping_weight', f'{round(kg, 3):g} kg'))
        for paese in PAESI_SPED.get(l, []):   # [CHG-1087]
            cs = costo_sped((p.get('sped') or {}).get('value') or 'g', paese, kg, prezzo)
            if cs is not None:
                c.append(('g:shipping', f'<g:country>{paese}</g:country><g:price>{cs:.2f} {valuta}</g:price>'))
                soglia = soglia_gratis((p.get('sped') or {}).get('value') or 'g', paese) if paese == 'IT' else None
                if soglia:   # [CHG-1536] «gratuita da 300 €»: compare da sola quando la tabella ha la soglia (dal 7/1/2027)
                    c.append(('g:free_shipping_threshold', f'<g:country>{paese}</g:country><g:price_threshold>{soglia:.2f} {valuta}</g:price_threshold>'))
    c += [('g:custom_label_0', brand or 'senza brand'), ('g:custom_label_1', cl1 or 'senza categoria'),
          ('g:custom_label_2', disp),
          ('g:custom_label_3', 'sotto 50' if prezzo < 50 else 'sotto 200' if prezzo < 200 else 'sotto 1000' if prezzo < 1000 else 'oltre 1000'),
          # [CHG-1478] soglia unica per i filtri inventario delle campagne Shopping (un filtro accetta un solo valore per etichetta)
          # [CHG-1497.2] Outlet (etichetta uc-outlet, escluso dalle offerte del sito): «outlet da 300» / «outlet sotto 300», per
          # escluderlo dalle promozioni di Merchant Center col filtro «Etichetta» (gli ID con «/», «.» o «#» il filtro per ID non
          # li accetta). Un filtro inventario «custom_label_4 = da 300» lascia fuori anche l'Outlet da 300 €: per tenerlo, aggiungere
          # «outlet da 300».
          ('g:custom_label_4', ('outlet ' if 'uc-outlet' in p.get('tags', []) else '') + ('da 300' if prezzo >= 300 else 'sotto 300'))]
    q = 999 if disp == 'backorder' else min(int(v.get('inventoryQuantity') or 0), GIACENZA_MAX) if disp == 'in_stock' else 0
    return f'<item><!--q:{q}-->' + ''.join(f'<{k}>{x if k in ("g:shipping", "g:free_shipping_threshold") else escape(str(x))}</{k}>' for k, x in c) + '</item>\n', None


# [CHG-1424] Feed per ChatGPT Ads (ads.openai.com → Feed di prodotti → «Usa un URL ospitato»): CSV UTF-8 con le colonne di
# OpenAI (developers.openai.com/commerce/specs/file-upload/products), ricavato dagli stessi item del feed Google, così
# codici, prezzi e disponibilità sono identici. Paesi di destinazione per lingua; il negozio è in Italia.
CHATGPT_COL = ['item_id', 'title', 'description', 'url', 'brand', 'seller_name', 'seller_url', 'image_url', 'additional_image_urls',
               'availability', 'price', 'sale_price', 'condition', 'gtin', 'mpn', 'product_category', 'group_id',
               'listing_has_variations', 'variant_dict', 'color', 'weight', 'item_weight_unit', 'target_countries',
               'store_country', 'is_ads_eligible']
CHATGPT_PAESI = {'it': ['IT'], 'en': ['NL', 'BE'], 'fr': ['FR', 'BE'], 'de': ['DE', 'AT'], 'es': ['ES']}
CHATGPT_DESCR = 1500   # caratteri di descrizione (il limite di OpenAI è 5000): tiene il file sotto il peso che Pages regge
CHATGPT_FOTO = 3       # foto aggiuntive


def gtin_valido(g):
    """Cifra di controllo GS1: OpenAI scarta la riga se è sbagliata."""
    if not g.isdigit() or len(g) not in (8, 12, 13, 14):
        return False
    s = sum(int(c) * (3 if i % 2 == 0 else 1) for i, c in enumerate(reversed(g[:-1])))
    return (10 - s % 10) % 10 == int(g[-1])


def riga_chatgpt(it, l):
    _, dominio, _ = LINGUE[l]
    cc = re.findall(r'<g:([a-z_0-9]+)>([^<]*)</g:\1>', it)
    c = {}
    for k, v in cc:
        c.setdefault(k, html.unescape(v))
    altre = [html.unescape(v) for k, v in cc if k == 'additional_image_link'][:CHATGPT_FOTO]
    link = c['link'] + ('&' if '?' in c['link'] else '?') + 'utm_source=chatgpt&utm_medium=cpc&utm_campaign=feed-prodotti'
    peso = (c.get('shipping_weight') or '').split(' ')[0]
    gruppo = c.get('item_group_id', '')
    gtin = c.get('gtin', '') if gtin_valido(c.get('gtin', '')) else ''
    return {'item_id': c['id'], 'title': c['title'], 'description': spazi(c.get('description') or c['title'])[:CHATGPT_DESCR],
            'url': link, 'brand': c.get('brand') or 'Universo Ceramiche', 'seller_name': 'Universo Ceramiche', 'seller_url': dominio,
            'image_url': c['image_link'], 'additional_image_urls': ','.join(u.replace(',', '%2C') for u in altre),
            'availability': c['availability'], 'price': c.get('sale_price') or c['price'], 'sale_price': '',  # [CHG-1424.3] mai il listino barrato: solo il prezzo di vendita
            'condition': 'new',
            'gtin': gtin, 'mpn': c.get('mpn') or ('' if gtin else c['id']), 'product_category': c.get('product_type', ''),
            'group_id': gruppo, 'listing_has_variations': 'true' if gruppo else 'false',
            'variant_dict': json.dumps({'color': c['color']}, ensure_ascii=False) if gruppo and c.get('color') else '',
            'color': c.get('color', ''), 'weight': peso, 'item_weight_unit': 'kg' if peso else '',
            'target_countries': json.dumps(CHATGPT_PAESI[l]), 'store_country': 'IT', 'is_ads_eligible': 'true'}


def scrivi_chatgpt(l, items):
    import csv
    # stesso contenuto in due file: .csv (quello che la guida di OpenAI nomina) e .csv.gz (16 volte più leggero; la guida
    # non dice se è accettato: si prova al collegamento). Il flusso pubblica i .gz di tutte le lingue e il .csv dell'italiano.
    with open(OUT / f'feed-chatgpt-{l}.csv', 'w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, CHATGPT_COL, quoting=csv.QUOTE_MINIMAL, lineterminator='\n')
        w.writeheader()
        for it in items:
            w.writerow(riga_chatgpt(it, l))
    with open(OUT / f'feed-chatgpt-{l}.csv', 'rb') as f, gzip.open(OUT / f'feed-chatgpt-{l}.csv.gz', 'wb', compresslevel=6) as g:
        shutil.copyfileobj(f, g)


# [CHG-1567] Prezzo da mostrare negli annunci di Meta (parole del titolare, 28/12/2026: «fallo uscire a mq dove serve»).
# Il campo price resta quello della pagina, cioè la scatola: Meta lo confronta col sito. Il testo già pronto va nell'etichetta 3 dei
# soli file per Meta, che negli annunci si richiama con {{product.custom_label_3}}: «54,86 €/m² (Paket 79,00 €)» per pavimenti e
# rivestimenti venduti a scatola, «529,00 €» per tutto il resto. Nel file di Google l'etichetta 3 resta la fascia di prezzo.
SCATOLA = {'it': 'scatola', 'fr': 'boîte', 'de': 'Paket', 'en': 'box', 'es': 'caja'}
ROTOLO = {'it': 'rotolo', 'fr': 'rouleau', 'de': 'Rolle', 'en': 'roll', 'es': 'rollo'}   # tappetini e pavimenti Tarkett


def soldi(x, l):
    n = f'{x:,.2f}'
    return '€' + n if l == 'en' else n.replace(',', 'X').replace('.', ',').replace('X', '.') + '\u00a0€'   # spazio che non va a capo


def prezzo_meta(i, l):
    g = lambda k: (re.search(rf'<g:{k}>([^<]*)</g:{k}>', i) or [None, ''])[1]  # noqa: E731
    p = float((g('sale_price') or g('price')).split()[0])
    m = g('unit_pricing_measure')
    if not m.endswith('sqm') or float(m[:-3]) <= 0:
        return soldi(p, l)
    conf = (ROTOLO if re.search(rf'\b{ROTOLO[l]}\b', g('title'), re.I) else SCATOLA)[l]
    return f'{soldi(round(p / float(m[:-3]) + 1e-9, 2), l)}/m² ({conf}\u00a0{soldi(p, l)})'


def scrivi(l, items):
    _, dominio, _ = LINGUE[l]
    testa = ('<?xml version="1.0" encoding="utf-8"?>\n<rss xmlns:g="http://base.google.com/ns/1.0" version="2.0"><channel>\n'
             f'<title>Universo Ceramiche</title><link>{dominio}</link><description>Feed prodotti {l.upper()} (Shopify)</description>\n')
    q = re.compile(r'<!--q:(\d+)-->')
    # [CHG-1093.4] Meta accetta solo i valori con lo spazio («in stock», «out of stock»): prima si convertiva solo
    # backorder e in_stock / out_of_stock passavano così. Su ordinazione = «in stock» (senza data), come sempre.
    # Solo il campo availability: custom_label_2 resta in_stock / backorder / out_of_stock come nel feed Google.
    meta_disp = re.compile(r'<g:availability>(in_stock|backorder|out_of_stock)</g:availability>(?:<g:availability_date>[^<]*</g:availability_date>)?')
    meta_val = {'in_stock': 'in stock', 'backorder': 'in stock', 'out_of_stock': 'out of stock'}
    meta = lambda i: q.sub(r'<g:quantity_to_sell_on_facebook>\1</g:quantity_to_sell_on_facebook>',  # noqa: E731
                           meta_disp.sub(lambda m: f'<g:availability>{meta_val[m.group(1)]}</g:availability>', i))
    et3 = re.compile(r'<g:custom_label_3>[^<]*</g:custom_label_3>')   # [CHG-1567] solo per Meta: prezzo da mostrare negli annunci
    # [CHG-1569.1] lo stesso testo anche nella descrizione breve: all'estero Meta negli annunci non traduce le etichette (provato il 30/12/2026)
    def meta_p(i):
        v = prezzo_meta(i, l)
        return et3.sub(lambda m: f'<g:custom_label_3>{v}</g:custom_label_3><g:short_description>{v}</g:short_description>', meta(i))
    for nome, righe in ((f'feed-{l}.xml.gz', [q.sub('', i) for i in items]), (f'feed-meta-{l}.xml.gz', [meta_p(i) for i in items])):
        with gzip.open(OUT / nome, 'wt', encoding='utf-8', compresslevel=6) as f:
            f.write(testa)
            f.writelines(righe)
            f.write('</channel></rss>\n')
    scrivi_chatgpt(l, items)


def confronta(l):
    """Feed Shopify contro feed pubblicato di oggi (Storeden): codici, prezzi, disponibilità."""
    nuovo = {}
    with gzip.open(OUT / f'feed-{l}.xml.gz', 'rt', encoding='utf-8') as f:
        for it in re.findall(r'<item>(.*?)</item>', f.read(), re.S):
            c = {k: html.unescape(v) for k, v in reversed(re.findall(r'<g:([a-z_0-9]+)>([^<]*)</g:\1>', it))}   # [CHG-1536] vale il primo: g:shipping ha un altro g:price
            nuovo[c['id']] = c
    vecchio = leggi_feed(f'{PAGES}feed-{l}.xml.gz')
    comuni = set(nuovo) & set(vecchio)
    prezzo = lambda c: c.get('sale_price') or c.get('price')  # noqa: E731
    diff_p = sorted(i for i in comuni if prezzo(nuovo[i]) != prezzo(vecchio[i]))
    diff_d = sorted(i for i in comuni if nuovo[i].get('availability') != vecchio[i].get('availability'))
    return {'shopify': len(nuovo), 'storeden': len(vecchio), 'comuni': len(comuni),
            'solo_shopify': len(set(nuovo) - set(vecchio)), 'solo_storeden': len(set(vecchio) - set(nuovo)),
            'prezzo_diverso': len(diff_p), 'disponibilita_diversa': len(diff_d),
            'esempi_solo_storeden': sorted(set(vecchio) - set(nuovo))[:15], 'esempi_solo_shopify': sorted(set(nuovo) - set(vecchio))[:15],
            'esempi_prezzo': [(i, prezzo(vecchio[i]), prezzo(nuovo[i])) for i in diff_p[:15]],
            'esempi_disponibilita': [(i, vecchio[i].get('availability'), nuovo[i].get('availability')) for i in diff_d[:15]]}


def main():
    a = argparse.ArgumentParser()
    a.add_argument('fase', nargs='?', default='feed')
    a.add_argument('--lingue', default='it,en,fr,de,es')
    args = a.parse_args()
    lingue = args.lingue.split(',')
    if args.fase == 'percorsi':
        return percorsi(lingue)
    if args.fase == 'chatgpt':   # [CHG-1424] rifà solo i CSV di ChatGPT dai feed già scritti in out/shopify (prova senza Shopify)
        for l in lingue:
            with gzip.open(OUT / f'feed-{l}.xml.gz', 'rt', encoding='utf-8') as f:
                scrivi_chatgpt(l, re.findall(r'<item>.*?</item>', f.read(), re.S))
            log(l, 'feed-chatgpt scritto')
        return
    OUT.mkdir(parents=True, exist_ok=True)
    sp = Shopify()
    log('esportazione da Shopify…')
    prod = esporta(sp)
    log(len(prod), 'prodotti attivi')
    estere = [l for l in lingue if l != 'it']
    tr = traduzioni(sp, list(prod), estere) if estere else {}
    log('traduzioni', {l: len(tr[l]) for l in estere})
    try:   # [CHG-1535.12] se le traduzioni non si leggono i cataloghi escono lo stesso, con le finiture in italiano come prima
        FINITURE.update(leggi_finiture(sp, prod, estere))
    except Exception as e:
        log('finiture non tradotte:', str(e)[:300])
    log('finiture tradotte', {l: {m: len(y) for m, y in x.items()} for l, x in FINITURE.items()})
    oggi = datetime.date.today()
    rapporto = {'data': str(oggi), 'prodotti_attivi': len(prod), 'lingue': {}}
    for l in lingue:
        f = SEED / f'percorsi-{l}.json.gz'
        perc = json.load(gzip.open(f, 'rt', encoding='utf-8')) if f.exists() else {}
        log(l, 'codici che non si accorciano', trova_condivisi(prod, perc))   # [CHG-1535.12]
        items, motivi, visti = [], {}, set()
        coda = []
        for p in prod.values():
            if 'uc-gessi-unito' in p.get('tags', []):   # [CHG-1113] finiture unite: tutte le varianti
                vv = [x for x in p['_var'] if x.get('sku') and not re.search(r'[_-]sample$', x['sku'], re.I)]
                coda += [(p, x, x['sku'].split('#')[0]) for x in vv]
            elif 'uc-bellosta-unito' in p.get('tags', []):   # [CHG-1135.2] Bellosta unite: SKU «04-7312/P/E» → gruppo BEL-7312/P/E
                vv = [x for x in p['_var'] if x.get('sku') and not re.search(r'[_-]sample$', x['sku'], re.I)]
                coda += [(p, x, 'BEL-' + re.sub(r'-[A-Z0-9]{2}$', '', x['sku'].split('-', 1)[-1])) for x in vv]
            elif (p.get('vendor') or '').strip().lower() == 'hatria':   # [CHG-1292] Hatria: un item per colore, gruppo = scheda
                vv = [x for x in p['_var'] if x.get('sku') and not re.search(r'[_-]sample$', x['sku'], re.I)]
                coda += [(p, x, 'HAT-' + p['id'].split('/')[-1]) for x in vv]
            elif 'uc-unito-raimondi-2026-12-03' in p.get('tags', []):   # [CHG-1297] Raimondi unite (CHG-1292.5): un item per misura, gruppo = scheda
                vv = [x for x in p['_var'] if x.get('sku') and not re.search(r'[_-]sample$', x['sku'], re.I)]
                coda += [(p, x, 'RAI-' + p['id'].split('/')[-1]) for x in vv]
            elif (p.get('vendor') or '').strip().lower() == 'salgar' and len([x for x in p['_var'] if x.get('sku')]) > 1:   # [CHG-1535.12] un item per finitura
                vv = [x for x in p['_var'] if x.get('sku') and not re.search(r'[_-]sample$', x['sku'], re.I)]
                coda += [(p, x, 'SAL-' + p['id'].split('/')[-1]) for x in vv]
            else:
                coda.append((p, variante(p), None))
        for p, v, gruppo in coda:
            m = escluso(p, v)
            if not m and codice(v['sku'], perc) in visti:
                m = 'codice doppio'
            if m:
                motivi[m] = motivi.get(m, 0) + 1
                continue
            x, m = item(p, v, l, tr.get(l, {}), perc, oggi, gruppo)
            if m:
                motivi[m] = motivi.get(m, 0) + 1
                continue
            visti.add(codice(v['sku'], perc))
            items.append(x)
        scrivi(l, items)
        rapporto['lingue'][l] = {'item': len(items), 'esclusi': motivi, 'confronto': confronta(l)}
        log(l, len(items), 'item;', json.dumps({k: v for k, v in rapporto['lingue'][l]['confronto'].items() if not k.startswith('esempi')}))
    rapporto['varianti_nascoste'] = NASCOSTE['varianti']   # [CHG-1494]
    rapporto['varianti_nascoste_controllo'] = NASCOSTE.get('controllo', True)   # [CHG-1497.2] False = manca read_publications
    log('varianti tolte dal Negozio online, fuori dal feed:', NASCOSTE['varianti'] if NASCOSTE.get('controllo', True) else 'controllo non fatto (manca read_publications)')
    rapporto['foto_feed'] = dict(CONTA_FOTO, cartella=len(list(FOTO_OUT.glob('*.jpg'))) if FOTO_OUT.exists() else 0)
    log('foto del feed (it):', rapporto['foto_feed'])
    (OUT / 'rapporto.json').write_text(json.dumps(rapporto, ensure_ascii=False, indent=1))
    log('rapporto in', OUT / 'rapporto.json')


if __name__ == '__main__':
    main()
