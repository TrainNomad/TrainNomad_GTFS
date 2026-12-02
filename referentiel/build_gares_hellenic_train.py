"""
Référentiel des gares TrainNomad — opérateur HELLENIC_TRAIN : Hellenic Train (Grèce).

Source : GREECE/gr_gtfs.zip (GREECE/ingest_gr_pdf.py). Gares de GREECE/gares.csv (positions OpenStreetMap), sans UIC.

Sortie : referentiel/operateurs/HELLENIC_TRAIN/ (gares, villes, codes, rapport), puis fusion.py.

Usage :
    python referentiel/build_gares_hellenic_train.py
    python referentiel/build_gares_hellenic_train.py --offline
"""
import logging
import os
import re
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

ZIP = os.path.join(GTFS_DIR, "GREECE", "gr_gtfs.zip")
# préfixe UIC -> pays (codes à 7 chiffres du flux)
UIC_PAYS = {"72": "RS", "62": "ME", "65": "MK", "55": "HU", "50": "BA", "44": "BA", "73": "GR", "52": "BG", "53": "RO"}


def load_stations(path: str = ZIP) -> list[dict]:
    if not os.path.exists(path):
        sys.exit(f"❌ {path} absent : lancer d'abord python GREECE/ingest_gr_pdf.py")
    z = zipfile.ZipFile(path)
    stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False, encoding="utf-8-sig")
    used = set(pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["stop_id"])["stop_id"])
    out = []
    for r in stops[stops["stop_id"].isin(used)].to_dict("records"):
        code = ""
        uic = code if re.fullmatch(r"\d{7}", code or "") else ""
        g = {"cle": r["stop_id"], "uic": uic, "nom_gtfs": " ".join(r["stop_name"].split()),
             "lat": float(r["stop_lat"]), "lon": float(r["stop_lon"]), "type": "gare",
             "trains": "HELLENIC_TRAIN", "cars": "", "codes": [("HELLENIC_TRAIN", r["stop_id"])]}
        if uic:
            g["uic_pays"] = UIC_PAYS.get(uic[:2], "")
            g["code_osm"] = ("uic_ref", uic)
        out.append(g)
    logging.info(f"   {len(out)} gares Hellenic Train (Grèce) ({sum(1 for g in out if g['uic'])} avec UIC)")
    return out


if __name__ == "__main__":
    run("HELLENIC_TRAIN", "Hellenic Train (Grèce)", load_stations, op_country="GR", chercher_uic=False)
