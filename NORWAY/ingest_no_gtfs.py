"""
Télécharge et prépare le GTFS ferroviaire norvégien : Vy (trains régionaux et grandes lignes, Oslo - Bergen,
Oslo - Göteborg, Oslo - Karlstad par Vy Tåg, chemin de fer de Flåm), SJ Nord (Oslo - Trondheim - Bodø, Røros,
Åndalsnes, Storlien), Go-Ahead Norge (Oslo - Kristiansand - Stavanger, Jærbanen) et Flytoget (train de l'aéroport
d'Oslo).

Source : Entur, plateforme nationale officielle des transports publics norvégiens (licence NLOD, sans clé).
Un GTFS par compagnie (« codespace ») : rb_<codespace>-aggregated-gtfs.zip sur
https://storage.googleapis.com/marduk-production/outbound/gtfs/ (VYG = Vy, GOA = Go-Ahead, SJN = SJ Nord,
FLT = Flytoget). Les quatre flux sont réunis en un seul.

Particularités :
  - pas de trip_short_name : le numéro du train est au début du trip_id
    ("SJN:ServiceJourney:43-LOD_30155-R" = train 43 Oslo S - Trondheim S, "VYG:ServiceJourney:1002_791877-R" =
    train 1002). Un code non numérique ("BUS-358", "B43-AA", "X80043AA") = bus de remplacement (Buss for tog) :
    gardé en bus (route_type 3), sans numéro. Flytoget : pas de numéro public.
  - stop_id = quai (NSR:Quay:551) ; ramené à la gare (parent_station NSR:StopPlace:337 = Oslo S) pour le
    référentiel (referentiel/build_gares_vy.py). Aucun code UIC dans le flux.
  - type du train selon la ligne : F = Fjerntog (grandes lignes, F4 Oslo - Bergen), RE / RX = Regionekspress,
    R = Regiontog, L = Lokaltog ; précédé de la compagnie (« Vy Fjerntog », « SJ Nord Regiontog »)

Usage :
    python NORWAY/ingest_no_gtfs.py
    python NORWAY/ingest_no_gtfs.py --input-dir dossier   (rb_vyg-aggregated-gtfs.zip... déjà téléchargés)
"""
import argparse
import io
import logging
import os
import re
import shutil
import sys
import tempfile
import zipfile
from datetime import date, timedelta

import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from ingest_de_gtfs import download  # noqa: E402

OUTPUT_ZIP = os.path.join(BASE_DIR, "no_gtfs.zip")
BASE_URL = "https://storage.googleapis.com/marduk-production/outbound/gtfs/rb_{}-aggregated-gtfs.zip"
CODESPACES = ["vyg", "goa", "sjn", "flt"]
RAIL_ROUTE_TYPES = {"2"} | {str(t) for t in range(100, 118)}

# agency_name -> marque affichée (build_network.py rattache SJ Nord, Go-Ahead et Flytoget à leur compagnie)
BRANDS = {"Vy": "Vy", "Vy Tåg": "Vy", "SJ Nord": "SJ Nord", "Go-Ahead Norge AS": "Go-Ahead", "Flytoget": "Flytoget"}
CATEGORIES = [(r"F\d", "Fjerntog"), (r"R[EX]\d", "Regionekspress"), (r"R\d", "Regiontog"), (r"L\d", "Lokaltog")]


def read(z: zipfile.ZipFile, name: str) -> pd.DataFrame:
    return pd.read_csv(z.open(name), dtype=str, keep_default_na=False, encoding="utf-8-sig")


def category(short: str) -> str:
    for pattern, label in CATEGORIES:
        if re.match(pattern, short or ""):
            return label
    return "Tog"


