"""
Télécharge les horaires officiels des trains roumains (XML) et les convertit en GTFS : CFR Călători, Regio Călători,
Transferoviar Călători, InterRegional Călători, Softrans, Astra Trans Carpatic, Ferotrafic TFI.

Source : Informatica Feroviară, data.gov.ro (officiel, licence OGL-ROU-1.0, CC BY 4.0 pour Ferotrafic), un fichier
par compagnie et par année d'horaire, publié début décembre. Les fichiers sont cherchés par l'API CKAN ; au
changement d'horaire, l'année en cours et la suivante sont réunies.

Structure du XML :
  - Tren : Numar (« Auto... » = bus de remplacement), CategorieTren (R, R-E, R-M, IR, IR-N, IC), Operator
  - ElementTrasa : un tronçon entre deux points, y compris ceux sans arrêt. OraP = départ de l'origine, OraS =
    arrivée à destination, en secondes depuis minuit (repart de 0 après minuit). TipOprire décrit l'origine :
    C = arrêt commercial, N = passage, T / A = arrêt technique. Le dernier élément boucle sur le terminus
  - CodSta... : code CFR à 5 chiffres ; UIC = "53" + code (10017 -> 5310017 București Nord). Moins de 5 chiffres :
    gare étrangère
  - CalendarTren : période DeLa - PinaLa et masque Zile : bit 0 = lundi ... bit 6 = dimanche, bit 7 (128) = aussi
    les jours fériés, bit 9 (512) = sauf les jours fériés. Ordre des jours déduit des données : l'IC 572 a des
    périodes d'un seul jour, toutes un dimanche, avec le bit 6 ; le 10360 roule du dimanche au vendredi (bits 0-4
    et 6). Les conversions qui commencent la semaine le samedi donnent de mauvais jours

Coordonnées : absentes du XML. ROMANIA/gares.csv (code;nom;lat;lon;source), construit par --gares : OpenStreetMap par
uic_ref (ODbL), sinon stops.geojson de vasile/data.gov.ro-gtfs-exporter (MIT). À relancer si une gare manque.

Usage :
    python ROMANIA/ingest_ro_xml.py
    python ROMANIA/ingest_ro_xml.py --input dossier/   (XML déjà téléchargés)
    python ROMANIA/ingest_ro_xml.py --gares            (refait gares.csv)
    python ROMANIA/ingest_ro_xml.py --secours          (refait aussi ro_secours.zip, à enregistrer dans git)

data.gov.ro ne répond pas aux serveurs de GitHub (décembre 2026) : le script publie alors ro_secours.zip, le GTFS
préparé depuis un PC avec --secours. À refaire à chaque nouvel horaire (mi-décembre) ou modification en cours d'année.
"""
import argparse
import csv
import glob
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, timedelta

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_ZIP = os.path.join(BASE_DIR, "ro_gtfs.zip")
GARES_CSV = os.path.join(BASE_DIR, "gares.csv")
SECOURS_ZIP = os.path.join(BASE_DIR, "ro_secours.zip")
CKAN_URL = ("https://data.gov.ro/api/3/action/package_search"
            "?fq=organization:sc-informatica-feroviara-sa&rows=100")
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
GEOJSON_URL = ("https://raw.githubusercontent.com/vasile/data.gov.ro-gtfs-exporter/master/"
               "cfr.webgis.ro/stops.geojson")
RE_YEARS = re.compile(r"(20\d\d)\s*-\s*(20\d\d)")

OPERATORS = {"6100826": ("CFR Călători", "https://www.cfrcalatori.ro"),
             "227098": ("Regio Călători", "https://www.regiocalatori.ro"),
             "228389": ("Transferoviar Călători", "https://www.transferoviarcalatori.ro"),
             "236037": ("InterRegional Călători", "https://interregional.ro"),
             "236025": ("Softrans", "https://softrans.ro"),
             "237330": ("Astra Trans Carpatic", "https://www.astratranscarpatic.ro"),
             "247232": ("Ferotrafic", "https://www.ferotrafic.ro")}
CATEGORIES = {"IC": "InterCity", "IR": "InterRegio", "IR-N": "InterRegio Noapte", "R": "Regio", "R-E": "Regio Expres",
              "R-M": "Regio Metropolitan"}
