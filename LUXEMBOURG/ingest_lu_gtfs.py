"""
Télécharge et prépare le GTFS ferroviaire luxembourgeois : CFL (Chemins de Fer Luxembourgeois), RE, RB, et les
trains transfrontaliers vers Trèves, Arlon, Gouvy, Thionville et Longwy.

Source : Administration des transports publics, « Horaires et arrêts des transport publics (GTFS) » sur
data.public.lu (licence CC-BY : attribution « Administration des transports publics »), tous les transports publics du pays (AVL, Luxtram, RGTR, TICE, CFL). Un nouveau fichier
paraît chaque semaine sous un nom daté (gtfs-20261216-20270702.zip) : l'adresse est lue dans la fiche du jeu de
données (API udata), en prenant le fichier qui couvre aujourd'hui, sinon le plus récent. Un fichier trop court est
prolongé par build_network.py (horaires estimés, comme DB et PKP).

Structure du flux :
  - agency.txt : CFL = "Chemins de Fer Luxembourgeois" ; fuseau Europe/Berlin (même heure que Luxembourg)
  - routes.txt : route_type 2 = trains, route_short_name = catégorie (IC, RE, RB, TER, TGV) ; 3 = bus
  - trips.txt : trip_short_name = numéro du train ("02800"), zéros de tête retirés
  - stops.txt : stop_id national à 12 chiffres ("000200405060"), pas un UIC ; les 4 premiers chiffres donnent le
    pays (0002 Luxembourg, 0003 Belgique, 0004 France, 0005 Allemagne). Noms "Ettelbruck, Gare",
    "Trier, Hauptbahnhof" : la précision après la virgule est retirée ("Ettelbruck", "Trier Hbf")

Ce que fait le script :
  ✓ trains CFL seuls (route_type 2) : ni bus, ni tram
  ✓ TGV écartés : le TGV Paris - Luxembourg est publié en entier par la SNCF (ici seulement sa partie
    luxembourgeoise). Les IC de la SNCB, TER de la SNCF et RE de la DB présents ici sont écartés par
    build_network.py (même numéro, déjà publiés par un flux chargé avant : DEDUP_AGAINST_EARLIER)
  ✓ type du train dans route_desc ("CFL Regional-Express"), numéro sans zéros de tête
  ✓ trajets sans aucun jour de circulation à partir d'hier écartés ; points de simple passage retirés
  ✓ shapes.txt, frequencies.txt et transfers.txt non repris

Usage :
    python LUXEMBOURG/ingest_lu_gtfs.py
    python LUXEMBOURG/ingest_lu_gtfs.py --input gtfs.zip   (fichier déjà téléchargé)
"""
import argparse
import io
import logging
import os
import re
import sys
import zipfile
from datetime import date, timedelta

import pandas as pd
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from ingest_de_gtfs import download  # noqa: E402

OUTPUT_ZIP = os.path.join(BASE_DIR, "lu_gtfs.zip")
DATASET_API = "https://data.public.lu/api/1/datasets/horaires-et-arrets-des-transport-publics-gtfs/"
RE_PERIOD = re.compile(r"gtfs-(\d{8})-(\d{8})\.zip$", re.I)

CFL_AGENCY = "Chemins de Fer Luxembourgeois"
RAIL_ROUTE_TYPES = {"2"}
EXCLUDED_CATEGORIES = {"TGV"}
CATEGORIES = {"IC": "CFL InterCity", "RE": "CFL Regional-Express", "RB": "CFL Regionalbunn", "TER": "CFL TER"}
# "Ettelbruck, Gare" -> "Ettelbruck" ; gares allemandes : "Trier, Hauptbahnhof" -> "Trier Hbf"
NAME_SUFFIXES = {"gare": "", "gare centrale": "", "gare sncf": "", "bahnhof": "", "hauptbahnhof": " Hbf", "station": ""}

FILES_KEPT = ["agency.txt", "routes.txt", "stops.txt", "trips.txt", "calendar.txt", "calendar_dates.txt",
              "stop_times.txt"]