def load(src: str, since: str) -> dict:
    with zipfile.ZipFile(src) as z:
        names = set(z.namelist())
        t = {n: read(z, n + ".txt") for n in ("agency", "routes", "stops", "trips", "stop_times")}
        t["calendar_dates"] = read(z, "calendar_dates.txt") if "calendar_dates.txt" in names else \
            pd.DataFrame(columns=["service_id", "date", "exception_type"])
        t["calendar"] = read(z, "calendar.txt") if "calendar.txt" in names else pd.DataFrame(columns=["service_id"])
    cal, cd = t["calendar"], t["calendar_dates"]
    active = set(cal.loc[cal["end_date"] >= since, "service_id"]) if "end_date" in cal else set()
    active |= set(cd.loc[(cd["date"] >= since) & (cd["exception_type"] == "1"), "service_id"])
    routes = t["routes"][t["routes"]["route_type"].isin(RAIL_ROUTE_TYPES)].copy()
    t["trips"] = t["trips"][t["trips"]["route_id"].isin(set(routes["route_id"])) &
                            t["trips"]["service_id"].isin(active)].copy()
    t["routes"] = routes
    return t


def build(sources: list[str], dst: str) -> dict:
    since = (date.today() - timedelta(days=1)).strftime("%Y%m%d")
    feeds = [load(s, since) for s in sources]
    agency, routes, stops, trips, st, cal, cd = (pd.concat([f[n] for f in feeds], ignore_index=True) for n in (
        "agency", "routes", "stops", "trips", "stop_times", "calendar", "calendar_dates"))
    agency = agency.drop_duplicates("agency_id")
    stops = stops.drop_duplicates("stop_id")
    unknown = sorted(set(agency.loc[agency["agency_id"].isin(set(routes["agency_id"])), "agency_name"]) - set(BRANDS))
    if unknown:
        logging.warning(f"   ⚠️ compagnies inconnues (marque = leur nom) : {unknown}")

    # numéro du train au début du trip_id ; code non numérique = bus de remplacement
    code = trips["trip_id"].str.replace(r"^[A-Z]+:ServiceJourney:", "", regex=True)
    code = code.str.replace(r"_[^_]*$", "", regex=True)
    number = code.str.extract(r"^(\d+)(?:-|$)", expand=False).fillna("")
    trips["bus"] = number == ""
    trips["trip_short_name"] = number
    brand = routes["agency_id"].map(dict(zip(agency["agency_id"], agency["agency_name"]))).fillna("")
    routes["brand"] = brand.map(lambda a: BRANDS.get(a, a or "Tog"))
    trips = trips.merge(routes[["route_id", "brand", "route_short_name"]], on="route_id", how="left")
    # Flytoget : trip_id technique, pas de numéro public ; ses quelques bus ont leur propre trip_id (non numérique)
    trips.loc[trips["brand"] == "Flytoget", "trip_short_name"] = ""
    trips.loc[trips["brand"] == "Flytoget", "bus"] = trips["trip_id"].str.contains(r"ServiceJourney:\d+_", regex=True)
    trips["route_desc"] = [
        f"{b} Buss for tog" if bus else b if b == "Flytoget" else f"{b} {category(s)}"
        for b, s, bus in zip(trips["brand"], trips["route_short_name"], trips["bus"])]
    # bus de remplacement : ligne à part en route_type 3
    bus_routes = routes[routes["route_id"].isin(set(trips.loc[trips["bus"], "route_id"]))].copy()
    bus_routes["route_type"] = "3"
    bus_routes["route_id"] = bus_routes["route_id"] + ":BUS"
    trips.loc[trips["bus"], "route_id"] = trips.loc[trips["bus"], "route_id"] + ":BUS"
    routes = pd.concat([routes, bus_routes], ignore_index=True)
    routes["route_desc"] = routes["brand"]

    # quai -> gare (parent_station)
    parent = dict(zip(stops["stop_id"], stops.get("parent_station", pd.Series(dtype=str))))
    st = st[st["trip_id"].isin(set(trips["trip_id"]))].copy()
    st["stop_id"] = st["stop_id"].map(lambda s: parent.get(s) or s)
    if "pickup_type" in st and "drop_off_type" in st:
        st = st[~((st["pickup_type"] == "1") & (st["drop_off_type"] == "1"))]
    st["seq"] = st["stop_sequence"].astype(int)
    st = st.sort_values(["trip_id", "seq"])
    # même gare deux fois de suite (deux quais) : un seul arrêt
    st = st[~((st["trip_id"] == st["trip_id"].shift()) & (st["stop_id"] == st["stop_id"].shift()))]
    counts = st.groupby("trip_id").size()
    st = st[st["trip_id"].isin(counts[counts >= 2].index)].drop(columns="seq")
    trips = trips[trips["trip_id"].isin(set(st["trip_id"]))]
    if trips.empty:
        raise ValueError("aucun train dans les flux Entur")

    stops = stops[stops["stop_id"].isin(set(st["stop_id"]))].copy()
    stops["stop_name"] = stops["stop_name"].str.replace(r"\s+(stasjon|station)$", "", regex=True)
    routes = routes[routes["route_id"].isin(set(trips["route_id"]))]
    agency = agency[agency["agency_id"].isin(set(routes["agency_id"]))]
    services = set(trips["service_id"])
    cal, cd = cal[cal["service_id"].isin(services)], cd[cd["service_id"].isin(services)]
    cd = cd[cd["date"] >= since] if "date" in cd else cd

    keep = lambda df, cols: df[[c for c in cols if c in df]]  # noqa: E731
    tables = {
        "agency.txt": keep(agency, ("agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang")),
        "routes.txt": keep(routes, ("route_id", "agency_id", "route_short_name", "route_long_name", "route_desc",
                                    "route_type")),
        "stops.txt": keep(stops, ("stop_id", "stop_name", "stop_lat", "stop_lon")),
        "trips.txt": keep(trips, ("route_id", "service_id", "trip_id", "trip_headsign", "trip_short_name",
                                  "direction_id", "route_desc")),
        "calendar.txt": cal, "calendar_dates.txt": cd,
        "stop_times.txt": keep(st, ("trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence",
                                    "pickup_type", "drop_off_type")),
    }
    tmp = dst + ".part"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as out:
        for name, df in tables.items():
            if name in ("calendar.txt", "calendar_dates.txt") and df.empty:
                continue
            buf = io.StringIO()
            df.to_csv(buf, index=False, lineterminator="\n")
            out.writestr(name, buf.getvalue())
    os.replace(tmp, dst)
    return {"du": cd["date"].min() if len(cd) else "", "au": cd["date"].max() if len(cd) else "",
            "trains": int((~trips["bus"]).sum()), "bus_de_remplacement": int(trips["bus"].sum()),
            "trains_sans_numero": int(((~trips["bus"]) & (trips["trip_short_name"] == "")).sum()),
            "passages": len(st), "gares": len(stops), "types": trips["route_desc"].value_counts().to_dict()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input-dir", help="dossier où sont déjà rb_<codespace>-aggregated-gtfs.zip")
    args = ap.parse_args()
    print("=" * 60)
    print("🚆 Ingestion GTFS Norvège (Vy, SJ Nord, Go-Ahead, Flytoget)")
    print("=" * 60)
    work = args.input_dir or tempfile.mkdtemp(prefix="no_gtfs_")
    try:
        sources = []
        for cs in CODESPACES:
            path = os.path.join(work, f"rb_{cs}-aggregated-gtfs.zip")
            if not args.input_dir:
                download(BASE_URL.format(cs), path)
            sources.append(path)
        stats = build(sources, OUTPUT_ZIP)
    finally:
        if not args.input_dir:
            shutil.rmtree(work, ignore_errors=True)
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
            print(f"::error::Norvège : {type(e).__name__} : {' '.join(str(e).split())[:500]}")
        raise
