"""
Télécharge les GTFS officiels des cars express régionaux français et les prépare pour TrainNomad.

Sources (transport.data.gouv.fr) :
  ZOU_EXPRESS          Réseau interurbain Express ZOU ! (Région Sud), Licence Ouverte 2.0
                       ~30 lignes : Nice - Digne, Marseille - Gap, Briançon - Grenoble, navettes des stations…
                       Le flux contient aussi les trains ZOU ! et TER, déjà publiés par ZOU et SNCF : seuls les
                       cars de l'agence « ZOU ! Express Bus » sont gardés.
  CARS_REGION_EXPRESS  Réseau interurbain Cars Région Express (Auvergne-Rhône-Alpes), ODbL
                       12 lignes : Saint-Étienne - Clermont-Ferrand, Valence TGV - Aubenas, Bourg - Oyonnax…

Particularités :
  - arrêts nommés sans leur ville (« Gare Routière », « Centre ») : la commune de l'arrêt (API officielle
    geo.api.gouv.fr, gardée dans communes.csv) est ajoutée en tête, « Gap (Gare Routière) », comme FlixBus et
    PACO ; fusion.py range ainsi l'arrêt dans sa ville (attach_bus_stops)
  - stop_code vidé (build_network.py le lirait comme un id de stations.csv), transfers.txt et shapes.txt retirés
    (tracés routiers recalculés par traces/build_traces_paco.py --op <OP>)

Usage :
    python CARS_REGIONAUX/ingest_cars_regionaux.py
    python CARS_REGIONAUX/ingest_cars_regionaux.py --input ZOU_EXPRESS=zou.zip --input CARS_REGION_EXPRESS=cre.zip
"""
import argparse
import csv
import io
import json
import logging
import os
import re
import subprocess
import sys
import time
import unicodedata
import zipfile

import pandas as pd
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from ingest_de_gtfs import download, read  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

FEEDS = {
    "ZOU_EXPRESS": {
        "url": "https://www.data.gouv.fr/api/1/datasets/r/1164d75b-4a9f-4c5a-b765-31d861b34fda",
        "out": os.path.join(BASE_DIR, "zou_express_gtfs.zip"),
        "agency": r"(?i)express",   # « ZOU ! Express Bus » (pas « ZOU ! Intermétropole » ni « ZOU ! TER »)
    },
    "CARS_REGION_EXPRESS": {
        "url": "https://www.data.gouv.fr/api/1/datasets/r/c379471b-c554-4838-9c00-39d7ced7b53a",
        "out": os.path.join(BASE_DIR, "cars_region_express_gtfs.zip"),
        "agency": None,
    },
}
FILES_KEPT = ["agency.txt", "feed_info.txt", "routes.txt", "stops.txt", "trips.txt",
              "calendar.txt", "calendar_dates.txt", "stop_times.txt"]
COMMUNES_CSV = os.path.join(BASE_DIR, "communes.csv")
GEO_API = "https://geo.api.gouv.fr/communes?lat={lat}&lon={lon}&fields=nom&format=json"


def fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s.replace("saint", "st")).strip()


