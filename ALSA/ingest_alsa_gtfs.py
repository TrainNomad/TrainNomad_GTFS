"""
Télécharge le GTFS officiel d'ALSA (autocars en Espagne) et n'en garde que les cars longue distance.

Source : NAP espagnol (Punto de Acceso Nacional, ministère des Transports), fichier 1133 « ALSA » :
https://nap.transportes.gob.es/api/Fichero/download/1133
Même compte et même clé que Ouigo España (en-tête « ApiKey ») : variable NAP_API_KEY, ou OUIGO_ES_API_KEY
(secret GitHub déjà en place).

Le flux couvre tout ALSA : ~1 800 lignes, ~12 000 arrêts, ~35 000 trajets, dont les bus urbains (Santander,
Oviedo…) et les lignes régionales de quelques dizaines de km. On ne garde que les trajets dont le premier et le
dernier arrêt sont à plus de LONG_KM à vol d'oiseau (Madrid - Bilbao, Barcelone - Grenade, Irun - Tui…) :
~1 000 trajets, ~350 lignes, quelques milliers d'horaires. Les arrêts intermédiaires de ces cars restent desservis.

Particularités :
  - arrêts nommés par leur ville (« Valencia », « Ciudad Real »), parfois avec l'arrêt (« Granada Estación de
    Autobuses ») : fusion.py les range dans la ville qui ouvre leur nom (attach_bus_stops)
  - stop_id numériques de 16 chiffres : jamais lus comme un UIC (build_network.py, StationRef)
  - pas de numéro de course : la ligne (« ALSA - S Mad-Bil ») en tient lieu, sans le préfixe « ALSA - »
  - pas de tracés (shapes.txt) : itinéraire routier calculé par traces/build_traces_paco.py --op ALSA (OSRM)

Usage :
    python ALSA/ingest_alsa_gtfs.py                   (clé NAP dans NAP_API_KEY ou OUIGO_ES_API_KEY)
    python ALSA/ingest_alsa_gtfs.py --input alsa.zip  (flux déjà téléchargé)
"""
import argparse
import io
import logging
import os
import sys
import zipfile

import numpy as np
import pandas as pd

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from ingest_de_gtfs import download, read  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

OUTPUT_ZIP = os.path.join(BASE_DIR, "alsa_gtfs.zip")
ALSA_GTFS_URL = "https://nap.transportes.gob.es/api/Fichero/download/1133"
FILES_KEPT = ["agency.txt", "feed_info.txt", "routes.txt", "stops.txt", "trips.txt",
              "calendar.txt", "calendar_dates.txt", "stop_times.txt"]
# premier -> dernier arrêt à vol d'oiseau : en dessous, bus urbain ou ligne régionale
LONG_KM = 100


def haversine_km(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
    a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * np.arcsin(np.sqrt(a))


def build(src: str, dst: str) -> dict:
    with zipfile.ZipFile(src) as z:
        tables = {n: read(z, n) for n in FILES_KEPT if n in z.namelist()}
    routes, trips, st, stops = tables["routes.txt"], tables["trips.txt"], tables["stop_times.txt"], tables["stops.txt"]
    stats = {"trips_total": len(trips)}

    # cars uniquement (route_type 3 ; 200-299 = types étendus des cars)
    rt = pd.to_numeric(routes["route_type"], errors="coerce").fillna(-1).astype(int)
    routes = routes[(rt == 3) | rt.between(200, 299)]
    trips = trips[trips["route_id"].isin(routes["route_id"])]

    # longue distance : premier et dernier arrêt à plus de LONG_KM
    st = st[st["trip_id"].isin(set(trips["trip_id"]))].copy()
    st["_seq"] = pd.to_numeric(st["stop_sequence"], errors="coerce")
    ends = st.sort_values(["trip_id", "_seq"]).groupby("trip_id")["stop_id"].agg(["first", "last"])
    pos = stops.set_index("stop_id")[["stop_lat", "stop_lon"]].apply(pd.to_numeric, errors="coerce")
    a, b = pos.reindex(ends["first"]).to_numpy(), pos.reindex(ends["last"]).to_numpy()
    km = pd.Series(haversine_km(a[:, 0], a[:, 1], b[:, 0], b[:, 1]), index=ends.index)
    long_trips = set(km.index[km >= LONG_KM])
    trips = trips[trips["trip_id"].isin(long_trips)]
    routes = routes[routes["route_id"].isin(set(trips["route_id"]))]
    st = st[st["trip_id"].isin(long_trips)].drop(columns="_seq")
    services = set(trips["service_id"])

    used = set(st["stop_id"])
    parents = set(stops.loc[stops["stop_id"].isin(used), "parent_station"]) - {""} if "parent_station" in stops else set()
    stops = stops[stops["stop_id"].isin(used | parents)].copy()
    stops["stop_name"] = [" ".join(n.split()) for n in stops["stop_name"]]
    for col in ("stop_code", "stop_desc"):
        if col in stops.columns:
            stops[col] = ""

    tables.update({
        "routes.txt": routes, "trips.txt": trips, "stop_times.txt": st, "stops.txt": stops,
        "agency.txt": tables["agency.txt"][tables["agency.txt"]["agency_id"].isin(routes["agency_id"])],
    })
    for n in ("calendar.txt", "calendar_dates.txt"):
        if n in tables:
            tables[n] = tables[n][tables[n]["service_id"].isin(services)]
    if not len(trips):
        raise RuntimeError("aucun trajet longue distance dans le flux ALSA")
    tmp = dst + ".part"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as out:
        for name, df in tables.items():
            buf = io.StringIO()
            df.to_csv(buf, index=False)
            out.writestr(name, buf.getvalue())
    os.replace(tmp, dst)
    stats.update({"trips_kept": len(trips), "lignes": len(routes), "stop_times": len(st), "stops": len(used)})
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", help="GTFS ALSA déjà téléchargé")
    args = ap.parse_args()
    print("=" * 60)
    print("🚌 Ingestion GTFS ALSA (cars longue distance)")
    print("=" * 60)
    raw = args.input or OUTPUT_ZIP + ".raw"
    try:
        if not args.input:
            key = os.environ.get("NAP_API_KEY") or os.environ.get("OUIGO_ES_API_KEY")
            if not key:
                sys.exit("❌ clé NAP absente (NAP_API_KEY ou OUIGO_ES_API_KEY, la même que Ouigo España)")
            download(ALSA_GTFS_URL, raw, {"ApiKey": key, "accept": "application/octet-stream"})
        stats = build(raw, OUTPUT_ZIP)
    finally:
        if not args.input and os.path.exists(raw):
            os.remove(raw)
    for k, v in stats.items():
        logging.info(f"   {k} : {v}")
    print(f"\n✅ GTFS ALSA prêt : {OUTPUT_ZIP} ({os.path.getsize(OUTPUT_ZIP) / 1e6:.2f} Mo)")
    print("➡️  Puis : python referentiel/build_gares_alsa.py et python referentiel/fusion.py")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