# gares frontières : UIC et nom des flux hongrois et bulgare (même gare dans le réseau, build_network.py)
FOREIGN = {"09461": ("5518069", "Lőkösháza"), "09422": ("5514449", "Biharkeresztes"), "09410": ("5515180", "Nyírábrány"),
           "09711": ("5200024", "Ruse", 43.83357, 25.956087), "123": ("5200279", "Vidin", 43.984314, 22.875229)}
# type d'exploitation de la gare en fin de nom : Hm. (haltă de mișcare), h. / hc. / hcv. (halte), Gr.A, P.O., P.M., Fr.
RE_SUFFIX = re.compile(r"\s+(?:Hm|hcv|hc|h|Gr\.\s?A|P\.?\s?O|P\.?\s?M|Fr)\.{0,2}$")


def curl(url: str, dest: str, *extra: str) -> None:
    subprocess.run(["curl", "-sSfL", "--connect-timeout", "20", "--retry", "2", "--max-time", "300", "-o", dest, *extra, url], check=True)


def day(s: str) -> date:
    return date(int(s[:4]), int(s[4:6]), int(s[6:8]))


def clean_name(name: str) -> str:
    """« Bucureşti Nord Gr.A » -> « București Nord » ; « Buftea Hm. » -> « Buftea » ; ş ţ (cédille) -> ș ț (virgule)."""
    name = " ".join(name.translate(str.maketrans("şţŞŢ", "șțȘȚ")).split())
    return RE_SUFFIX.sub("", name)


def holidays(year: int) -> set:
    """Jours fériés légaux roumains ; Pâques et Pentecôte orthodoxes (calcul de Meeus, calendrier julien)."""
    a, b, c = year % 4, year % 7, year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    m, r = divmod(d + e + 114, 31)
    easter = date(year, m, r + 1) + timedelta(days=13)
    fixed = [(1, 1), (1, 2), (1, 6), (1, 7), (1, 24), (5, 1), (6, 1), (8, 15), (11, 30), (12, 1), (12, 25), (12, 26)]
    return {date(year, m, j) for m, j in fixed} | {easter + timedelta(days=n) for n in (-2, 0, 1, 49, 50)}


def running_days(train, since: date, until: date, feries: dict) -> frozenset:
    out = set()
    for c in train.iter("CalendarTren"):
        mask = int(c.get("Zile"))
        d, end = max(day(c.get("DeLa")), since), min(day(c.get("PinaLa")), until)
        while d <= end:
            if d.year not in feries:
                feries[d.year] = holidays(d.year)
            ferie = d in feries[d.year]
            if (mask >> d.weekday() & 1 and not (ferie and mask & 512)) or (ferie and mask & 128):
                out.add(d)
            d += timedelta(days=1)
    return frozenset(out)


def train_stops(train) -> list:
    """[(code, nom, arrivée, départ)] : origine, arrêts commerciaux et terminus, secondes croissantes."""
    els = list(train.iter("ElementTrasa"))
    out, shift, last = [], 0, -1

    def clock(value: str) -> int:
        nonlocal shift, last
        t = int(value) + shift
        while t < last - 43200:  # minuit passé (un petit recul est une correction d'horaire, pas un jour)
            shift += 86400
            t += 86400
        last = max(last, t)
        return last

    arrival = None
    for i, e in enumerate(els):
        departure = clock(e.get("OraP"))
        if i == 0 or e.get("TipOprire") == "C" or i == len(els) - 1 and e.get("CodStaOrigine") == e.get("CodStaDest"):
            out.append((e.get("CodStaOrigine"), e.get("DenStaOrigine"),
                        departure if arrival is None else arrival, departure))
        arrival = clock(e.get("OraS"))
    if els and els[-1].get("CodStaDest") != els[-1].get("CodStaOrigine"):
        out.append((els[-1].get("CodStaDest"), els[-1].get("DenStaDestinatie"), arrival, arrival))
    return out


def fetch(folder: str) -> None:
    """Pour chaque compagnie : le fichier de l'année la plus récente, et le précédent s'il est encore en vigueur."""
    index = os.path.join(folder, "ckan.json")
    curl(CKAN_URL, index)
    with open(index, encoding="utf-8") as f:
        packages = json.load(f)["result"]["results"]
    today = date.today()
    for p in packages:
        files = {}
        for r in p["resources"]:
            m = RE_YEARS.search(r.get("name") or "")
            # l'année d'horaire A - A+1 finit au plus tard mi-décembre A+1
            if m and date(int(m.group(2)), 12, 16) >= today:
                files[m.group(0)] = r["url"]
        if not files:
            logging.info(f"   {p['title']} : aucun horaire en vigueur, ignoré")
        for years, url in files.items():
            curl(url, os.path.join(folder, f"{p['name']}_{years.replace(' ', '')}.xml"))


