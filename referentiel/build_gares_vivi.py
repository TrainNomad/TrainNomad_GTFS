"""
Référentiel des gares TrainNomad — opérateur VIVI : Vivi (Lettonie).

Source : BALTICS/lv_gtfs.zip (BALTICS/ingest_baltics_gtfs.py). Le flux n'a pas d'UIC : la gare est cherchée dans
OpenStreetMap par nom et position.

Sortie : referentiel/operateurs/VIVI/ (gares, villes, codes, rapport), puis fusion.py.

Usage :
    python referentiel/build_gares_vivi.py
    python referentiel/build_gares_vivi.py --offline
"""
import logging
import os
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

ZIP = os.path.join(GTFS_DIR, "BALTICS", "lv_gtfs.zip")


def load_stations(path: str = ZIP) -> list[dict]:
    if not os.path.exists(path):
        sys.exit(f"❌ {path} absent : lancer d'abord python BALTICS/ingest_baltics_gtfs.py")
    z = zipfile.ZipFile(path)
    stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False, encoding="utf-8-sig")
    used = set(pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["stop_id"])["stop_id"])
    # une gare = une gare mère du flux ("mgd-648", location_type 1), ses quais sont ses arrêts enfants : sans ce
    # regroupement, Rīga donnait 8 gares (pv-1, pv-1-1…), séparées de celle de LTG Link et d'Elron
    stops = stops.set_index("stop_id", drop=False)
    used_stops = stops[stops["stop_id"].isin(used)]
    parent = used_stops["parent_station"].where(used_stops["parent_station"].isin(stops.index), used_stops["stop_id"])
    out = []
    for pid, grp in used_stops.groupby(parent):
        p = stops.loc[pid]
        out.append({"cle": pid, "uic": "", "nom_gtfs": " ".join(p["stop_name"].split()),
                    "lat": float(p["stop_lat"]), "lon": float(p["stop_lon"]), "type": "gare",
                    "trains": "VIVI", "cars": "",
                    "codes": [("VIVI", c) for c in dict.fromkeys([pid, *grp["stop_id"]])]})
    logging.info(f"   {len(out)} gares Vivi (Lettonie)")
    return out


if __name__ == "__main__":
    # Vilnius - Riga : LTG Link dessert aussi la Lettonie, pas de pays imposé pour la Lituanie
    run("VIVI", "Vivi (Lettonie)", load_stations, op_country="LV")
