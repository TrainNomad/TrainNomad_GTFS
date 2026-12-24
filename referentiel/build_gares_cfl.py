"""
Référentiel des gares TrainNomad — opérateur CFL : Chemins de Fer Luxembourgeois.

Source : LUXEMBOURG/lu_gtfs.zip (LUXEMBOURG/ingest_lu_gtfs.py). Le flux n'a pas d'UIC (stop_id national à 12
chiffres, "000200405060" = Luxembourg) : la gare est cherchée dans OpenStreetMap par nom et position. Les gares
étrangères du flux (Trèves, Arlon, Gouvy, Thionville, Longwy...) sont rattachées à celles des flux DB, SNCB et SNCF
par leur position.

Sortie : referentiel/operateurs/CFL/ (gares, villes, codes, rapport), puis fusion.py.

Usage :
    python referentiel/build_gares_cfl.py
    python referentiel/build_gares_cfl.py --offline
"""
import logging
import os
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

ZIP = os.path.join(GTFS_DIR, "LUXEMBOURG", "lu_gtfs.zip")


def load_stations(path: str = ZIP) -> list[dict]:
    if not os.path.exists(path):
        sys.exit(f"❌ {path} absent : lancer d'abord python LUXEMBOURG/ingest_lu_gtfs.py")
    z = zipfile.ZipFile(path)
    stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False, encoding="utf-8-sig")
    used = set(pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["stop_id"])["stop_id"])
    out = []
    for r in stops[stops["stop_id"].isin(used)].itertuples(index=False):
        out.append({"cle": r.stop_id, "uic": "", "nom_gtfs": " ".join(r.stop_name.split()),
                    "lat": float(r.stop_lat), "lon": float(r.stop_lon), "type": "gare",
                    "trains": "CFL", "cars": "", "codes": [("CFL", r.stop_id)]})
    logging.info(f"   {len(out)} gares CFL (Luxembourg et gares frontalières)")
    return out


if __name__ == "__main__":
    run("CFL", "CFL (Luxembourg)", load_stations, op_country="LU")
