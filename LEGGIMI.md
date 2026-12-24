# Feed Google Merchant Center – Universo Ceramiche

Genera ogni notte, **solo dalle API Storeden**:
- feed Google `feed-<lingua>.xml.gz` (it, en, de, es, fr);
- feed Meta `feed-meta-<lingua>.xml.gz`, uguali a quelli Google ma con «su ordinazione» = `in stock` (Meta non conosce `backorder`);
- feed Clerk `clerk/products-<locale>.json` e `clerk/categories-<locale>.json`. Clerk legge le categorie da `https://raw.githubusercontent.com/cosmocolarusso-coder/uc-feed-google/clerk-categorie/categories-<locale>.json` (ramo riscritto ogni notte): dallo stesso host del file prodotti la seconda richiesta falliva a volte con «Connection reset by peer».

I feed Google e Meta sono pubblicati solo compressi: GitHub Pages ha un limite di 1 GB.
Sostituisce i `g-feed-*.xml` di No Gravity, fermi dal 15 luglio 2026.

## Come legge i dati
1. **Elenco prodotti** (circa 130 chiamate, ogni notte): prezzo, prezzo scontato, giacenza, stato, foto e data di ultima modifica di tutti i prodotti.
2. **Scheda completa** (EAN, peso, m² per confezione, su ordinazione, giorni di consegna, galleria, brand, categorie): letta solo per i prodotti nuovi o modificati.
3. **Traduzioni** di titolo e descrizione in ES, EN, DE e FR, e dei nomi delle categorie: lette solo per i prodotti nuovi o modificati.
   - L'elenco si legge **due volte** e si uniscono i risultati: mentre lo si scorre, i prodotti modificati cambiano pagina e qualcuno viene saltato (18/10/2026: 34 prodotti in vendita mancanti).
   - Un prodotto già noto ma assente dall'elenco si **ricontrolla con la sua scheda** prima di toglierlo: si toglie solo se Storeden risponde «Product not found» o se non è più attivo; se la scheda non si legge, resta com'era fino al giro dopo.
   - Ogni giro rilegge anche fino a `ROTAZIONE_SCHEDE` (5.000) schede tra quelle lette da più tempo, dopo le nuove/modificate e prima delle traduzioni. Serve per i cambi che non aggiornano la data di modifica, per esempio le categorie cambiate via API (CHG-427). Le traduzioni restano valide se titolo e descrizione italiani non cambiano.
4. Tutto il resto si riprende dallo stato della notte prima, `stato/stato.json.gz`. Lo stato sta nella cache privata di GitHub Actions e non viene pubblicato, perché contiene le giacenze esatte.

Storeden permette 100.000 chiamate ogni 24 ore per chiave e le traduzioni costano una chiamata per campo:
- ogni giro si ferma a `MAX_CHIAMATE` (90.000), pubblica quello che ha e riprende la notte dopo;
- il primo riempimento delle traduzioni richiede qualche notte;
- fino ad allora i feed esteri hanno meno prodotti (motivo «traduzione non ancora letta» in `rapporto.json`).

## Regole principali
- L'ID è il codice prodotto, lo stesso usato dal pixel Meta e da Google Ads.
- Esclusi i prodotti nascosti, senza foto, con prezzo 0, senza codice, con codice doppio o campione (codice «…_sample»).
- Nelle lingue estere sono esclusi anche i prodotti senza traduzione in Storeden (motivo «non tradotto in Storeden»).
- Disponibilità come nel tema:
  - `backorder` con data se «Su ordinazione» (`data.unlimited`);
  - `in_stock` se c'è giacenza;
  - `out_of_stock` negli altri casi.
- Categoria Google ufficiale secondo `REGOLE_CATEGORIA` in `genera_feed.py`; le vostre categorie, tradotte, vanno in `product_type`.
- Piastrelle: `unit_pricing_measure` sono i m² nella confezione, così Google mostra il prezzo al m². [CHG-1544.1] Solo dove il sito ha il prezzo al m² (`unitPriceMeasurement` = `M2`): nei battiscopa, nei profili e nei cordoli di saldatura `mq_confezione` contiene i metri della confezione, che escono come `m` (se lo dicono il titolo o il campo `metri_scatola`); altrimenti niente misura.
- Link: `https://universoceramiche.<dominio>/product/<id>`.

