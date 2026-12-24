"""
Cars longue distance de Grande-Bretagne (National Express, Scottish Citylink, Ember) : un GTFS par compagnie,
extrait du GTFS national du Bus Open Data Service.

Source : Bus Open Data Service (BODS, ministère des Transports britannique, DfT), GTFS de tout le pays, sans
compte ni clé : https://data.bus-data.dft.gov.uk/timetable/download/gtfs-file/all/ (Open Government Licence)
Il pèse ~2 Go (12 Go décompressé) parce qu'il contient tous les bus du pays (plus d'un millier de compagnies),
dont 5 Go de tracés (shapes.txt). Il est lu par morceaux et seuls les cars des compagnies de COMPAGNIES sont
gardés : quelques Mo au total. shapes.txt n'est pas repris : les tracés sont calculés sur les routes par
traces/build_traces_paco.py (OSRM), comme pour ALSA.

Noms d'arrêts : le GTFS ne donne que le nom court (« Coach Station », « Forge Road »). La localité vient de
NaPTAN (base officielle des arrêts du DfT, même licence) : « Bristol (Bus and Coach Station) », comme les cars
express régionaux (« Ville (arrêt) »).

FlixBus UK n'est pas repris (déjà dans le flux FlixBus). Megabus ne figure pas dans le GTFS du BODS.

Usage :
    python UK_COACH/ingest_uk_coach.py
    python UK_COACH/ingest_uk_coach.py --input itm_all_gtfs.zip          (GTFS national déjà téléchargé)
    python UK_COACH/ingest_uk_coach.py --input all.zip --naptan naptan.csv
"""
import argparse
import io
import logging
import os
import subprocess
import sys
import zipfile

import numpy as np
import pandas as pd

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from ingest_de_gtfs import download, read  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BODS_GTFS_URL = "https://data.bus-data.dft.gov.uk/timetable/download/gtfs-file/all/"
NAPTAN_URL = "https://naptan.api.dft.gov.uk/v1/access-nodes?dataFormat=csv"
# opérateur TrainNomad -> (code NOC de la compagnie dans agency.txt, GTFS produit)
COMPAGNIES = {
    "NATIONAL_EXPRESS": ("NATX", "national_express_gtfs.zip"),
    "SCOTTISH_CITYLINK": ("SCLK", "scottish_citylink_gtfs.zip"),
    "EMBER": ("EMBR", "ember_gtfs.zip"),
}
# premier -> dernier arrêt à vol d'oiseau : en dessous, navette d'aéroport ou service local
LONG_KM = 40
CHUNK = 2_000_000


