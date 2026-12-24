"""
Référentiel des gares TrainNomad — opérateur VR : VR (Finlande).

Source : FINLAND/fi_gtfs.zip (FINLAND/ingest_fi_gtfs.py). Le flux n'a pas d'UIC (stop_id = code court de la gare,
"HKI" = Helsinki) : la gare est cherchée dans OpenStreetMap par nom et position. Haparanda (Suède) est rattachée à
la gare du flux suédois par sa position.

Sortie : referentiel/operateurs/VR/ (gares, villes, codes, rapport), puis fusion.py.

Usage :
    python referentiel/build_gares_vr.py
    python referentiel/build_gares_vr.py --offline
"""
import logging
import os
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

ZIP = os.path.join(GTFS_DIR, "FINLAND", "fi_gtfs.zip")


def load_stations(path: str = ZIP) -> list[dict]:
    if not os.path.exists(path):
        sys.exit(f"❌ {path} absent : lancer d'abord python FINLAND/ingest_fi_gtfs.py")
    z = zipfile.ZipFile(path)
    stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False, encoding="utf-8-sig")
    used = set(pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["stop_id"])["stop_id"])
    out = []
    for r in stops[stops["stop_id"].isin(used)].itertuples(index=False):
        out.append({"cle": r.stop_id, "uic": "", "nom_gtfs": " ".join(r.stop_name.split()),
                    "lat": float(r.stop_lat), "lon": float(r.stop_lon), "type": "gare",
                    "trains": "VR", "cars": "", "codes": [("VR", r.stop_id)]})
    logging.info(f"   {len(out)} gares VR (Finlande)")
    return out


if __name__ == "__main__":
    run("VR", "VR (Finlande)", load_stations, op_country="FI")