def build_gares(folder: str) -> None:
    query = ('[out:json][timeout:90];area["ISO3166-1"="RO"][admin_level=2]->.a;'
             'nwr["railway"~"^(station|halt)$"]["uic_ref"](area.a);out center tags;')
    curl(OVERPASS_URL, os.path.join(folder, "osm.json"), "-A", "gtfs-builder", "--data-urlencode", "data=" + query)
    curl(GEOJSON_URL, os.path.join(folder, "stops.geojson"))
    with open(os.path.join(folder, "osm.json"), encoding="utf-8") as f:
        elements = json.load(f)["elements"]
    with open(os.path.join(folder, "stops.geojson"), encoding="utf-8") as f:
        features = json.load(f)["features"]
    rows = {}
    for x in features:
        lon, lat = x["geometry"]["coordinates"]
        rows[x["properties"]["station_id"]] = (clean_name(x["properties"]["name"]), lat, lon, "vasile")
    far = 0
    for e in elements:
        code = e["tags"]["uic_ref"]
        pos = e.get("center") or e
        if not re.fullmatch(r"53\d{5}", code):
            continue
        old = rows.get(code[2:])
        if old and (abs(old[1] - pos["lat"]) > 0.05 or abs(old[2] - pos["lon"]) > 0.07):
            far += 1  # plus de 5 km d'écart : code mal saisi d'un côté, position d'origine gardée
            logging.warning(f"   ⚠️ {code} {old[0]} : OSM « {e['tags'].get('name')} » trop loin, ignoré")
            continue
        rows[code[2:]] = (old[0] if old else clean_name(e["tags"].get("name", "")), pos["lat"], pos["lon"], "osm")
    with open(GARES_CSV, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";", lineterminator="\n")
        w.writerow(["code", "nom", "lat", "lon", "source"])
        for code in sorted(rows, key=int):
            name, lat, lon, src = rows[code]
            w.writerow([code, name, round(lat, 6), round(lon, 6), src])
    logging.info(f"   gares.csv : {len(rows)} gares, dont {sum(r[3] == 'osm' for r in rows.values())} placées par OSM")


