"""
Référentiel des gares TrainNomad — opérateur SJ : trains suédois (SJ, Snälltåget, trains régionaux), avec les
gares norvégiennes et danoises desservies.

Source : SWEDEN/se_gtfs.zip (SWEDEN/ingest_se_gtfs.py). stop_id = gare du registre national suédois
(quais ramenés à la gare) ; aucun code UIC : la gare est cherchée dans OpenStreetMap par nom et position.
Les arrêts des bus de remplacement (Ersättningsbuss) sont des arrêts de bus (type « arret_car »).

Sortie : referentiel/operateurs/SJ/ (gares, villes, codes, rapport), puis fusion.py.

Usage :
    python referentiel/build_gares_sj.py
    python referentiel/build_gares_sj.py --offline
"""
import logging
import os
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

ZIP = os.path.join(GTFS_DIR, "SWEDEN", "se_gtfs.zip")


def load_stations(path: str = ZIP) -> list[dict]:
    if not os.path.exists(path):
        sys.exit(f"❌ {path} absent : lancer d'abord python SWEDEN/ingest_se_gtfs.py")
    z = zipfile.ZipFile(path)
    stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False, encoding="utf-8-sig")
    st = pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["trip_id", "stop_id"])
    trips = pd.read_csv(z.open("trips.txt"), dtype=str, keep_default_na=False, usecols=["trip_id", "route_id"])
    routes = pd.read_csv(z.open("routes.txt"), dtype=str, keep_default_na=False, usecols=["route_id", "route_type"])
    rtype = st.merge(trips, on="trip_id").merge(routes, on="route_id")
    by_train = set(rtype.loc[rtype["route_type"] != "3", "stop_id"])
    by_bus = set(rtype.loc[rtype["route_type"] == "3", "stop_id"])
    out = []
    for r in stops[stops["stop_id"].isin(by_train | by_bus)].to_dict("records"):
        train = r["stop_id"] in by_train
        out.append({"cle": r["stop_id"], "uic": "", "nom_gtfs": " ".join(r["stop_name"].split()),
                    "lat": float(r["stop_lat"]), "lon": float(r["stop_lon"]),
                    "type": "gare" if train else "arret_car", "trains": "SJ" if train else "",
                    "cars": "" if train else "BUS", "codes": [("SJ", r["stop_id"])]})
    logging.info(f"   {len(out)} gares et arrêts du flux suédois ({len(by_train)} desservis en train)")
    return out


if __name__ == "__main__":
    run("SJ", "Suède (SJ, Snälltåget, trains régionaux)", load_stations, op_country="")