## Comandi
```
python3 genera_feed.py                     # giro normale
python3 genera_feed.py --limite 200        # prova veloce (non salva lo stato)
python3 genera_feed.py --lingue it,es      # solo alcune lingue
python3 genera_feed.py --campione          # mostra i campi di un prodotto dalle API
```
La chiave API si legge da `STOREDEN_KEY` / `STOREDEN_EXCHANGE`, oppure dal file `.chiave-storeden.txt` (escluso da git).

## GitHub
- Il job «Feed Google notturno» è programmato alle 18:17, 21:17, 00:17 e 03:17 UTC (CHG-1093.4: GitHub avvia i giri programmati anche con 7–10 ore di ritardo, e Merchant Center legge alle 07:00 UTC). Un giro programmato che parte meno di 2 ore dopo l'ultima pubblicazione si ferma subito (job «controlla», legge `ultimo-giro.txt`). Si può anche avviare a mano da Actions → Run workflow: l'avvio a mano lavora sempre.
- `ultimo-giro.txt` (pubblicato a ogni giro): ora dell'ultima pubblicazione e numero del giro.
- Feed Meta (`feed-meta-<lingua>`): disponibilità solo «in stock» / «out of stock» (su ordinazione = «in stock» con `quantity_to_sell_on_facebook` 999); il feed Google resta in_stock / backorder / out_of_stock.
- I feed sono su `https://cosmocolarusso-coder.github.io/uc-feed-google/feed-<lingua>.xml`; il riepilogo è in `rapporto.json`.

## Controlli di completezza (dal 19/10/2026)
- `products/list.json` (tutti i prodotti in una chiamata) come terza fonte dell'elenco: gli uid attivi che l'elenco a pagine salta vengono letti dalla scheda (`saltati_elenco_pagine` in `rapporto.json`).
- Mappa categorie ogni notte: elenco a pagine filtrato per ogni categoria (~250 chiamate). Aggiorna le categorie di tutti i prodotti, perché `PUT products/category.json` non cambia `update_at` (`categorie_aggiornate_da_mappa` nel rapporto). Si applica solo se è stata letta per intero.
- Rotazione schede ridotta a 2.000 a notte (`ROTAZIONE_SCHEDE`).
- `sqmPrice` di Clerk arrotondato a mezzo centesimo per eccesso, come No Gravity.

## Immagini (dal 20/10/2026)
- Google rifiuta le foto oltre 64 megapixel (alcune importazioni Gessi/Flaminia hanno foto 8268×8268) e quelle in formati non supportati, e segnala quelle sotto 500 px.
- Lo script legge le dimensioni di ogni foto dall'intestazione del file (richiesta Range, fuori dal budget API) e le tiene in cache nello stato: un id immagine Storeden non cambia mai. Al massimo `MAX_MISURE` (40.000) misure per giro.
- Nel feed Google la foto principale è la prima valida (meglio se ≥500 px); le foto non valide vengono tolte dalle aggiuntive. Clerk usa sempre la prima foto.
- I prodotti senza nessuna foto valida finiscono in `foto-da-sistemare.csv` (pubblicato con i feed): vanno ricaricate le foto in Storeden.


## Configuratore pavimenti (dal 21/10/2026)
`configuratore.py` aggiunge al feed Clerk, solo per pavimenti e rivestimenti da proporre, i campi che il configuratore usa come filtri:
`cfg_lavoro` (gres, spc, pareti, esterno), `cfg_effetto` (legno, marmo, pietra, cemento, cotto, tinta), `cfg_decoro` (1 = decori, rilievi, muretti, mosaici), `cfg_m2box`, `cfg_giorni`, `cfg_campione` (id del campione a 10 €), `cfg_foto_amb` (foto di una stanza), `cfg_foto_tex` (foto della sola superficie), `cfg_tono` (chiaro, beige, grigio, scuro, colore).
- Lavoro ed effetto vengono da categorie e nome del prodotto; prima il nome («effetto legno»), poi le categorie.
- Foto e tonalità: misurate con Pillow sulle miniature 300×300 (`cdn.storeden.net/secache/<id>`), fino a 3 foto per prodotto; risultati in `stato/immagini.json.gz`, al massimo `MAX_IMMAGINI` (10.000) foto nuove per notte. Le soglie di tonalità sono relative a tutto il catalogo (35% più chiaro = chiaro, 15% più scuro = scuro, il resto caldo o grigio secondo il colore; azzurri e verdi = colore).
- Senza Pillow il feed si genera lo stesso, senza foto e tonalità.