class Communes:
    """Commune d'un point (geo.api.gouv.fr), gardée dans communes.csv d'une fois sur l'autre."""

    def __init__(self):
        self.cache = {}
        if os.path.exists(COMMUNES_CSV):
            with open(COMMUNES_CSV, encoding="utf-8", newline="") as f:
                self.cache = {(r["lat"], r["lon"]): r["commune"] for r in csv.DictReader(f, delimiter=";")}
        self.new = 0

    def get(self, lat: float, lon: float) -> str:
        key = (f"{lat:.4f}", f"{lon:.4f}")
        if key not in self.cache:
            url = GEO_API.format(lat=key[0], lon=key[1])
            data = None
            for attempt in range(4):  # coupures passagères (DNS, délai dépassé) : nouvel essai
                try:
                    try:
                        r = requests.get(url, timeout=30, headers={"User-Agent": "TrainNomad-pipeline"})
                        r.raise_for_status()
                        data = r.json()
                    except requests.exceptions.SSLError:
                        # antivirus qui intercepte le SSL en local : curl passe
                        data = json.loads(subprocess.run(["curl", "-sSf", "-m", "30", url], capture_output=True,
                                                         check=True).stdout)
                    break
                except (requests.RequestException, subprocess.CalledProcessError, ValueError):
                    time.sleep(5 * (attempt + 1))
            if data is None:
                # commune introuvable pour l'instant : nom d'origine, redemandée au prochain passage
                logging.warning(f"   commune introuvable ({key[0]}, {key[1]}), nom d'arrêt laissé tel quel")
                return ""
            self.cache[key] = data[0]["nom"] if data else ""
            self.new += 1
            time.sleep(0.05)
        return self.cache[key]

    def save(self):
        if not self.new:
            return
        with open(COMMUNES_CSV, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(["lat", "lon", "commune"])
            for (lat, lon), c in sorted(self.cache.items()):
                w.writerow([lat, lon, c])


def stop_name(name: str, commune: str) -> str:
    """« Gare Routière » à Gap -> « Gap (Gare Routière) » ; « Gap - Gare Routière » reste tel quel."""
    name = " ".join(str(name).split())
    if not commune or fold(name).startswith(fold(commune)):
        return name
    return f"{commune} ({name})" if name else commune


def build(op: str, src: str, dst: str, communes: Communes) -> dict:
    with zipfile.ZipFile(src) as z:
        tables = {n: read(z, n) for n in FILES_KEPT if n in z.namelist()}
    routes, trips, st, stops = tables["routes.txt"], tables["trips.txt"], tables["stop_times.txt"], tables["stops.txt"]
    agency = tables["agency.txt"]
    stats = {"trips_total": len(trips)}

    # cars uniquement (route_type 3 ; 200-299 = types étendus des cars), de l'agence voulue
    rt = pd.to_numeric(routes["route_type"], errors="coerce").fillna(-1).astype(int)
    routes = routes[(rt == 3) | rt.between(200, 299)]
    if FEEDS[op]["agency"]:
        keep = agency.loc[agency["agency_name"].str.contains(FEEDS[op]["agency"]), "agency_id"]
        routes = routes[routes["agency_id"].isin(set(keep))] if "agency_id" in routes else routes
    trips = trips[trips["route_id"].isin(set(routes["route_id"]))]
    st = st[st["trip_id"].isin(set(trips["trip_id"]))]
    services = set(trips["service_id"])

    used = set(st["stop_id"])
    parents = set(stops.loc[stops["stop_id"].isin(used), "parent_station"]) - {""} if "parent_station" in stops else set()
    stops = stops[stops["stop_id"].isin(used | parents)].copy()
    stops["stop_name"] = [stop_name(n, communes.get(float(la), float(lo)))
                          for n, la, lo in zip(stops["stop_name"], stops["stop_lat"], stops["stop_lon"])]
    for col in ("stop_code", "stop_desc"):
        if col in stops.columns:
            stops[col] = ""

    tables.update({
        "routes.txt": routes, "trips.txt": trips, "stop_times.txt": st, "stops.txt": stops,
        "agency.txt": agency[agency["agency_id"].isin(routes["agency_id"])] if "agency_id" in routes else agency,
    })
    for n in ("calendar.txt", "calendar_dates.txt"):
        if n in tables:
            tables[n] = tables[n][tables[n]["service_id"].isin(services)]
    if not len(trips):
        raise RuntimeError(f"aucun trajet en car dans le flux {op}")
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
    ap.add_argument("--input", action="append", default=[], help="OP=chemin d'un GTFS déjà téléchargé")
    args = ap.parse_args()
    inputs = dict(a.split("=", 1) for a in args.input)
    print("=" * 60)
    print("🚌 Ingestion GTFS des cars express régionaux")
    print("=" * 60)
    communes = Communes()
    try:
        for op, feed in FEEDS.items():
            raw = inputs.get(op) or feed["out"] + ".raw"
            try:
                if op not in inputs:
                    download(feed["url"], raw)
                stats = build(op, raw, feed["out"], communes)
            finally:
                if op not in inputs and os.path.exists(raw):
                    os.remove(raw)
            logging.info(f"{op}")
            for k, v in stats.items():
                logging.info(f"   {k} : {v}")
            print(f"✅ {op} : {feed['out']} ({os.path.getsize(feed['out']) / 1e6:.2f} Mo)")
    finally:
        communes.save()
    print("➡️  Puis : python referentiel/build_gares_cars_regionaux.py et python referentiel/fusion.py")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
