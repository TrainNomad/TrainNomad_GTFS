"""
Tracés des cars sur les routes, d'après les tracés publiés dans leur GTFS (shapes.txt) : FlixBus, et avec --op les
compagnies de CARS_EUROPE (Bus Éireann, Lux Express…) et de CARS_REGIONS (BreizhGo Car, liO…), dont le GTFS compilé garde shapes.txt.

Contrairement aux trains (build_traces.py, calcul sur les voies d'OpenStreetMap), rien n'est calculé : chaque
trajet FlixBus a son tracé routier dans le flux. Il est découpé entre deux arrêts consécutifs (Paris Bercy ->
Lyon Perrache), simplifié, et écrit au même format que les trains : le site les affiche sans changement.

Entrées :
  GTFS FlixBus brut (avec shapes.txt, retiré du flux compilé FLIXBUS/flixbus_gtfs.zip pour l'alléger) :
    téléchargé, ou --input
  referentiel/gares.csv, codes.csv (stop_id FlixBus -> arrêt du référentiel, build_gares_flixbus.py + fusion.py)

Sorties (traces/sortie/FLIXBUS/, hors de git), comme build_traces.py :
  gares/<id>.json   {"<b>": {"unique": {"km":…, "km_lgv":0, "min":…, "pts":"<polyline encodée>"}}}
  paires.csv        a;b;variante;km;km_lgv;min_theorique;km_droit
  sans_trace.csv    paires sans tracé (ni Flix ni OSRM) : trait droit sur le site
Les tronçons sans tracé Flix utilisable (trajet sans shape, tracé partiel, arrêt loin du tracé) sont calculés par
OSRM comme PACO et ALSA (build_traces_paco.route, cache traces/cache/osrm).
Puis python traces/publier.py, comme pour les trains.

Usage :
    python traces/build_traces_bus.py
    python traces/build_traces_bus.py --input chemin/gtfs_generic_eu.zip
    python traces/build_traces_bus.py --op BUS_EIREANN
    python traces/build_traces_bus.py --offline      (secours OSRM : cache uniquement)
"""
import argparse
import csv
import json
import logging
import math
import os
import shutil
import sys
import tempfile
import time
import zipfile
from collections import defaultdict

import numpy as np
import pandas as pd

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, GTFS_DIR)
sys.path.insert(0, BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "FLIXBUS"))
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from build_network import EUROPE_COACH_TYPES, REFERENTIEL_DIR, REGION_COACH_TYPES, Referentiel, read_gtfs  # noqa: E402
from build_traces import OUT_DIR, encode_polyline, seg_km, simplify  # noqa: E402
from build_traces_paco import route  # noqa: E402
from ingest_de_gtfs import download  # noqa: E402
from ingest_flixbus_gtfs import FLIX_GTFS_URL  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

OP = "FLIXBUS"          # remplacé par --op
SNAP_MAX_KM = 2.0       # arrêt à plus de 2 km de son tracé : tracé faux ou d'un autre trajet, trait droit
BUS_KMH = 80.0          # vitesse « théorique » d'un car (temps minimal du tracé, comme les ferries)
MIN_RATIO = 0.9         # tracé plus court que 90 % de la distance à vol d'oiseau : écarté


def is_bus(route_type: pd.Series) -> pd.Series:
    rt = pd.to_numeric(route_type, errors="coerce")
    return (rt == 3) | rt.between(200, 299)


