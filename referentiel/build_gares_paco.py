"""
Référentiel des gares TrainNomad — arrêts PACO (cars longue distance, France).

Source : PACO/paco_gtfs.zip, préparé par PACO/ingest_paco_gtfs.py (noms « Ville (arrêt) »).

Comme FlixBus (build_gares_flixbus.py) : un arrêt = un arrêt du flux, de type « arret_car », jamais cherché
dans OpenRailwayMap (un arrêt de car n'est pas la gare voisine) ; position du flux, ville par géocodage, puis
fusion.py (attach_bus_stops) le range dans la ville qui ouvre son nom (« Lyon (Gare Routière Gerland) »).

Sortie : referentiel/operateurs/PACO/ (gares, villes, codes, rapport), puis fusion.py.

Usage :
    python referentiel/build_gares_paco.py       (python PACO/ingest_paco_gtfs.py d'abord si besoin)
    python referentiel/build_gares_paco.py --offline
"""
import logging
import os
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

PACO_ZIP = os.path.join(GTFS_DIR, "PACO", "paco_gtfs.zip")


def names(st, f, country):
    name = " ".join(st["nom_gtfs"].split())
    return name, name, name


def load_paco_stops(path: str = PACO_ZIP) -> list[dict]:
    if not os.path.exists(path):
        sys.exit(f"❌ {path} absent : lancer d'abord python PACO/ingest_paco_gtfs.py")
    z = zipfile.ZipFile(path)
    stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False)
    used = set(pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["stop_id"])["stop_id"])
    out = []
    for r in stops[stops["stop_id"].isin(used)].itertuples(index=False):
        out.append({"cle": r.stop_id, "uic": "", "nom_gtfs": r.stop_name,
                    "lat": float(r.stop_lat), "lon": float(r.stop_lon), "type": "arret_car", "trains": "",
                    "cars": "PACO", "codes": [("PACO", r.stop_id)]})
    logging.info(f"   {len(out)} arrêts PACO")
    return out


if __name__ == "__main__":
    run("PACO", "Arrêts PACO", load_paco_stops, op_country="FR", names=names, chercher_uic=False)
