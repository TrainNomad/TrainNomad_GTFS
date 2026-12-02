"""
Référentiel des gares TrainNomad — opérateur MZT : MŽT (Macédoine du Nord).

Source : NORTH_MACEDONIA/mk_gtfs.zip (NORTH_MACEDONIA/ingest_mk_gtfs.py). stop_code = code UIC (65xxxxx) quand il existe ; noms en cyrillique.

Sortie : referentiel/operateurs/MZT/ (gares, villes, codes, rapport), puis fusion.py.

Usage :
    python referentiel/build_gares_mzt.py
    python referentiel/build_gares_mzt.py --offline
"""
import logging
import os
import re
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

ZIP = os.path.join(GTFS_DIR, "NORTH_MACEDONIA", "mk_gtfs.zip")
# préfixe UIC -> pays (codes à 7 chiffres du flux)
UIC_PAYS = {"72": "RS", "62": "ME", "65": "MK", "55": "HU", "50": "BA", "44": "BA", "73": "GR", "52": "BG", "53": "RO"}


def load_stations(path: str = ZIP) -> list[dict]:
    if not os.path.exists(path):
        sys.exit(f"❌ {path} absent : lancer d'abord python NORTH_MACEDONIA/ingest_mk_gtfs.py")
    z = zipfile.ZipFile(path)
    stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False, encoding="utf-8-sig")
    used = set(pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["stop_id"])["stop_id"])
    out = []
    for r in stops[stops["stop_id"].isin(used)].to_dict("records"):
        code = r.get("stop_code", "")
        uic = code if re.fullmatch(r"\d{7}", code or "") else ""
        g = {"cle": r["stop_id"], "uic": uic, "nom_gtfs": " ".join(r["stop_name"].split()),
             "lat": float(r["stop_lat"]), "lon": float(r["stop_lon"]), "type": "gare",
             "trains": "MZT", "cars": "", "codes": [("MZT", r["stop_id"])]}
        if uic:
            g["uic_pays"] = UIC_PAYS.get(uic[:2], "")
            g["code_osm"] = ("uic_ref", uic)
        out.append(g)
    logging.info(f"   {len(out)} gares MŽT (Macédoine du Nord) ({sum(1 for g in out if g['uic'])} avec UIC)")
    return out


if __name__ == "__main__":
    run("MZT", "MŽT (Macédoine du Nord)", load_stations, op_country="MK")
