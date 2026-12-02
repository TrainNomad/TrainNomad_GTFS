"""
Télécharge et prépare le GTFS ferroviaire de Macédoine du Nord (MŽT, Македонски Железници Транспорт).

Source : https://github.com/deryclem/gtfs-north-macedonia (CC0), GTFS construit par un particulier à partir des
extraits d'horaire officiels du gestionnaire d'infrastructure MŽI (mzi.mk). MŽT ne publie pas de GTFS elle-même :
à ne pas activer sans accord (voir operators.json). Tous les trains de voyageurs : Skopje - Kumanovo, Veles,
Gevgelija (frontière grecque), Bitola, et le Gradski Voz Skopje - Zelenikovo.

Particularités :
  - noms de gares en cyrillique ; stop_id en lettres (« SKP » = Skopje), colonne stop_uic quand le code UIC
    existe (65xxxxx) : repris dans stop_code pour le référentiel (referentiel/build_gares_mzt.py)
  - numéro du train dans trip_short_name ; calendar.txt seul, jusqu'au changement de service de décembre 2027

Usage :
    python NORTH_MACEDONIA/ingest_mk_gtfs.py
    python NORTH_MACEDONIA/ingest_mk_gtfs.py --input gtfs-north-macedonia.zip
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

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from ingest_de_gtfs import download  # noqa: E402

OUTPUT_ZIP = os.path.join(BASE_DIR, "mk_gtfs.zip")
SOURCE_URL = "https://github.com/deryclem/gtfs-north-macedonia/raw/main/gtfs-north-macedonia.zip"
TYPE = "MŽT"


def read(z: zipfile.ZipFile, name: str) -> pd.DataFrame:
    return pd.read_csv(z.open(name), dtype=str, keep_default_na=False, encoding="utf-8-sig")


def build(src: str, dst: str) -> dict:
    since = (date.today() - timedelta(days=1)).strftime("%Y%m%d")
    with zipfile.ZipFile(src) as z:
        names = set(z.namelist())
        agency, routes, stops, trips, st = (read(z, n) for n in ("agency.txt", "routes.txt", "stops.txt",
                                                                  "trips.txt", "stop_times.txt"))
        cal = read(z, "calendar.txt") if "calendar.txt" in names else pd.DataFrame(columns=["service_id"])
        cd = read(z, "calendar_dates.txt") if "calendar_dates.txt" in names else pd.DataFrame(columns=["service_id"])

    # trajets qui circulent à partir d'hier, trains seulement
    active = set(cal.loc[cal["end_date"] >= since, "service_id"]) if "end_date" in cal else set()
    if "date" in cd:
        active |= set(cd.loc[(cd["date"] >= since) & (cd["exception_type"] == "1"), "service_id"])
    routes = routes[routes["route_type"].isin({"2"} | {str(t) for t in range(100, 118)})].copy()
    trips = trips[trips["route_id"].isin(set(routes["route_id"])) & trips["service_id"].isin(active)].copy()
    trips["trip_short_name"] = trips.get("trip_short_name", "").map(lambda s: s if re.fullmatch(r"\d+", s) else "")
    trips["route_desc"] = TYPE
    routes["route_desc"] = TYPE

    st = st[st["trip_id"].isin(set(trips["trip_id"]))]
    counts = st.groupby("trip_id").size()
    st = st[st["trip_id"].isin(counts[counts >= 2].index)]
    trips = trips[trips["trip_id"].isin(set(st["trip_id"]))]
    if trips.empty:
        raise ValueError("aucun train dans le flux")
    stops = stops[stops["stop_id"].isin(set(st["stop_id"]))].copy()
    # code UIC (quand il existe) dans stop_code, que lit le référentiel
    if "stop_uic" in stops:
        stops["stop_code"] = stops["stop_uic"]
    routes = routes[routes["route_id"].isin(set(trips["route_id"]))]
    services = set(trips["service_id"])
    cal, cd = cal[cal["service_id"].isin(services)], cd[cd["service_id"].isin(services)]

    keep = lambda df, cols: df[[c for c in cols if c in df]]  # noqa: E731
    tables = {
        "agency.txt": keep(agency, ("agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang")),
        "routes.txt": keep(routes, ("route_id", "agency_id", "route_short_name", "route_long_name", "route_desc",
                                    "route_type")),
        "stops.txt": keep(stops, ("stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon")),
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
    return {"du": cal["start_date"].min() if len(cal) else "", "au": cal["end_date"].max() if len(cal) else "",
            "trajets": len(trips), "passages": len(st), "gares": len(stops),
            "gares_avec_uic": int((stops.get("stop_code", pd.Series(dtype=str)) != "").sum())}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", help="zip GTFS déjà téléchargé")
    args = ap.parse_args()
    print("=" * 60)
    print("🚆 Ingestion GTFS Macédoine du Nord (MŽT)")
    print("=" * 60)
    raw = args.input or OUTPUT_ZIP + ".raw"
    try:
        if not args.input:
            download(SOURCE_URL, raw)
        stats = build(raw, OUTPUT_ZIP)
    finally:
        if not args.input and os.path.exists(raw):
            os.remove(raw)
    for k, v in stats.items():
        logging.info(f"   {k} : {v}")
    print(f"\n✅ {OUTPUT_ZIP} ({os.path.getsize(OUTPUT_ZIP) / 1e3:.0f} ko)")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except Exception as e:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::error::Macédoine du Nord : {type(e).__name__} : {' '.join(str(e).split())[:500]}")
        raise
