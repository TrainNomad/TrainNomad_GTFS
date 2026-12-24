"""
Référentiel des gares TrainNomad — arrêts FlixBus (30 pays).

Source : FLIXBUS/flixbus_gtfs.zip, le GTFS Flix réduit aux bus par FLIXBUS/ingest_flixbus_gtfs.py.

Un arrêt = un arrêt du flux, de type « arret_car » : il n'est pas cherché dans OpenRailwayMap (un arrêt de
bus n'est jamais la gare voisine), sa position est celle du flux et sa ville est trouvée par géocodage.
Les noms Flix donnent la ville avant l'arrêt, en anglais : « Paris (Bercy Seine) », « Milan (Lampugnano) »,
« Lyon Saint-Exupéry Airport ». fusion.py range ensuite l'arrêt dans la ville qui ouvre son nom quand une
gare de cette ville est à moins de BUS_CITY_NAMED_KM (Paris (Pont de Levallois) avec Paris, pas Levallois),
et remplace le nom anglais de la ville par son nom français (« Milan » -> « Milan », « Munich » -> « Munich »,
« Cologne (Deutz) » -> « Cologne (Deutz) », « Venice (Tronchetto) » -> « Venise (Tronchetto) »).

Sortie : referentiel/operateurs/FLIXBUS/ (gares, villes, codes, rapport), puis fusion.py.

Usage :
    python referentiel/build_gares_flixbus.py       (python FLIXBUS/ingest_flixbus_gtfs.py d'abord si besoin)
    python referentiel/build_gares_flixbus.py --offline
"""
import logging
import os
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

FLIXBUS_ZIP = os.path.join(GTFS_DIR, "FLIXBUS", "flixbus_gtfs.zip")


def names(st, f, country):
    name = " ".join(st["nom_gtfs"].split())
    return name, name, name


def load_flixbus_stops(path: str = FLIXBUS_ZIP) -> list[dict]:
    if not os.path.exists(path):
        sys.exit(f"❌ {path} absent : lancer d'abord python FLIXBUS/ingest_flixbus_gtfs.py")
    z = zipfile.ZipFile(path)
    stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False)
    used = set(pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["stop_id"])["stop_id"])
    out = []
    for r in stops[stops["stop_id"].isin(used)].itertuples(index=False):
        out.append({"cle": r.stop_id, "uic": "", "nom_gtfs": r.stop_name,
                    "lat": float(r.stop_lat), "lon": float(r.stop_lon), "type": "arret_car", "trains": "",
                    "cars": "FLIXBUS", "codes": [("FLIXBUS", r.stop_id)]})
    logging.info(f"   {len(out)} arrêts FlixBus")
    return out


if __name__ == "__main__":
    run("FLIXBUS", "Arrêts FlixBus", load_flixbus_stops, op_country="", names=names, chercher_uic=False)
