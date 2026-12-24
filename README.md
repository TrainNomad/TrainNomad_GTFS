# TrainNomad — GTFS et réseau Europe

Ce dépôt construit le réseau ferroviaire lu par l'API Europe (`network.bin.gz`) à partir des GTFS de
chaque compagnie. Il ne contient **que du code et les référentiels de gares** : tout ce qu'un build
produit est publié dans les Releases GitHub, jamais dans l'historique git.

## Fonctionnement

```
Workflows « GTFS · <compagnie> »  (un par compagnie, le dimanche entre 00:05 et 01:30 UTC, ou à la main)
   script d'ingestion ou téléchargement → contrôles → Release gtfs-latest : <OP>.zip + <OP>.json
                                                       (remplacés à chaque fois, seule la dernière version existe)
Workflow « Réseau Europe (assemblage) »  (dimanche 04:00 UTC, ou à la main)
   GTFS de gtfs-latest → build_network.py → test avec le moteur Europe → contrôle → Release network-latest
   → POST /reload sur l'API
```

| Release | Contenu | Lu par |
|---|---|---|
| `gtfs-latest` | un GTFS vérifié par opérateur + sa fiche (date, empreinte, trajets, période de circulation) | l'assemblage, `placer --depuis-release` en local |
| `network-latest` | `network.bin.gz`, `harmonization_report.json` | l'API Europe |

## Compagnies (sources)

Une source = un script d'ingestion de `operators.json` (`script_path`) et les opérateurs qu'il produit, ou un
opérateur simplement téléchargé depuis son `gtfs_url`. `python pipeline/gtfs_source.py liste` les affiche.