def load(path: str, ref: Referentiel):
    """Motifs de desserte : {shape_id: [séquences d'arrêts du référentiel]} et points de chaque tracé."""
    z = zipfile.ZipFile(path)
    routes = read_gtfs(z, "routes.txt")
    trips = read_gtfs(z, "trips.txt")
    bus_routes = set(routes.loc[is_bus(routes["route_type"]), "route_id"])
    trips = trips[trips["route_id"].isin(bus_routes)]
    shaped = trips[trips["shape_id"] != ""]
    shape_of = dict(zip(shaped["trip_id"], shaped["shape_id"]))
    logging.info(f"   {len(trips)} trajets en bus, {len(shaped)} avec un tracé, {shaped['shape_id'].nunique()} tracés")

    st = read_gtfs(z, "stop_times.txt")[["trip_id", "stop_id", "stop_sequence"]]
    st = st[st["trip_id"].isin(set(trips["trip_id"]))]
    st["seq"] = st["stop_sequence"].astype(int)
    st = st.sort_values(["trip_id", "seq"], kind="stable")
    gare = {s: ref.match(OP, s) for s in st["stop_id"].unique()}
    unknown = sum(1 for g in gare.values() if not g)
    if unknown:
        logging.info(f"   {unknown} arrêts absents de codes.csv (build_gares_flixbus.py + fusion.py) : ignorés")

    # un motif par (tracé, suite d'arrêts) : les trajets d'une même ligne à d'autres heures sont identiques
    # toutes les suites d'arrêts (avec ou sans tracé) : chaque tronçon desservi doit avoir son tracé
    patterns = defaultdict(set)
    served = set()
    for trip_id, group in st.groupby("trip_id", sort=False):
        seq = tuple(group["stop_id"])
        served.add(seq)
        if trip_id in shape_of:
            patterns[shape_of[trip_id]].add(seq)

    stops = read_gtfs(z, "stops.txt")
    coords = {r.stop_id: (float(r.stop_lat), float(r.stop_lon)) for r in stops.itertuples()}

    shapes = pd.read_csv(z.open("shapes.txt"), dtype={"shape_id": str}, usecols=["shape_id", "shape_pt_lat",
                         "shape_pt_lon", "shape_pt_sequence"])
    shapes = shapes[shapes["shape_id"].isin(patterns)].sort_values(["shape_id", "shape_pt_sequence"], kind="stable")
    points = {sid: g[["shape_pt_lat", "shape_pt_lon"]].to_numpy(float) for sid, g in shapes.groupby("shape_id")}
    return patterns, points, coords, gare, served


def compiled_sequences(ref: Referentiel) -> set:
    """Suites d'arrêts du flux compilé (FLIXBUS/flixbus_gtfs.zip, celui du réseau) : les arrêts techniques y sont
    retirés, donc des tronçons qui n'existent pas tels quels dans le flux brut (Paris -> Londres sans le poste
    frontière). Vide si le flux compilé n'est pas là."""
    path = os.path.join(GTFS_DIR, "FLIXBUS", "flixbus_gtfs.zip")
    if not os.path.exists(path):
        return set()
    st = read_gtfs(zipfile.ZipFile(path), "stop_times.txt")[["trip_id", "stop_id", "stop_sequence"]]
    st["seq"] = st["stop_sequence"].astype(int)
    st = st.sort_values(["trip_id", "seq"], kind="stable")
    return {tuple(g["stop_id"]) for _, g in st.groupby("trip_id", sort=False)}


