"""
Référentiel des gares TrainNomad — arrêts des cars britanniques (National Express, Scottish Citylink, Ember).

Source : UK_COACH/*_gtfs.zip, préparés par UK_COACH/ingest_uk_coach.py (noms « Localité (arrêt) », NaPTAN).

Comme FlixBus, PACO et ALSA : un arrêt = un arrêt du flux, de type « arret_car », jamais cherché dans
OpenRailwayMap ; position du flux, ville par géocodage, puis fusion.py (attach_bus_stops) le range dans la ville
qui ouvre son nom. Un dossier de sortie par compagnie : referentiel/operateurs/<OP>/.

Usage :
    python referentiel/build_gares_uk_coach.py      (python UK_COACH/ingest_uk_coach.py d'abord)
    python referentiel/build_gares_uk_coach.py --offline
"""
import logging
import os
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

FEEDS = {
    "NATIONAL_EXPRESS": ("national_express_gtfs.zip", "National Express"),
    "SCOTTISH_CITYLINK": ("scottish_citylink_gtfs.zip", "Scottish Citylink"),
    "EMBER": ("ember_gtfs.zip", "Ember"),
}


def names(st, f, country):
    name = " ".join(st["nom_gtfs"].split())
    return name, name, name


def loader(op: str):
    path = os.path.join(GTFS_DIR, "UK_COACH", FEEDS[op][0])

    def load() -> list[dict]:
        if not os.path.exists(path):
            sys.exit(f"❌ {path} absent : lancer d'abord python UK_COACH/ingest_uk_coach.py")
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
        run(op, f"Arrêts {title}", loader(op), op_country="GB", names=names, chercher_uic=False)
