"""
Référentiel des gares TrainNomad — arrêts ALSA (cars longue distance, Espagne).

Source : ALSA/alsa_gtfs.zip, préparé par ALSA/ingest_alsa_gtfs.py (lignes longue distance seulement).

Comme FlixBus et PACO (build_gares_flixbus.py, _paco.py) : un arrêt = un arrêt du flux, de type « arret_car »,
jamais cherché dans OpenRailwayMap (un arrêt de car n'est pas la gare voisine) ; position du flux, ville par
géocodage, puis fusion.py (attach_bus_stops) le range dans la ville qui ouvre son nom (« Granada Estación de
Autobuses »).

Sortie : referentiel/operateurs/ALSA/ (gares, villes, codes, rapport), puis fusion.py.

Usage :
    python referentiel/build_gares_alsa.py       (python ALSA/ingest_alsa_gtfs.py d'abord si besoin)
    python referentiel/build_gares_alsa.py --offline
"""
import logging
import os
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

ALSA_ZIP = os.path.join(GTFS_DIR, "ALSA", "alsa_gtfs.zip")


def names(st, f, country):
    name = " ".join(st["nom_gtfs"].split())
    return name, name, name


def load_alsa_stops(path: str = ALSA_ZIP) -> list[dict]:
    if not os.path.exists(path):
        sys.exit(f"❌ {path} absent : lancer d'abord python ALSA/ingest_alsa_gtfs.py")
    z = zipfile.ZipFile(path)
    stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False)
    used = set(pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["stop_id"])["stop_id"])
    out = []
    for r in stops[stops["stop_id"].isin(used)].itertuples(index=False):
        out.append({"cle": r.stop_id, "uic": "", "nom_gtfs": r.stop_name,
                    "lat": float(r.stop_lat), "lon": float(r.stop_lon), "type": "arret_car", "trains": "",
                    "cars": "ALSA", "codes": [("ALSA", r.stop_id)]})
    logging.info(f"   {len(out)} arrêts ALSA")
    return out


if __name__ == "__main__":
    run("ALSA", "Arrêts ALSA", load_alsa_stops, op_country="ES", names=names, chercher_uic=False)