def build(folder: str, dst: str, since: date) -> dict:
    with open(GARES_CSV, encoding="utf-8") as f:
        gares = {r["code"]: r for r in csv.DictReader(f, delimiter=";")}
    trips, times, stops, routes, services, feries, missing = [], [], {}, {}, {}, {}, {}
    count = {}
    for path in sorted(glob.glob(os.path.join(folder, "*.xml"))):
        root = ET.parse(path).getroot()
        mt = next(root.iter("Mt"))
        start, until = max(since, day(mt.get("MtValabilDeLa"))), day(mt.get("MtValabilPinaLa"))
        for train in root.iter("Tren"):
            days = running_days(train, start, until, feries)
            if not days:
                continue
            op, number = train.get("Operator"), train.get("Numar")
            brand = OPERATORS.get(op, (f"Operator {op}", ""))[0]
            if op not in OPERATORS:
                logging.warning(f"   ⚠️ compagnie inconnue {op} (train {number})")
            seq = []
            for code, name, arr, dep in train_stops(train):
                if code not in gares:
                    missing[code] = name  # sans position : arrêt retiré, signalé
                    continue
                stop, name, *pos = FOREIGN.get(code) or (
                    "53" + code if len(code) == 5 and code[0] != "0" else f"RO-{code}", gares[code]["nom"])
                stops[stop] = {**gares[code], "nom": name, **dict(zip(("lat", "lon"), pos))}
                seq.append((stop, arr, dep))
            if len(seq) < 2:
                continue
            bus = number.lower().startswith("auto")
            cat = train.get("CategorieTren")
            label = "Bus" if bus else CATEGORIES.get(cat, "Tren")
            ttype = brand if brand.startswith("Regio") and label == "Regio" else f"{brand} {label}"
            route = f"{op}-{'BUS' if bus else cat}"
            routes[route] = [route, op, cat, "", ttype, "3" if bus else "2"]
            sid = services.setdefault(days, f"s{len(services) + 1}")
            tid = f"{op}-{number}-{min(days):%Y%m%d}"
            trips.append([route, sid, tid, seq[-1][0], re.sub(r"(?i)^auto", "", number), ttype])
            count[ttype] = count.get(ttype, 0) + 1
            for i, (stop, arr, dep) in enumerate(seq, 1):
                hms = [f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}" for t in (arr, dep)]
                times.append([tid, *hms, stop, i])
    if not trips:
        raise RuntimeError("aucun train roumain en circulation dans les fichiers")
    if len({t[2] for t in trips}) != len(trips):
        raise RuntimeError("trip_id en double")
    if missing:
        logging.warning(f"   ⚠️ {len(missing)} gares sans position (relancer avec --gares) : {missing}")
    names = {s: g["nom"] for s, g in stops.items()}
    used_ops = {r[1] for r in routes.values()}
    tables = {
        "agency.txt": [["agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang"]] +
                      [[o, *OPERATORS.get(o, (f"Operator {o}", "https://data.gov.ro")), "Europe/Bucharest", "ro"]
                       for o in sorted(used_ops)],
        "stops.txt": [["stop_id", "stop_name", "stop_lat", "stop_lon"]] +
                     [[s, g["nom"], g["lat"], g["lon"]] for s, g in sorted(stops.items())],
        "routes.txt": [["route_id", "agency_id", "route_short_name", "route_long_name", "route_desc", "route_type"]] +
                      list(routes.values()),
        "trips.txt": [["route_id", "service_id", "trip_id", "trip_headsign", "trip_short_name", "route_desc"]] +
                     [[*t[:3], names[t[3]], *t[4:]] for t in trips],
        "stop_times.txt": [["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"]] + times,
        "calendar_dates.txt": [["service_id", "date", "exception_type"]] +
                              [[s, f"{d:%Y%m%d}", "1"] for ds, s in services.items() for d in sorted(ds)],
    }
    tmp = dst + ".part"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as out:
        for name, rows in tables.items():
            buf = io.StringIO()
            csv.writer(buf, lineterminator="\n").writerows(rows)
            out.writestr(name, buf.getvalue())
    os.replace(tmp, dst)
    every = [d for ds in services for d in ds]
    return {"trajets": len(trips), "passages": len(times), "gares": len(stops), "services": len(services),
            "du": min(every), "au": max(every), "types": dict(sorted(count.items(), key=lambda x: -x[1]))}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", help="dossier des XML déjà téléchargés")
    ap.add_argument("--gares", action="store_true", help="refaire gares.csv (positions des gares) et s'arrêter")
    ap.add_argument("--secours", action="store_true", help="enregistrer aussi le résultat dans ro_secours.zip")
    args = ap.parse_args()
    print("=" * 60)
    print("🚆 Ingestion des horaires de Roumanie (CFR Călători et compagnies privées)")
    print("=" * 60)
    with tempfile.TemporaryDirectory() as tmp:
        if args.gares:
            build_gares(tmp)
            return
        if not args.input:
            try:
                fetch(tmp)
            except subprocess.CalledProcessError as e:
                # 6, 7, 28, 35 : serveur injoignable ; une autre erreur (fichier déplacé...) reste une erreur
                if args.secours or e.returncode not in (6, 7, 28, 35) or not os.path.exists(SECOURS_ZIP):
                    raise
                shutil.copyfile(SECOURS_ZIP, OUTPUT_ZIP)
                text = "data.gov.ro injoignable : copie de secours ROMANIA/ro_secours.zip utilisée"
                print(f"::warning::Roumanie : {text}" if os.environ.get("GITHUB_ACTIONS") == "true" else f"⚠️ {text}")
                return
        stats = build(args.input or tmp, OUTPUT_ZIP, date.today() - timedelta(days=1))
    if args.secours:
        shutil.copyfile(OUTPUT_ZIP, SECOURS_ZIP)
    for k, v in stats.items():
        logging.info(f"   {k} : {v}")
    print(f"\n✅ {OUTPUT_ZIP} ({os.path.getsize(OUTPUT_ZIP) / 1e6:.1f} Mo)")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except Exception as e:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::error::Roumanie : {type(e).__name__} : {' '.join(str(e).split())[:500]}")
        raise