def snap(pts: np.ndarray, lat: float, lon: float, start: int) -> tuple[int, float]:
    """Point du tracé le plus proche de l'arrêt, à partir de start (les arrêts se suivent le long du tracé) :
    (indice, distance en km)."""
    sub = pts[start:]
    cos = math.cos(math.radians(lat))
    d = np.hypot((sub[:, 0] - lat) * 111.2, (sub[:, 1] - lon) * 111.2 * cos)
    k = int(d.argmin())
    return start + k, float(d[k])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", help="GTFS FlixBus brut déjà téléchargé (gtfs_generic_eu.zip)")
    ap.add_argument("--offline", action="store_true", help="secours OSRM : tronçons déjà en cache uniquement")
    ap.add_argument("--op", default=OP, type=str.upper, choices=["FLIXBUS", *sorted(EUROPE_COACH_TYPES), *sorted(REGION_COACH_TYPES)],
                    help="compagnie (FLIXBUS par défaut)")
    args = ap.parse_args()
    globals()["OP"] = args.op
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    t0 = time.time()

    tmp = None
    path = args.input
    if not path and OP != "FLIXBUS":
        folder = "CARS_REGIONS" if OP in REGION_COACH_TYPES else "CARS_EUROPE"
        path = os.path.join(GTFS_DIR, folder, f"{OP.lower()}_gtfs.zip")
        if not os.path.exists(path):
            sys.exit(f"❌ {path} absent : lancer d'abord python {folder}/ingest_{folder.lower()}.py")
    if not path:
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "flix.zip")
        download(FLIX_GTFS_URL, path)
    try:
        ref = Referentiel(REFERENTIEL_DIR)
        logging.info(f"🚌 Tracés {OP}")
        patterns, points, coords, gare, served = load(path, ref)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)

    gares = {g: v for g, v in ref.gares.items() if v["lat"] is not None}
    traces = {}            # (a, b) avec a < b -> variantes
    seen = set()           # toutes les paires desservies
    off_route = 0
    for shape_id, seqs in patterns.items():
        pts = points.get(shape_id)
        if pts is None or len(pts) < 2:
            continue
        for seq in seqs:
            start = 0
            prev = None    # (gare, indice dans le tracé) de l'arrêt précédent
            for stop_id in seq:
                g = gare.get(stop_id)
                if not g or g not in gares or stop_id not in coords:
                    prev = None
                    continue
                idx, dist = snap(pts, *coords[stop_id], start)
                if dist > SNAP_MAX_KM:
                    off_route += 1
                    prev = None
                    continue
                start = idx
                if prev and prev[0] != g:
                    a, b = prev[0], g
                    key = (min(a, b), max(a, b))
                    seen.add(key)
                    if key not in traces and idx > prev[1]:
                        seg = pts[prev[1]:idx + 1]
                        # le tracé part de l'arrêt et y arrive (le point le plus proche peut être à 100 m)
                        seg = np.vstack([[coords_of(gares, a)], seg, [coords_of(gares, b)]])
                        km = float(seg_km(seg).sum())
                        straight = float(seg_km(np.array([coords_of(gares, a), coords_of(gares, b)]))[0])
                        if km >= straight * MIN_RATIO:
                            if a > b:
                                seg = seg[::-1]
                            traces[key] = {"unique": {"km": round(km, 1), "km_lgv": 0.0,
                                                      "min": round(km / BUS_KMH * 60, 1),
                                                      "pts": encode_polyline(simplify(seg))}}
                prev = (g, idx)

    # tronçons desservis sans tracé Flix utilisable (trajet sans shape, tracé partiel qui ne couvre qu'une partie
    # de la ligne, arrêt loin du tracé, flux compilé sans les arrêts techniques) : itinéraire routier OSRM, comme
    # PACO et ALSA (cache traces/cache/osrm, une requête par seconde)
    compiled = compiled_sequences(ref) if OP == "FLIXBUS" else set()
    for seq in served | compiled:
        gs = [gare[s] if s in gare else gare.setdefault(s, ref.match(OP, s)) for s in seq]
        for a, b in zip(gs, gs[1:]):
            if a and b and a != b and a in gares and b in gares:
                seen.add((min(a, b), max(a, b)))
    missing = sorted(k for k in seen if k not in traces)
    logging.info(f"   {len(missing)} tronçons sans tracé publié : secours OSRM"
                 f"{' (cache uniquement)' if args.offline else ''}")
    last, osrm = [0.0], 0
    for n, (a, b) in enumerate(missing, 1):
        pa, pb = coords_of(gares, a), coords_of(gares, b)
        pts = route(pa, pb, f"{a}__{b}", args.offline, last)
        if n % 200 == 0:
            logging.info(f"   OSRM {n}/{len(missing)}")
        if pts is None or len(pts) < 2:
            continue
        seg = np.vstack([[pa], pts, [pb]])
        km = float(seg_km(seg).sum())
        straight = float(seg_km(np.array([pa, pb]))[0])
        if km < straight * MIN_RATIO:
            continue
        traces[(a, b)] = {"unique": {"km": round(km, 1), "km_lgv": 0.0, "min": round(km / BUS_KMH * 60, 1),
                                     "pts": encode_polyline(simplify(seg))}}
        osrm += 1
    logging.info(f"   {osrm} tronçons tracés par OSRM")

    # écriture : comme build_traces.py
    out_dir = os.path.join(OUT_DIR, OP)
    shutil.rmtree(os.path.join(out_dir, "gares"), ignore_errors=True)
    os.makedirs(os.path.join(out_dir, "gares"))
    by_station = defaultdict(dict)
    rows, empty = [], []
    for (a, b) in sorted(seen):
        straight = round(float(seg_km(np.array([coords_of(gares, a), coords_of(gares, b)]))[0]), 1)
        variantes = traces.get((a, b))
        if not variantes:
            empty.append([a, b, gares[a]["name"], gares[b]["name"], straight])
            continue
        by_station[a][b] = variantes
        v = variantes["unique"]
        rows.append([a, b, "unique", v["km"], 0.0, v["min"], straight])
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

    logging.info(f"   {len(seen)} paires d'arrêts, {len(rows)} tracées, {len(empty)} sans tracé "
                 f"({off_route} arrêts loin de leur tracé)")
    logging.info(f"✅ {len(by_station)} fichiers, {size / 1e6:.1f} Mo -> {out_dir} ({time.time() - t0:.0f} s)")
    print("➡️  Puis : python traces/publier.py (front local) ou --release")


def coords_of(gares: dict, g: str) -> tuple:
    return gares[g]["lat"], gares[g]["lon"]


if __name__ == "__main__":
    main()
