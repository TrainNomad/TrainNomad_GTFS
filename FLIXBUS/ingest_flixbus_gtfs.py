"""
Télécharge le GTFS officiel Flix (FlixBus + FlixTrain) et n'en garde que les bus FlixBus.

Source : https://gtfs.gis.flix.tech/gtfs_generic_eu.zip (~35 Mo ; le même flux que FLIXTRAIN)
Environ 2 100 arrêts et 43 000 trajets dans 30 pays.

Particularités :
  - FlixBus (route_type 3) et FlixTrain (route_type 2) dans le même flux : on ne garde que le 3
  - arrêts « Paris (Bercy Seine) », « Milan (Lampugnano) » : ville puis arrêt, en anglais ; sans UIC.
    Ils sont rattachés à leur ville par le référentiel (referentiel/build_gares_flixbus.py, codes
    FLIXBUS:<stop_id>), jamais à une gare voisine : un arrêt de bus n'est pas la gare d'à côté
  - stop_code du flux (code Flix) vidé : build_network.py le lirait sinon comme un id de stations.csv
  - pas de numéro de course ; horaires en UTC (agency_timezone), chaque arrêt a son stop_timezone
  - shapes.txt et transfers.txt retirés

Usage :
    python FLIXBUS/ingest_flixbus_gtfs.py
    python FLIXBUS/ingest_flixbus_gtfs.py --input flix.zip   (flux déjà téléchargé)
"""
import argparse
import io
import logging
import os
import sys
import zipfile

import pandas as pd

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from ingest_de_gtfs import download, read  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

OUTPUT_ZIP = os.path.join(BASE_DIR, "flixbus_gtfs.zip")
FLIX_GTFS_URL = "https://gtfs.gis.flix.tech/gtfs_generic_eu.zip"
# « Waypoint » (« Smilnytsia border waypoint »), contrôle britannique (« C4T All4Trucks (Pre UK Check) »), ou
# terminal ferry / Eurotunnel entre parenthèses (« Calais (DFDS Ferry) », « Dover (Irish Ferries) »).
# « Turku, Ferry Terminal » et les aires de service (vrais arrêts où l'on monte et descend) n'en font pas partie.
TECHNICAL_STOP = r"(?i)waypoint|UK Check|\([^)]*(?:Ferry|Ferries|Eurotunnel)\)"
FILES_KEPT = ["agency.txt", "feed_info.txt", "routes.txt", "stops.txt", "trips.txt",
              "calendar.txt", "calendar_dates.txt", "stop_times.txt"]


def build(src: str, dst: str) -> dict:
    with zipfile.ZipFile(src) as z:
        tables = {n: read(z, n) for n in FILES_KEPT if n in z.namelist()}
    routes, trips, st = tables["routes.txt"], tables["trips.txt"], tables["stop_times.txt"]
    stats = {"trips_total": len(trips)}

    # bus uniquement (route_type 3 ; 200-299 = types étendus des cars)
    rt = pd.to_numeric(routes["route_type"], errors="coerce").fillna(-1).astype(int)
    routes = routes[(rt == 3) | rt.between(200, 299)]
    trips = trips[trips["route_id"].isin(routes["route_id"])]
    st = st[st["trip_id"].isin(set(trips["trip_id"]))]
    services = set(trips["service_id"])

    # arrêts techniques (embarquement ferry ou Eurotunnel, contrôle aux frontières : « Calais (P&O Ferry) »,
    # « Folkestone (Eurotunnel) », « Puttgarden (Ferry) Waypoint ») : publiés comme des arrêts normaux, mais on
    # n'y monte ni n'y descend. Gardés, le moteur y inventait des correspondances (descendre du car à Calais
    # (Eurotunnel), en reprendre un autre au terminal ferry voisin). Retirés des trajets : les horaires des
    # autres arrêts ne changent pas.
    names = tables["stops.txt"].set_index("stop_id")["stop_name"]
    technical = set(names[names.str.contains(TECHNICAL_STOP, regex=True)].index)
    if technical:
        before = len(st)
        st = st[~st["stop_id"].isin(technical)]
        stats["passages_techniques_retires"] = before - len(st)
        stats["arrets_techniques"] = sorted(names[list(technical & set(names.index))].unique())

    stops = tables["stops.txt"]
    used = set(st["stop_id"])
    parents = set(stops.loc[stops["stop_id"].isin(used), "parent_station"]) - {""}
    stops = stops[stops["stop_id"].isin(used | parents)].copy()
    if "stop_code" in stops.columns:
        stops["stop_code"] = ""
    if "stop_desc" in stops.columns:
        stops["stop_desc"] = ""

    tables.update({
        "routes.txt": routes, "trips.txt": trips, "stop_times.txt": st, "stops.txt": stops,
        "agency.txt": tables["agency.txt"][tables["agency.txt"]["agency_id"].isin(routes["agency_id"])],
    })
    for n in ("calendar.txt", "calendar_dates.txt"):
        if n in tables:
            tables[n] = tables[n][tables[n]["service_id"].isin(services)]
    tmp = dst + ".part"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as out:
        for name, df in tables.items():
            buf = io.StringIO()
            df.to_csv(buf, index=False)
            out.writestr(name, buf.getvalue())
    os.replace(tmp, dst)
    stats.update({"trips_kept": len(trips), "stop_times": len(st), "stops": len(used)})
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", help="GTFS Flix déjà téléchargé")
    args = ap.parse_args()
    print("=" * 60)
    print("🚌 Ingestion GTFS FlixBus")
    print("=" * 60)
    raw = args.input or OUTPUT_ZIP + ".raw"
    try:
        if not args.input:
            download(FLIX_GTFS_URL, raw)
        stats = build(raw, OUTPUT_ZIP)
    finally:
        if not args.input and os.path.exists(raw):
            os.remove(raw)
    for k, v in stats.items():
        logging.info(f"   {k} : {v}")
    print(f"\n✅ GTFS FlixBus prêt : {OUTPUT_ZIP} ({os.path.getsize(OUTPUT_ZIP) / 1e6:.1f} Mo)")
    print("➡️  Puis : python referentiel/build_gares_flixbus.py et python referentiel/fusion.py")


if __name__ == "__main__":
    main()
