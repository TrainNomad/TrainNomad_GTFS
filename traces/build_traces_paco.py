"""
Tracés des cars PACO et ALSA sur les routes.

PACO et ALSA ne publient pas de tracé (pas de shapes.txt dans leur GTFS) : l'itinéraire routier entre deux arrêts
consécutifs est calculé par OSRM (calculateur d'itinéraires libre sur les routes d'OpenStreetMap, serveur public
router.project-osrm.org), puis écrit au même format que les trains et FlixBus : le site les affiche sans changement.
Une soixantaine de tronçons pour PACO, quelques milliers pour ALSA (première fois ~1 h) ; chaque réponse est gardée dans traces/cache/osrm/ (un tronçon déjà calculé
n'est plus redemandé), une requête par seconde au plus (règles d'usage du serveur public).

Entrées :
  PACO/paco_gtfs.zip (PACO/ingest_paco_gtfs.py), ALSA/alsa_gtfs.zip (ALSA/ingest_alsa_gtfs.py)
  referentiel/gares.csv, codes.csv (stop_id -> arrêt du référentiel, build_gares_paco.py / _alsa.py + fusion.py)

Sorties (traces/sortie/PACO/ ou ALSA/, hors de git), comme build_traces_bus.py :
  gares/<id>.json   {"<b>": {"unique": {"km":…, "km_lgv":0, "min":…, "pts":"<polyline encodée>"}}}
  paires.csv, sans_trace.csv
Puis python traces/publier.py, comme pour les trains.

Usage :
    python traces/build_traces_paco.py              (PACO)
    python traces/build_traces_paco.py --op ALSA
    python traces/build_traces_paco.py --offline     (tronçons déjà en cache uniquement)
"""
import argparse
import csv
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from collections import defaultdict

import numpy as np

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, GTFS_DIR)
sys.path.insert(0, BASE_DIR)
from build_network import REFERENTIEL_DIR, Referentiel, read_gtfs  # noqa: E402
from build_traces import CACHE_DIR, OUT_DIR, encode_polyline, seg_km, simplify  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

# compagnie -> (GTFS préparé, script qui le prépare)
FEEDS = {
    "PACO": ("PACO/paco_gtfs.zip", "PACO/ingest_paco_gtfs.py"),
    "ALSA": ("ALSA/alsa_gtfs.zip", "ALSA/ingest_alsa_gtfs.py"),
    "ZOU_EXPRESS": ("CARS_REGIONAUX/zou_express_gtfs.zip", "CARS_REGIONAUX/ingest_cars_regionaux.py"),
    "CARS_REGION_EXPRESS": ("CARS_REGIONAUX/cars_region_express_gtfs.zip", "CARS_REGIONAUX/ingest_cars_regionaux.py"),
    "NATIONAL_EXPRESS": ("UK_COACH/national_express_gtfs.zip", "UK_COACH/ingest_uk_coach.py"),
    "SCOTTISH_CITYLINK": ("UK_COACH/scottish_citylink_gtfs.zip", "UK_COACH/ingest_uk_coach.py"),
    "EMBER": ("UK_COACH/ember_gtfs.zip", "UK_COACH/ingest_uk_coach.py"),
}
OSRM_URL = "https://router.project-osrm.org/route/v1/driving/{lon1},{lat1};{lon2},{lat2}?overview=full&geometries=geojson"
OSRM_CACHE = os.path.join(CACHE_DIR, "osrm")
USER_AGENT = "TrainNomad-traces/1.0"
BUS_KMH = 80.0          # vitesse « théorique » d'un car (temps minimal du tracé, comme FlixBus)
MIN_RATIO = 0.9         # itinéraire plus court que 90 % de la distance à vol d'oiseau : écarté