def latest_url() -> str:
    """Adresse du GTFS en vigueur : celui dont la période couvre aujourd'hui, sinon le plus récent."""
    r = requests.get(DATASET_API, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}, timeout=60)
    r.raise_for_status()
    files = []
    for res in r.json().get("resources", []):
        url = res.get("url") or ""
        m = RE_PERIOD.search(url)
        if m:
            files.append((m.group(1), m.group(2), res.get("created_at") or res.get("last_modified") or "", url))
    if not files:
        raise RuntimeError("aucun fichier gtfs-AAAAMMJJ-AAAAMMJJ.zip dans la fiche data.public.lu")
    today = date.today().strftime("%Y%m%d")
    current = [f for f in files if f[0] <= today <= f[1]]
    # le plus récemment publié parmi ceux en vigueur (un fichier corrigé remplace le précédent), sinon le dernier
    start, end, _, url = max(current or files, key=lambda f: (f[2], f[0]))
    logging.info(f"   fichier retenu : {url.rsplit('/', 1)[-1]} (du {start} au {end})")
    return url


def read(z: zipfile.ZipFile, name: str, usecols=None) -> pd.DataFrame:
    return pd.read_csv(z.open(name), dtype=str, keep_default_na=False, encoding="utf-8-sig", usecols=usecols)


def running_services(cal: pd.DataFrame, cd: pd.DataFrame, since: str) -> set:
    """service_id ayant au moins un jour de circulation à partir de since (AAAAMMJJ)."""
    out = set(cal.loc[cal["end_date"] >= since, "service_id"]) if "end_date" in cal else set()
    if "date" in cd:
        out |= set(cd.loc[(cd["exception_type"] == "1") & (cd["date"] >= since), "service_id"])
    return out


def clean_name(name: str, stop_id: str = "") -> str:
    """"Ettelbruck, Gare" -> "Ettelbruck" ; "Trier, Hauptbahnhof" -> "Trier Hbf" ; gares allemandes (stop_id 0005…) :
    "Trier, Süd" -> "Trier Süd", "Konz, Karthaus" -> "Konz Karthaus" (nom DB) ; autre précision gardée."""
    name = " ".join(name.split())
    head, sep, tail = name.rpartition(",")
    if sep and tail.strip().lower() in NAME_SUFFIXES:
        return head.strip() + NAME_SUFFIXES[tail.strip().lower()]
    if sep and stop_id.startswith("0005"):
        return f"{head.strip()} {tail.strip()}"
    return name