## Giacenza pubblicata (dal 21/10/2026)
I file dei feed sono pubblici: la giacenza esce al massimo **50** («50+», `GIACENZA_MAX`) nel campo `stock` di Clerk e in `quantity_to_sell_on_facebook` di Meta (su ordinazione resta 999). Regole ed elementi di Clerk usano solo `stock > 0` / `stock == 0`, che non cambiano. La giacenza esatta resta solo nello stato privato (cache di GitHub Actions).

## Catalogo dei configuratori su Shopify (CHG-595)
**[CHG-1052] Dal 21/11/2026 non gira più su GitHub**: il workflow `configuratori-shopify.yml` è stato tolto. Lo stesso script gira sul server uc-sync (servizio `uc-configuratori`, ogni notte alle 4:15 ora italiana) con l'app «UC Configuratori» (`write_themes`), il cui segreto sta solo sul server. Installatore: `shopify/alyante/casa/sync/configuratori.sh` nel repository del tema. Le righe qui sotto descrivono lo script.
`catalogo_configuratori.py notte` legge tutto **da Shopify**, non da Storeden:
- prodotti con query bulk;
- nomi tradotti;
- vendite degli ultimi 365 giorni.

Poi scrive, per ogni catalogo e lingua, l'indice `uc-cfg-<rub|pav>-<lingua>-indice.json` (colonne, prefissi, dizionari, riassunto di ogni blocco, ordine delle righe) e un file per blocco (`-gres`, `-spc`, `-pareti`, `-esterno`, `-m2`, `-altro`, `-mob`; `-set`, `-cromo`, `-lavabo`, `-serie`) e li carica sul tema, blocchi prima e indice per ultimo. Li leggono i configuratori rubinetti e pavimenti al posto di Clerk: ogni domanda scarica solo i blocchi che il filtro non esclude, gli altri a pagina ferma (CHG-770; fino al 10/11/2026 erano 10 file interi da 6,5–13,5 MB).
- **Segreti** (sul server uc-sync, `/opt/uc-sync/segreti/configuratori.env`): `SHOPIFY_SHOP`, `SHOPIFY_CLIENT_ID`, `SHOPIFY_CLIENT_SECRET` dell'app «UC Configuratori».
- **Variabili facoltative:** `SHOPIFY_SHOP` e `SHOPIFY_TEMA` (più temi separati da virgola). Se mancano si usano il negozio di prova `wmprxj-bx` e il tema di sviluppo 201462514008 «UC – Casa accolta (sviluppo)» (fino al 10/11/2026 il tema di prova 201114878296, ora fermo come copia: i suoi snippet leggono ancora i file interi; 201048392024 è la riserva «non usare», che lo script rifiuta). Se la variabile `SHOPIFY_TEMA` esiste nel repository GitHub, va messa a 201462514008. Al passaggio al negozio vero vanno cambiate.
- **Protezione:** se la rubinetteria ha meno di 25.000 righe o i pavimenti meno di 12.000, non carica nulla e il lavoro risulta fallito. Sul tema resta il catalogo della notte prima.
- **In locale**, dalla cartella `feed-google` dentro il repository del tema, usa `../shopify/.env` e le cartelle di prima. La fase `metafield`, che copia una volta i campi `uc_cfg` da Clerk, funziona solo in locale.

## Passaggio a Shopify per lingua (CHG-949)
`lingue-shopify.txt` elenca le lingue (es. `de,es`) i cui feed Google e Meta vengono generati da **Shopify** con `feed_shopify.py`,
sovrascrivendo `out/feed-<l>.xml.gz` e `out/feed-meta-<l>.xml.gz` con gli stessi nomi: Merchant Center e Meta continuano a leggere
gli stessi indirizzi. Le lingue non elencate restano da Storeden. File vuoto = tutto da Storeden. Prova generale: `de,es` dalla notte
tra il 29 e il 30 novembre 2026; `it,en,fr,de,es` dalla notte prima del 7 dicembre. Servono i segreti `SHOPIFY_CLIENT_ID` e
`SHOPIFY_CLIENT_SECRET` del repository: dal 21/11/2026 (CHG-1052) sono dell'app «UC Feed», **solo lettura** (`read_products`, `read_inventory`, `read_translations`; query in blocco abilitate nel Dev Dashboard). In caso di errore il passo fallisce e Pages tiene i feed della notte prima.