def fetch(url: str) -> bytes:
    """Réponse d'OSRM ; curl si Python ne peut pas ouvrir la connexion (antivirus qui intercepte le SSL en local)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read()
    except OSError:
        return subprocess.run(["curl", "-sf", "-m", "60", "-A", USER_AGENT, url], capture_output=True,
                              check=True).stdout


def route(a: tuple, b: tuple, key: str, offline: bool, last: list) -> np.ndarray | None:
    """Itinéraire routier de a à b ((lat, lon)), points (lat, lon) ; None si OSRM n'en trouve pas."""
    path = os.path.join(OSRM_CACHE, f"{key}.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    elif offline:
        return None
    else:
        time.sleep(max(0.0, 1.0 - (time.time() - last[0])))  # une requête par seconde au plus
        url = OSRM_URL.format(lat1=a[0], lon1=a[1], lat2=b[0], lon2=b[1])
        try:
            data = json.loads(fetch(url))
        except (OSError, ValueError, subprocess.CalledProcessError) as e:
            logging.warning(f"   OSRM injoignable pour {key} : {e}")
            return None
        finally:
            last[0] = time.time()
        if data.get("code") != "Ok":
            logging.warning(f"   OSRM : pas d'itinéraire pour {key} ({data.get('code')})")
            return None
        os.makedirs(OSRM_CACHE, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
    coords = data["routes"][0]["geometry"]["coordinates"]  # [lon, lat]
    return np.array([(lat, lon) for lon, lat in coords], dtype=float)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offline", action="store_true", help="tronçons déjà en cache uniquement")
    ap.add_argument("--op", default="PACO", type=str.upper, choices=sorted(FEEDS), help="compagnie (PACO par défaut)")
    args = ap.parse_args()
    OP = args.op
    feed = os.path.join(GTFS_DIR, *FEEDS[OP][0].split("/"))
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    t0 = time.time()
    if not os.path.exists(feed):
        sys.exit(f"❌ {feed} absent : lancer d'abord python {FEEDS[OP][1]}")
    ref = Referentiel(REFERENTIEL_DIR)
    logging.info(f"🚌 Tracés {OP} (OSRM)")
    z = zipfile.ZipFile(feed)
    st = read_gtfs(z, "stop_times.txt")[["trip_id", "stop_id", "stop_sequence"]]
    st["seq"] = st["stop_sequence"].astype(int)
    st = st.sort_values(["trip_id", "seq"], kind="stable")
    gare = {s: ref.match(OP, s) for s in st["stop_id"].unique()}
    unknown = sum(1 for g in gare.values() if not g)
    if unknown:
        logging.info(f"   {unknown} arrêts absents de codes.csv (build_gares_*.py + fusion.py) : ignorés")
    gares = {g: v for g, v in ref.gares.items() if v["lat"] is not None}

    pairs = set()   # (a, b) avec a < b, arrêts consécutifs d'un trajet
    for _, group in st.groupby("trip_id", sort=False):
        seq = [gare.get(s) for s in group["stop_id"]]
        for a, b in zip(seq, seq[1:]):
            if a and b and a != b and a in gares and b in gares:
                pairs.add((min(a, b), max(a, b)))

    pos = lambda g: (gares[g]["lat"], gares[g]["lon"])  # noqa: E731
    traces, empty, rows = {}, [], []
    last = [0.0]
    for a, b in sorted(pairs):
        straight = float(seg_km(np.array([pos(a), pos(b)]))[0])
        pts = route(pos(a), pos(b), f"{a}__{b}", args.offline, last)
        if pts is None or len(pts) < 2:
            empty.append([a, b, gares[a]["name"], gares[b]["name"], round(straight, 1)])
            continue
        seg = np.vstack([[pos(a)], pts, [pos(b)]])  # le tracé part de l'arrêt et y arrive
        km = float(seg_km(seg).sum())
        if km < straight * MIN_RATIO:
            empty.append([a, b, gares[a]["name"], gares[b]["name"], round(straight, 1)])
            continue
        v = {"km": round(km, 1), "km_lgv": 0.0, "min": round(km / BUS_KMH * 60, 1),
             "pts": encode_polyline(simplify(seg))}
        traces[(a, b)] = {"unique": v}
        rows.append([a, b, "unique", v["km"], 0.0, v["min"], round(straight, 1)])

    # écriture : comme build_traces_bus.py
    out_dir = os.path.join(OUT_DIR, OP)
    shutil.rmtree(os.path.join(out_dir, "gares"), ignore_errors=True)
    os.makedirs(os.path.join(out_dir, "gares"))
    by_station = defaultdict(dict)
    for (a, b), variantes in traces.items():
        by_station[a][b] = variantes
    size = 0
    for a, content in by_station.items():
        p = os.path.join(out_dir, "gares", f"{a}.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(content, f, separators=(",", ":"))
        size += os.path.getsize(p)
    for name, header, data in (("paires.csv", ["a", "b", "variante", "km", "km_lgv", "min_theorique", "km_droit"], rows),
                               ("sans_trace.csv", ["a", "b", "nom_a", "nom_b", "km_droit"], empty)):
        with open(os.path.join(out_dir, name), "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(header)
            w.writerows(data)
    logging.info(f"   {len(pairs)} paires d'arrêts, {len(rows)} tracées, {len(empty)} sans tracé")
    logging.info(f"✅ {len(by_station)} fichiers, {size / 1e6:.2f} Mo -> {out_dir} ({time.time() - t0:.0f} s)")
    print("➡️  Puis : python traces/publier.py (front local) ou --release")


if __name__ == "__main__":
    main()
