"""
Référentiel des gares TrainNomad — arrêts des cars interurbains des régions françaises (BreizhGo, Aléop, NOMAD, liO…).

Source : CARS_REGIONS/*_gtfs.zip, préparés par CARS_REGIONS/ingest_cars_regions.py (noms « Commune (arrêt) », un arrêt
par commune et par ligne).

Comme FlixBus, PACO et ALSA : un arrêt = un arrêt du flux, de type « arret_car », jamais cherché dans
OpenRailwayMap ; position du flux, puis fusion.py (attach_bus_stops) le range dans la ville qui ouvre son nom.
La ville n'est pas demandée à Nominatim (une requête par seconde, plusieurs heures) : la commune de chaque arrêt est
déjà connue (CARS_REGIONS/communes.csv, code INSEE), et son identifiant Wikidata est lu dans communes_wikidata.csv
(propriété P374 de Wikidata, CC0). Un dossier de sortie par région : referentiel/operateurs/<OP>/.

Usage :
    python referentiel/build_gares_cars_regions.py      (python CARS_REGIONS/ingest_cars_regions.py d'abord)
    python referentiel/build_gares_cars_regions.py --op BREIZHGO_CAR,ALEOP_CAR
    python referentiel/build_gares_cars_regions.py --offline
"""
import csv
import logging
import os
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sources  # noqa: E402
from commun import GTFS_DIR, run  # noqa: E402

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, GTFS_DIR)
from build_network import REGION_COACH_TYPES  # noqa: E402


def names(st, f, country):
    name = " ".join(st["nom_gtfs"].split())
    return name, name, name


def read_csv(*path) -> list[dict]:
    with open(os.path.join(*path), encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f, delimiter=";"))


def situate(stops: list[dict]):
    """Commune de chaque arrêt posée dans le cache de Nominatim, et fiches Wikidata demandées par paquets."""
    commune = {(r["lat"], r["lon"]): (r["insee"], r["commune"]) for r in read_csv(GTFS_DIR, "CARS_REGIONS", "communes.csv")}
    qids = {r["insee"]: r["wikidata"] for r in read_csv(BASE_DIR, "communes_wikidata.csv")}
    nominatim, wanted = sources.Nominatim(), set()
    for s in stops:
        insee, name = commune.get((f"{s['lat']:.4f}", f"{s['lon']:.4f}"), ("", ""))
        # clé de Nominatim.city, sur la position arrondie comme la lit build_operator
        key = f"{s['lat']:.4f},{s['lon']:.4f}"
        if name and nominatim.cache.get(key) is None:
            qid = qids.get(insee, "")
            wanted.add(qid)
            nominatim.cache.set(key, {"name": name, "name_fr": name, "name_en": "", "wikidata": qid, "type": "commune",
                                      "country": "FR"})
    nominatim.save()
    wd = sources.Wikidata()
    wd.get_many(sorted(wanted - {""}))
    wd.save()


def loader(op: str):
    path = os.path.join(GTFS_DIR, "CARS_REGIONS", f"{op.lower()}_gtfs.zip")

    def load() -> list[dict]:
        if not os.path.exists(path):
            sys.exit(f"❌ {path} absent : lancer d'abord python CARS_REGIONS/ingest_cars_regions.py")
        stops = pd.read_csv(zipfile.ZipFile(path).open("stops.txt"), dtype=str, keep_default_na=False)
        out = [{"cle": r.stop_id, "uic": "", "nom_gtfs": r.stop_name, "lat": float(r.stop_lat), "lon": float(r.stop_lon),
                "type": "arret_car", "trains": "", "cars": REGION_COACH_TYPES[op], "codes": [(op, r.stop_id)]}
               for r in stops.itertuples(index=False)]
        situate(out)
        logging.info(f"   {len(out)} arrêts {op}")
        return out
    return load


if __name__ == "__main__":
    only = {o.upper() for o in sys.argv[sys.argv.index("--op") + 1].split(",")} if "--op" in sys.argv else set(REGION_COACH_TYPES)
    for op, title in REGION_COACH_TYPES.items():
        if op in only:
            run(op, f"Arrêts {title}", loader(op), op_country="FR", names=names, chercher_uic=False)