def build(src: str, dst: str, since: str | None = None) -> dict:
    stats = {}
    since = since or (date.today() - timedelta(days=1)).strftime("%Y%m%d")
    with zipfile.ZipFile(src) as z:
        names = set(z.namelist())
        agency, routes, stops = read(z, "agency.txt"), read(z, "routes.txt"), read(z, "stops.txt")
        trips = read(z, "trips.txt")
        cal = read(z, "calendar.txt") if "calendar.txt" in names else pd.DataFrame(columns=["service_id"])
        cd = read(z, "calendar_dates.txt") if "calendar_dates.txt" in names else pd.DataFrame(columns=["service_id"])
        # 1. trains CFL seuls (le flux compte surtout des bus)
        cfl = set(agency.loc[agency["agency_name"].str.strip() == CFL_AGENCY, "agency_id"])
        if not cfl:
            raise RuntimeError(f"compagnie « {CFL_AGENCY} » absente de agency.txt : {sorted(agency['agency_name'])}")
        stats["lignes_total"] = len(routes)
        routes = routes[routes["agency_id"].isin(cfl) & routes["route_type"].isin(RAIL_ROUTE_TYPES)].copy()
        routes["route_short_name"] = routes["route_short_name"].str.strip()
        stats["categories"] = sorted(routes["route_short_name"])
        routes = routes[~routes["route_short_name"].str.upper().isin(EXCLUDED_CATEGORIES)]
        trips = trips[trips["route_id"].isin(set(routes["route_id"]))]
        trips = trips[trips["service_id"].isin(running_services(cal, cd, since))].copy()
        keep = set(trips["trip_id"])
        parts = []
        for chunk in pd.read_csv(z.open("stop_times.txt"), dtype=str, keep_default_na=False, encoding="utf-8-sig",
                                 chunksize=1_000_000):
            parts.append(chunk[chunk["trip_id"].isin(keep)])
        st = pd.concat(parts) if parts else pd.DataFrame(columns=["trip_id", "stop_id"])
    stats["lignes_train"] = len(routes)
    unknown = sorted(set(routes["route_short_name"]) - set(CATEGORIES))
    if unknown:
        logging.warning(f"   ⚠️ catégories de train inconnues (type « CFL Train ») : {unknown}")

    # 2. type du train (route_desc) et numéro sans zéros de tête
    routes["route_desc"] = routes["route_short_name"].map(CATEGORIES).fillna("CFL Train")
    trips = trips.drop(columns=["route_desc"], errors="ignore").merge(routes[["route_id", "route_desc"]],
                                                                      on="route_id", how="left")
    trips["trip_short_name"] = trips["trip_short_name"].str.strip().str.lstrip("0")

    # 3. points de simple passage retirés ; trajets d'un seul arrêt écartés
    if "pickup_type" in st and "drop_off_type" in st:
        st = st[~((st["pickup_type"] == "1") & (st["drop_off_type"] == "1"))]
    counts = st.groupby("trip_id").size()
    st = st[st["trip_id"].isin(counts[counts >= 2].index)]
    trips = trips[trips["trip_id"].isin(set(st["trip_id"]))]

    # 4. tables réduites à ce qui sert ; noms des gares sans ", Gare"
    used = set(st["stop_id"])
    parents = set(stops.loc[stops["stop_id"].isin(used), "parent_station"]) - {""} if "parent_station" in stops else set()
    stops = stops[stops["stop_id"].isin(used | parents)].copy()
    stops["stop_name"] = [clean_name(n, i) for n, i in zip(stops["stop_name"], stops["stop_id"])]
    routes = routes[routes["route_id"].isin(set(trips["route_id"]))]
    agency = agency[agency["agency_id"].isin(set(routes["agency_id"]))]
    services = set(trips["service_id"])
    cal = cal[cal["service_id"].isin(services)]
    cd = cd[cd["service_id"].isin(services)]
    routes = routes[[c for c in ("route_id", "agency_id", "route_short_name", "route_long_name", "route_desc",
                                 "route_type") if c in routes]]
    trips = trips[[c for c in ("route_id", "service_id", "trip_id", "trip_headsign", "trip_short_name",
                               "direction_id", "route_desc") if c in trips]]
    st = st[[c for c in ("trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "pickup_type",
                         "drop_off_type") if c in st]]
    stops = stops[[c for c in ("stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon", "location_type",
                               "parent_station", "stop_timezone") if c in stops]]
    if trips.empty:
        raise RuntimeError("aucun train CFL en circulation dans le fichier")

    tables = {"agency.txt": agency, "routes.txt": routes, "stops.txt": stops, "trips.txt": trips,
              "calendar.txt": cal, "calendar_dates.txt": cd, "stop_times.txt": st}
    tmp = dst + ".part"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as out:
        for name, df in tables.items():
            if name in ("calendar.txt", "calendar_dates.txt") and df.empty:
                continue
            buf = io.StringIO()
            df.to_csv(buf, index=False, lineterminator="\n")
            out.writestr(name, buf.getvalue())
    os.replace(tmp, dst)

    days = pd.concat([cal.get("start_date", pd.Series(dtype=str)), cal.get("end_date", pd.Series(dtype=str)),
                      cd.get("date", pd.Series(dtype=str))])
    stats.update({"du": days.min() if len(days) else "", "au": days.max() if len(days) else "",
                  "trajets": len(trips), "passages": len(st), "gares": len(stops),
                  "types": trips["route_desc"].value_counts().to_dict()})
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", help="GTFS data.public.lu déjà téléchargé")
    ap.add_argument("--depuis", help="AAAAMMJJ : garder les trajets qui roulent à partir de ce jour (défaut : hier)")
    args = ap.parse_args()
    print("=" * 60)
    print("🚆 Ingestion GTFS Luxembourg (CFL)")
    print("=" * 60)
    raw = args.input or OUTPUT_ZIP + ".raw"
    try:
        if not args.input:
            download(latest_url(), raw)
        stats = build(raw, OUTPUT_ZIP, args.depuis)
    finally:
        if not args.input and os.path.exists(raw):
            os.remove(raw)
    for k, v in stats.items():
        logging.info(f"   {k} : {v}")
    print(f"\n✅ {OUTPUT_ZIP} ({os.path.getsize(OUTPUT_ZIP) / 1e6:.1f} Mo)")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except Exception as e:
        # message visible dans le résumé du workflow (sinon seulement « code 1 » au fond du journal)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::error::Luxembourg : {type(e).__name__} : {' '.join(str(e).split())[:500]}")
        raise
