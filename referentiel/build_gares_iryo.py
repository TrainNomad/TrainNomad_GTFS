"""
Référentiel des gares TrainNomad — opérateur IRYO (Madrid, Barcelone, Valence, Alicante, Séville, Malaga...).

Source : feeds/IRYO.zip (GTFS non officiel, voir operators.json). stop_id = code Renfe à 5 chiffres ; UIC = "71" + code.
Mêmes gares que Renfe et Ouigo España : fusion.py les réunit.

Sortie : referentiel/operateurs/IRYO/ (gares, villes, codes, rapport), puis fusion.py.

Usage :
    python referentiel/build_gares_iryo.py
    python referentiel/build_gares_iryo.py --offline
"""
import logging
import os
import re
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

ZIP = os.path.join(GTFS_DIR, "feeds", "IRYO.zip")


def load_stations(path: str = ZIP) -> list[dict]:
    if not os.path.exists(path):
        sys.exit(f"❌ {path} absent : le télécharger depuis le gtfs_url d'IRYO (operators.json)")
    z = zipfile.ZipFile(path)
    stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False, encoding="utf-8-sig")
    used = set(pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["stop_id"])["stop_id"])
    out = []
    for r in stops[stops["stop_id"].isin(used)].itertuples(index=False):
        uic = "71" + r.stop_id if re.fullmatch(r"\d{5}", r.stop_id) else ""
        out.append({"cle": r.stop_id, "uic": uic, "nom_gtfs": " ".join(r.stop_name.split()),
                    "lat": float(r.stop_lat), "lon": float(r.stop_lon), "type": "gare",
                    "trains": "IRYO", "cars": "", "codes": [("IRYO", r.stop_id)]})
    logging.info(f"   {len(out)} gares Iryo")
    return out


if __name__ == "__main__":
    run("IRYO", "Iryo", load_stations, op_country="ES")
