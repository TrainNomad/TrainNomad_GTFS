"""
Référentiel des gares TrainNomad — opérateur CFR : CFR Călători et compagnies privées (Roumanie).

Source : ROMANIA/ro_gtfs.zip (ROMANIA/ingest_ro_xml.py). stop_id = code UIC à 7 chiffres (53 + code CFR), « RO-936 » pour
les quelques gares étrangères.

Sortie : referentiel/operateurs/CFR/ (gares, villes, codes, rapport), puis fusion.py.

Usage :
    python referentiel/build_gares_cfr.py
    python referentiel/build_gares_cfr.py --offline
"""
import logging
import os
import re
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

ZIP = os.path.join(GTFS_DIR, "ROMANIA", "ro_gtfs.zip")
UIC_PAYS = {"53": "RO"}


def load_stations(path: str = ZIP) -> list[dict]:
    if not os.path.exists(path):
        sys.exit(f"❌ {path} absent : lancer d'abord python ROMANIA/ingest_ro_xml.py")
    z = zipfile.ZipFile(path)
    stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False, encoding="utf-8-sig")
    used = set(pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["stop_id"])["stop_id"])
    out = []
    for r in stops[stops["stop_id"].isin(used)].to_dict("records"):
        code = r["stop_id"]
        uic = code if re.fullmatch(r"\d{7}", code or "") else ""
        g = {"cle": r["stop_id"], "uic": uic, "nom_gtfs": " ".join(r["stop_name"].split()),
             "lat": float(r["stop_lat"]), "lon": float(r["stop_lon"]), "type": "gare",
             "trains": "CFR", "cars": "", "codes": [("CFR", r["stop_id"])]}
        if uic:
            g["uic_pays"] = UIC_PAYS.get(uic[:2], "")
            g["code_osm"] = ("uic_ref", uic)
        out.append(g)
    logging.info(f"   {len(out)} gares CFR Călători (Roumanie) ({sum(1 for g in out if g['uic'])} avec UIC)")
    return out


if __name__ == "__main__":
    run("CFR", "CFR Călători (Roumanie)", load_stations, op_country="RO")