| Workflow | Source | Opérateurs |
|---|---|---|
| GTFS · France (SNCF) | `sncf` | SNCF |
| GTFS · Espagne (Renfe) | `renfe` | RENFE |
| GTFS · Espagne (Ouigo España) | `ouigo_es` | OUIGO_ES (secret `OUIGO_ES_API_KEY`) |
| GTFS · Eurostar | `eurostar` | EUROSTAR |
| GTFS · European Sleeper | `european_sleeper` | EUROPEAN_SLEEPER |
| GTFS · ZOU ! Intermétropole (Transdev) | `zou` | ZOU (trains Marseille - Toulon - Nice de Transdev, absents du flux SNCF) |
| GTFS · Travelski Night Express | `travelski` | TRAVELSKI (GTFS communautaire data.gouv.fr ; trains de nuit d'hiver vers la Tarentaise) |
| GTFS · Portugal (CP) | `cp` | CP (+ prolongement Elvas → Badajoz) |
| GTFS · Belgique (SNCB) | `sncb` | SNCB |
| GTFS · Suisse | `swiss` | SWISS |
| GTFS · Royaume-Uni (National Rail) | `uk` | NATIONAL_RAIL (secrets `NR_EMAIL`, `NR_PASSWORD`) |
| GTFS · Allemagne (DB) | `germany` | DB, DB_REGIO |
| GTFS · Italie (Trenitalia + Italo) | `trenitalia` | TRENITALIA, ITALO |
| GTFS · FlixTrain | `flixtrain` | FLIXTRAIN |
| GTFS · FlixBus | `flixbus` | FLIXBUS (cars ; arrêts de type `arret_car`, empruntés par l'API seulement avec `include_bus=1`) |
| GTFS · PACO (cars) | `paco` | PACO (cars en France, GTFS officiel transport.data.gouv.fr ; arrêts `arret_car`, empruntés par l'API seulement avec `include_bus=1`) |
| GTFS · ALSA (cars) | `alsa` | ALSA (cars longue distance en Espagne, GTFS officiel du NAP espagnol, clé `OUIGO_ES_API_KEY` ; trajets de plus de 100 km seulement, arrêts `arret_car`, empruntés par l'API seulement avec `include_bus=1`) |
| GTFS · Cars express régionaux | `cars_regionaux` | ZOU ! Express (Région Sud) et Cars Région Express (Auvergne-Rhône-Alpes), GTFS officiels transport.data.gouv.fr ; arrêts `arret_car` nommés « Commune (arrêt) », empruntés par l'API seulement avec `include_bus=1` |
| GTFS · Cars britanniques | `uk_coach` | National Express, Scottish Citylink et Ember, extraits du GTFS national du Bus Open Data Service (DfT, Open Government Licence, ~2 Go lu par morceaux) ; arrêts `arret_car` nommés « Localité (arrêt) » (NaPTAN), empruntés par l'API seulement avec `include_bus=1` |
| GTFS · Cars Irlande, Estonie, Scandinavie, Slovénie | `cars_europe` | Bus Éireann, Aircoach, Irish Citylink, Dublin Coach, JJ Kavanagh, Wexford Bus (NTA, CC BY 4.0), Lux Express, GoBus, Estonian Lines (registre estonien), NOR-WAY, Vy Buss, Vy Bus4You (Entur, NLOD), Arriva, Nomago, AP Murska Sobota (DUJPP, CC BY-SA 4.0), Y-Buss, Masexpressen, Bergkvara, Västervik Express, Silverlinjen, Kombardo, Härjedalingen (Trafiklab, CC0), Cotral, ARST, cars de Calabre (sources officielles), Galeb, Livno-Bus ; **non officiels** : RegioJet, BusLine, Arriva, United Buses, Trado-Bus (Oběhy, CC BY 4.0), SAD Prešov, Humenné, Zvolen, Arriva Michalovce (transiq, licence non précisée), PlusBus (files.girlc.at, CC0) ; cars de plus de 60 km, tracés routiers officiels ; arrêts `arret_car`, empruntés par l'API seulement avec `include_bus=1` |
| GTFS · Cars des régions françaises | `cars_regions` | BreizhGo, Aléop, NOMAD, Rémi, Mobigo, liO, Fluo, ZOU ! Proximité, Auvergne-Rhône-Alpes, Nouvelle-Aquitaine, Hauts-de-France, Guingamp-Paimpol Mobilité (Bréhat), Transaltitude (ski, Isère), Via Strada (Corse) : GTFS officiels transport.data.gouv.fr ; cars de plus de 15 km (5 km vers un port), sans scolaire ni transport à la demande, un arrêt par commune ; arrêts `arret_car`, empruntés par l'API seulement avec `include_bus=1` |
| GTFS · Pays-Bas (NS) | `netherlands` | NS |
| GTFS · Italie (Trenord) | `trenord` | TRENORD |
| GTFS · Pologne (PKP Intercity, PolRegio...) | `poland` | PKP (désactivé : référentiel des gares à construire) |
| GTFS · Slovaquie (ZSSK, RegioJet, Leo Express) | `slovakia` | ZSSK (désactivé : référentiel des gares à construire) |
| GTFS · Hongrie (MÁV, GYSEV) | `hungary` | MAV (désactivé : référentiel des gares à construire) |
| GTFS · Croatie (HŽPP) | `croatia` | HZPP (désactivé : référentiel des gares à construire) |
| GTFS · Slovénie (SŽ) | `slovenia` | SZ (GTFS national DUJPP, agence SŽ seule ; désactivé : référentiel des gares à construire) |
| GTFS · Danemark (DSB, Öresundståg, Snälltåget) | `denmark` | DSB (GTFS national Rejseplanen, trains seuls ; Öresundståg et Snälltåget en opérateurs SKANETRAFIKEN et SNALLTAGET) |
| GTFS · Pays baltes (LTG Link, Vivi, Elron) | `baltics` | LTG_LINK, VIVI, ELRON (Lituanie, Lettonie, Estonie) |
| GTFS · Luxembourg (CFL) | `luxembourg` | CFL (GTFS national data.public.lu, trains CFL seuls) |
| GTFS · Finlande (VR) | `finland` | VR (GTFS Fintraffic / Digitraffic, sans les trains de banlieue) |
| GTFS · Roumanie (CFR Călători et privés) | `romania` | CFR (horaires XML officiels de data.gov.ro convertis ; compagnies privées en opérateurs à part) |
| GTFS · Irlande (Irish Rail, Enterprise) | `ireland` | IRISH_RAIL (désactivé : référentiel des gares à construire) |
| GTFS · Irlande du Nord (NI Railways) | `northern_ireland` | NI_RAILWAYS (TransXChange converti ; désactivé : référentiel des gares à construire) |
| GTFS · Ferries (Brittany Ferries, Transmanche) | `ferries` | BRITTANY_FERRIES, TRANSMANCHE, IRISH_FERRIES |
| GTFS · Ferries Europe (Corse, îles, Écosse, Scandinavie, Pays-Bas) | `ferries_europe` | CORSICA_LINEA, YEU_CONTINENT, ILES_BRETAGNE, GIRONDE_FERRIES, TS_LAEVAD, FJORD_LINE, NORDLAND, MOLSLINJEN, SAMSO_REDERI, AEROFAERGERNE, LAESOEFAERGEN, CALMAC, NORTHLINK, PENTLAND_FERRIES, DOEKSEN, TESO, WAGENBORG, WESTERSCHELDE_FERRY ; CORSICA_FERRIES désactivé (fichier officiel défectueux) |

## Contrôles (fiabilité)

Rien de cassé n'est publié : en cas de refus, la version précédente reste en place et le run est en échec
(notification GitHub par e-mail).

- **GTFS d'une compagnie** : ZIP lisible, fichiers obligatoires présents, au moins un trajet, horaires non
  expirés, et pas plus de 30 % de **trains par jour** en moins que la version publiée (médiane des 14 prochains
  jours ; avertissement au-delà de 15 %). On compte les trains qui circulent, pas les lignes du fichier : une
  compagnie qui réécrit son GTFS sans changer son offre (SNCB, novembre 2026) passe sans « forcer ». Avertissement
  si les horaires expirent dans moins de 7 jours.
- **Assemblage** : avertissement si le GTFS d'une compagnie a plus de 8 jours (son workflow échoue).
- **Réseau** : testé avec le vrai moteur Europe (dépôt TrainNomad_SQL) sur une relation par pays ; refusé si
  une relation ne trouve plus de trajet, si un opérateur disparaît ou si le réseau perd plus de 30 % de ses
  trajets.
- **Passer outre** (changement voulu : fin d'un service, nouvelle source) : relancer à la main avec « forcer ».

Le résumé de chaque run (page du run sur GitHub) affiche les tableaux de ces contrôles.

## Cas courants

- **Mettre à jour une compagnie** : Actions → « GTFS · … » → Run workflow (le réseau est reconstruit ensuite).
- **Ajouter un pays** : script d'ingestion dans `<PAYS>/`, opérateur dans `operators.json` (`gtfs_path`,
  `script_path`), puis un workflow `gtfs-<source>.yml` copié d'un autre (changer `name`, `source`, l'heure).
  Lancer ce workflow : seul ce pays est construit, l'assemblage reprend les autres déjà publiés.
- **Tout reconstruire** (première mise en service, panne générale) : Actions → « Tout reconstruire ».
- **Compiler en local avec les derniers GTFS publiés** :
  ```sh
  python pipeline/gtfs_source.py placer --depuis-release
  python build_network.py
  ```
- **Préparer une compagnie en local** : `python pipeline/gtfs_source.py preparer cp` (résultat dans `pipeline/sortie/`).

## Temps réel (retards, suppressions)

`temps_reel/` lit les flux temps réel des compagnies (GTFS-RT) et donne l'état de chaque train, désigné
par **numéro + date de circulation** : la même clé que `train_number` / `departure` des trajets de l'API Europe.

| Compagnie | Module | Source |
|---|---|---|
| SNCF | `temps_reel/sncf.py` | transport.data.gouv.fr : `sncf-gtfs-rt-trip-updates` (retards, trains supprimés) et `sncf-gtfs-rt-service-alerts` (messages), sans clé |

```sh
pip install requests gtfs-realtime-bindings
python temps_reel/sncf.py                                   # résumé : retards et suppressions en cours
python temps_reel/sncf.py 6193                              # un train, arrêt par arrêt
python temps_reel/sncf.py 6193 --de Paris --a Avignon       # le trajet d'un voyageur (montée / descente)
```

En Python : `TempsReelSNCF().actualiser()` (toutes les 30 à 60 s), puis `.train(numero, date)` ou
`.trajet(numero, date, depart, arrivee)`. Les gares de montée et de descente se donnent par code UIC, par
nom ou par heure prévue `"HH:MM"`. Le flux ne contient que les trains du jour : un train absent est `inconnu`.

## Référentiel des gares

`referentiel/` : un script par compagnie (`build_gares_<op>.py`), la fusion (`fusion.py`) et la base
(`gares.csv`, `villes.csv`, `codes.csv`), lue par `build_network.py`. Les caches des API et les sources
téléchargées (`referentiel/cache/`, `referentiel/sources_officielles/`) restent en local. `stations.csv`
(Trainline) complète le référentiel pour les compagnies qui n'y sont pas encore.
