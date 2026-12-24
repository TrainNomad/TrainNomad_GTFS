"""
Référentiel des gares TrainNomad — opérateur ELRON : Elron (Estonie).

Source : BALTICS/ee_gtfs.zip (BALTICS/ingest_baltics_gtfs.py). Le flux n'a pas d'UIC : la gare est cherchée dans
OpenStreetMap par nom et position.

Sortie : referentiel/operateurs/ELRON/ (gares, villes, codes, rapport), puis fusion.py.

Usage :
    python referentiel/build_gares_elron.py
    python referentiel/build_gares_elron.py --offline
"""
import logging
import os
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

ZIP = os.path.join(GTFS_DIR, "BALTICS", "ee_gtfs.zip")
# gares lettones nommées en estonien dans le flux : sous ce nom, OSM ne les trouve pas et Riia raudteejaam restait
# une gare à part, à 170 m de la gare centrale de LTG Link et Vivi. Nom letton et UIC de la gare (celui d'OSM)
NOMS_LOCAUX = {"Riia raudteejaam": ("Rīga", "2509010")}


def load_stations(path: str = ZIP) -> list[dict]:
    if not os.path.exists(path):
        sys.exit(f"❌ {path} absent : lancer d'abord python BALTICS/ingest_baltics_gtfs.py")
    z = zipfile.ZipFile(path)
    stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False, encoding="utf-8-sig")
    used = set(pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["stop_id"])["stop_id"])
    out = []
    for r in stops[stops["stop_id"].isin(used)].itertuples(index=False):
        name = " ".join(r.stop_name.split())
        name, uic = NOMS_LOCAUX.get(name, (name, ""))
        out.append({"cle": r.stop_id, "uic": uic, "nom_gtfs": name,
                    "lat": float(r.stop_lat), "lon": float(r.stop_lon), "type": "gare",
                    "trains": "ELRON", "cars": "", "codes": [("ELRON", r.stop_id)]})
    logging.info(f"   {len(out)} gares Elron (Estonie)")
    return out


if __name__ == "__main__":
    # Vilnius - Riga : LTG Link dessert aussi la Lettonie, pas de pays imposé pour la Lituanie
    run("ELRON", "Elron (Estonie)", load_stations, op_country="EE")
