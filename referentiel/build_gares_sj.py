"""
Référentiel des gares TrainNomad — opérateur SJ : trains suédois (SJ, Snälltåget, trains régionaux), avec les
gares norvégiennes et danoises desservies.

Source : SWEDEN/se_gtfs.zip (SWEDEN/ingest_se_gtfs.py). stop_id = gare du registre national suédois à 9 chiffres
(quais ramenés à la gare), qui contient souvent l'UIC (740000002 -> 7400002 Göteborg C) : repris quand une gare de cet
UIC est déjà connue tout près (uic_from_id). Sinon la gare est cherchée dans OpenStreetMap par nom et position.
Les arrêts des bus de remplacement (Ersättningsbuss) sont des arrêts de bus (type « arret_car »).

Sortie : referentiel/operateurs/SJ/ (gares, villes, codes, rapport), puis fusion.py.

Usage :
    python referentiel/build_gares_sj.py
    python referentiel/build_gares_sj.py --offline
    python referentiel/build_gares_sj.py --avec-overpass   (recherche autour de la position : la plupart des gares
                                                          suédoises sont absentes de la recherche par nom)
"""
import logging
import math
import os
import re
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

ZIP = os.path.join(GTFS_DIR, "SWEDEN", "se_gtfs.zip")


REFERENTIEL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gares.csv")
UIC_PAYS = {"74": "SE", "76": "NO", "86": "DK", "80": "DE", "81": "AT"}
MAX_KM = 1.5


def known_uic() -> dict:
    """UIC déjà présents dans le référentiel commun (flux danois, norvégien, DB...) -> position."""
    if not os.path.exists(REFERENTIEL):
        return {}
    g = pd.read_csv(REFERENTIEL, sep=";", dtype=str, keep_default_na=False, usecols=["uic", "lat", "lon"])
    g = g[(g["uic"] != "") & (g["lat"] != "")].drop_duplicates("uic")
    return {u: (float(a), float(b)) for u, a, b in zip(g["uic"], g["lat"], g["lon"])}


def uic_from_id(stop_id: str, lat: float, lon: float, known: dict) -> str:
    """Identifiant national à 9 chiffres = souvent l'UIC : 2 premiers + 5 derniers chiffres (740000002 -> 7400002
    Göteborg C, 860000626 -> 8600626 København H). Pas toujours (gares allemandes, Huskvarna) : retenu seulement si
    une gare de cet UIC est déjà connue à moins de MAX_KM."""
    if not re.fullmatch(r"\d{9}", stop_id):
        return ""
    uic = stop_id[:2] + stop_id[-5:]
    if uic not in known:
        return ""
    k_lat, k_lon = known[uic]
    km = math.hypot(k_lat - lat, (k_lon - lon) * math.cos(math.radians(lat))) * 111.2
    return uic if km < MAX_KM else ""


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
    known = known_uic()
    out = []
    for r in stops[stops["stop_id"].isin(by_train | by_bus)].to_dict("records"):
        train = r["stop_id"] in by_train
        # "Alvesta station" -> "Alvesta", "Stockholm Centralstation" -> "Stockholm C" : noms d'OpenStreetMap
        name = re.sub(r"\s+station$", "", " ".join(r["stop_name"].split()))
        name = re.sub(r"\s+Centralstation$", " C", name)
        lat, lon = float(r["stop_lat"]), float(r["stop_lon"])
        uic = uic_from_id(r["stop_id"], lat, lon, known)
        g = {"cle": r["stop_id"], "uic": uic, "nom_gtfs": name, "lat": lat, "lon": lon,
             "type": "gare" if train else "arret_car", "trains": "SJ" if train else "",
             "cars": "" if train else "BUS", "codes": [("SJ", r["stop_id"])]}
        if uic:
            g["uic_pays"] = UIC_PAYS.get(uic[:2], "")
            g["code_osm"] = ("uic_ref", uic)
        out.append(g)
    logging.info(f"   {len(out)} gares et arrêts du flux suédois ({len(by_train)} desservis en train, "
                 f"{sum(1 for g in out if g['uic'])} avec un UIC déjà connu)")
    return out


if __name__ == "__main__":
    run("SJ", "Suède (SJ, Snälltåget, trains régionaux)", load_stations, op_country="")
