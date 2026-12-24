"""
Télécharge le GTFS officiel de PACO (cars longue distance en France, successeur de BlaBlaCar Bus sur ses
lignes) et le prépare pour TrainNomad.

Source : transport.data.gouv.fr, jeu « Réseau PACO » (Licence Ouverte 2.0), mis à jour automatiquement par
PACO : https://transport.data.gouv.fr/resources/84341/download
Environ 12 lignes, 65 arrêts, une cinquantaine de trajets (Paris - Chamonix, Lyon - Grenoble, Bordeaux - Nice…).

Particularités :
  - arrêts nommés par leur ville (« Montpellier »), l'arrêt lui-même est dans stop_desc (« Gare routière
    Sabine ») : réunis en « Montpellier (Gare routière Sabine) », comme les noms FlixBus. fusion.py range ainsi
    l'arrêt dans la ville qui ouvre son nom (attach_bus_stops)
  - stop_code du flux (copie du stop_id) vidé : build_network.py le lirait sinon comme un id de stations.csv
  - trip_short_name = numéro de course (« 20012 »), gardé
  - transfers.txt retiré (correspondances sur place seulement, le moteur les calcule)
  - L'API mise en vente (api.paco.fr/v1/partners, prix) demande une clé partenaire : non utilisée ici

Usage :
    python PACO/ingest_paco_gtfs.py
    python PACO/ingest_paco_gtfs.py --input paco.zip   (flux déjà téléchargé)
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

OUTPUT_ZIP = os.path.join(BASE_DIR, "paco_gtfs.zip")
PACO_GTFS_URL = "https://transport.data.gouv.fr/resources/84341/download"
FILES_KEPT = ["agency.txt", "feed_info.txt", "routes.txt", "stops.txt", "trips.txt",
              "calendar.txt", "calendar_dates.txt", "stop_times.txt"]


def stop_name(city: str, desc: str) -> str:
    """« Montpellier » + « Gare routière Sabine » -> « Montpellier (Gare routière Sabine) »."""
    city, desc = " ".join(str(city).split()), " ".join(str(desc).split())
    if not desc:
        return city
    if desc.lower().startswith(city.lower()):  # « Grenoble Gare routière » : la ville y est déjà
        return desc
    return f"{city} ({desc})"


def build(src: str, dst: str) -> dict:
    with zipfile.ZipFile(src) as z:
        tables = {n: read(z, n) for n in FILES_KEPT if n in z.namelist()}
    routes, trips, st = tables["routes.txt"], tables["trips.txt"], tables["stop_times.txt"]
    stats = {"trips_total": len(trips)}

    # cars uniquement (route_type 3 ; 200-299 = types étendus des cars)
    rt = pd.to_numeric(routes["route_type"], errors="coerce").fillna(-1).astype(int)
    routes = routes[(rt == 3) | rt.between(200, 299)]
    trips = trips[trips["route_id"].isin(routes["route_id"])]
    st = st[st["trip_id"].isin(set(trips["trip_id"]))]
    services = set(trips["service_id"])

    stops = tables["stops.txt"]
    used = set(st["stop_id"])
    parents = set(stops.loc[stops["stop_id"].isin(used), "parent_station"]) - {""} if "parent_station" in stops else set()
    stops = stops[stops["stop_id"].isin(used | parents)].copy()
    desc = stops["stop_desc"] if "stop_desc" in stops.columns else pd.Series("", index=stops.index)
    stops["stop_name"] = [stop_name(c, d) for c, d in zip(stops["stop_name"], desc)]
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
        raise RuntimeError("aucun trajet en car dans le flux PACO")
    tmp = dst + ".part"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as out:
        for name, df in tables.items():
            buf = io.StringIO()
            df.to_csv(buf, index=False)
            out.writestr(name, buf.getvalue())
    os.replace(tmp, dst)
    stats.update({"trips_kept": len(trips), "stop_times": len(st), "stops": len(used),
                  "lignes": sorted(routes["route_long_name"])})
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", help="GTFS PACO déjà téléchargé")
    args = ap.parse_args()
    print("=" * 60)
    print("🚌 Ingestion GTFS PACO")
    print("=" * 60)
    raw = args.input or OUTPUT_ZIP + ".raw"
    try:
        if not args.input:
            download(PACO_GTFS_URL, raw)
        stats = build(raw, OUTPUT_ZIP)
    finally:
        if not args.input and os.path.exists(raw):
            os.remove(raw)
    for k, v in stats.items():
        logging.info(f"   {k} : {v}")
    print(f"\n✅ GTFS PACO prêt : {OUTPUT_ZIP} ({os.path.getsize(OUTPUT_ZIP) / 1e6:.2f} Mo)")
    print("➡️  Puis : python referentiel/build_gares_paco.py et python referentiel/fusion.py")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