def haversine_km(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
    a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * np.arcsin(np.sqrt(a))


def chunks(z: zipfile.ZipFile, name: str):
    return pd.read_csv(z.open(name), dtype=str, keep_default_na=False, encoding="utf-8-sig", chunksize=CHUNK)


def download_csv(url: str, dest: str) -> None:
    """NaPTAN (CSV, ~100 Mo) : curl, qui passe aussi quand un antivirus intercepte le SSL de Python en local."""
    logging.info(f"📥 Téléchargement {url}")
    subprocess.run(["curl", "-sSfL", "--retry", "4", "-m", "1200", "-o", dest, url], check=True)
    with open(dest, encoding="utf-8-sig") as f:
        if not f.readline().startswith("ATCOCode"):
            raise RuntimeError(f"{url} : réponse qui n'est pas le CSV NaPTAN")
    logging.info(f"   ✅ {os.path.getsize(dest) / 1e6:.1f} Mo")


def localities(path: str) -> dict:
    """ATCOCode -> localité NaPTAN (la ville : localité parente si l'arrêt est dans un quartier)."""
    df = pd.read_csv(path, dtype=str, keep_default_na=False, usecols=["ATCOCode", "LocalityName", "ParentLocalityName"])
    town = df["ParentLocalityName"].where(df["ParentLocalityName"] != "", df["LocalityName"])
    return dict(zip(df["ATCOCode"], town))


def stop_name(name: str, town: str) -> str:
    """« Ville (arrêt) », sauf si le nom commence déjà par la ville (« Bristol Bus Station »)."""
    name = " ".join(name.split())
    if not town or name.lower().startswith(town.lower()):
        return name
    return f"{town} ({name})"


def build(src: str, naptan: str) -> dict:
    stats = {}
    with zipfile.ZipFile(src) as z:
        agency = read(z, "agency.txt")
        routes = read(z, "routes.txt")
        rt = pd.to_numeric(routes["route_type"], errors="coerce").fillna(-1).astype(int)
        routes = routes[(rt == 3) | rt.between(200, 299)]
        agency_of = {noc: set(agency.loc[agency["agency_noc"] == noc, "agency_id"]) for noc, _ in COMPAGNIES.values()}
        all_agencies = set().union(*agency_of.values())
        routes = routes[routes["agency_id"].isin(all_agencies)]
        route_ids = set(routes["route_id"])

        trips = pd.concat([c[c["route_id"].isin(route_ids)] for c in chunks(z, "trips.txt")])
        trip_ids = set(trips["trip_id"])
        logging.info(f"   {len(routes)} lignes, {len(trips)} trajets des compagnies retenues")
        st = pd.concat([c[c["trip_id"].isin(trip_ids)] for c in chunks(z, "stop_times.txt")])
        logging.info(f"   {len(st)} horaires lus dans stop_times.txt")
        stops = read(z, "stops.txt")
        services = set(trips["service_id"])
        cal = {n: read(z, n) for n in ("calendar.txt", "calendar_dates.txt") if n in z.namelist()}
        cal = {n: df[df["service_id"].isin(services)] for n, df in cal.items()}

    # longue distance : premier et dernier arrêt à plus de LONG_KM
    st["_seq"] = pd.to_numeric(st["stop_sequence"], errors="coerce")
    st = st.sort_values(["trip_id", "_seq"], kind="stable")
    ends = st.groupby("trip_id")["stop_id"].agg(["first", "last"])
    pos = stops.set_index("stop_id")[["stop_lat", "stop_lon"]].apply(pd.to_numeric, errors="coerce")
    a, b = pos.reindex(ends["first"]).to_numpy(), pos.reindex(ends["last"]).to_numpy()
    km = pd.Series(haversine_km(a[:, 0], a[:, 1], b[:, 0], b[:, 1]), index=ends.index)
    long_trips = set(km.index[km >= LONG_KM])
    trips = trips[trips["trip_id"].isin(long_trips)]
    st = st[st["trip_id"].isin(long_trips)].drop(columns="_seq")

    town = localities(naptan)
    stops = stops.copy()
    stops["stop_name"] = [stop_name(n, town.get(s, "")) for s, n in zip(stops["stop_id"], stops["stop_name"])]
    stops["stop_code"] = ""

    for op, (noc, out_name) in COMPAGNIES.items():
        r = routes[routes["agency_id"].isin(agency_of[noc])]
        t = trips[trips["route_id"].isin(set(r["route_id"]))].drop(columns=["shape_id"], errors="ignore")
        r = r[r["route_id"].isin(set(t["route_id"]))]
        s = st[st["trip_id"].isin(set(t["trip_id"]))]
        if not len(t):
            raise RuntimeError(f"aucun trajet {op} (NOC {noc}) dans le GTFS du BODS")
        used = set(s["stop_id"])
        svc = set(t["service_id"])
        tables = {
            "agency.txt": agency[agency["agency_id"].isin(set(r["agency_id"]))].drop(columns=["agency_noc"]),
            "routes.txt": r, "trips.txt": t, "stop_times.txt": s,
            "stops.txt": stops[stops["stop_id"].isin(used)],
            **{n: df[df["service_id"].isin(svc)] for n, df in cal.items()},
        }
        dst = os.path.join(BASE_DIR, out_name)
        tmp = dst + ".part"
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as out:
            for name, df in tables.items():
                buf = io.StringIO()
                df.to_csv(buf, index=False)
                out.writestr(name, buf.getvalue())
        os.replace(tmp, dst)
        missing = sum(1 for x in used if x not in town)
        stats[op] = (f"{len(t)} trajets, {len(r)} lignes, {len(s)} horaires, {len(used)} arrêts"
                     f"{f' ({missing} sans localité NaPTAN)' if missing else ''}, {os.path.getsize(dst) / 1e6:.2f} Mo")
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", help="GTFS national du BODS déjà téléchargé (itm_all_gtfs.zip)")
    ap.add_argument("--naptan", help="NaPTAN déjà téléchargé (CSV)")
    args = ap.parse_args()
    print("=" * 60)
    print("🚌 Ingestion des cars longue distance britanniques (BODS)")
    print("=" * 60)
    raw = args.input or os.path.join(BASE_DIR, "bods_all.zip.raw")
    nap = args.naptan or os.path.join(BASE_DIR, "naptan.csv.raw")
    try:
        if not args.input:
            download(BODS_GTFS_URL, raw)
        if not args.naptan:
            download_csv(NAPTAN_URL, nap)
        stats = build(raw, nap)
    finally:
        for path, given in ((raw, args.input), (nap, args.naptan)):
            if not given and os.path.exists(path):
                os.remove(path)
    for op, v in stats.items():
        logging.info(f"   {op} : {v}")
    print("\n✅ GTFS prêts dans UK_COACH/")
    print("➡️  Puis : python referentiel/build_gares_uk_coach.py et python referentiel/fusion.py")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
