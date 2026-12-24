"""
Référentiel des gares TrainNomad — arrêts des cars express régionaux (ZOU ! Express, Cars Région Express).

Source : CARS_REGIONAUX/*_gtfs.zip, préparés par CARS_REGIONAUX/ingest_cars_regionaux.py (noms « Ville (arrêt) »).

Comme FlixBus, PACO et ALSA : un arrêt = un arrêt du flux, de type « arret_car », jamais cherché dans
OpenRailwayMap ; position du flux, ville par géocodage, puis fusion.py (attach_bus_stops) le range dans la ville
qui ouvre son nom. Un dossier de sortie par compagnie : referentiel/operateurs/<OP>/.

Usage :
    python referentiel/build_gares_cars_regionaux.py      (python CARS_REGIONAUX/ingest_cars_regionaux.py d'abord)
    python referentiel/build_gares_cars_regionaux.py --offline
"""
import logging
import os
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

FEEDS = {
    "ZOU_EXPRESS": ("zou_express_gtfs.zip", "ZOU ! Express"),
    "CARS_REGION_EXPRESS": ("cars_region_express_gtfs.zip", "Cars Région Express"),
}


def names(st, f, country):
    name = " ".join(st["nom_gtfs"].split())
    return name, name, name


def loader(op: str):
    path = os.path.join(GTFS_DIR, "CARS_REGIONAUX", FEEDS[op][0])

    def load() -> list[dict]:
        if not os.path.exists(path):
            sys.exit(f"❌ {path} absent : lancer d'abord python CARS_REGIONAUX/ingest_cars_regionaux.py")
        z = zipfile.ZipFile(path)
        stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False)
        used = set(pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["stop_id"])["stop_id"])
        out = []
        for r in stops[stops["stop_id"].isin(used)].itertuples(index=False):
            out.append({"cle": r.stop_id, "uic": "", "nom_gtfs": r.stop_name,
                        "lat": float(r.stop_lat), "lon": float(r.stop_lon), "type": "arret_car", "trains": "",
                        "cars": FEEDS[op][1], "codes": [(op, r.stop_id)]})
        logging.info(f"   {len(out)} arrêts {op}")
        return out
    return load


if __name__ == "__main__":
    for op, (_, title) in FEEDS.items():
        run(op, f"Arrêts {title}", loader(op), op_country="FR", names=names, chercher_uic=False)
