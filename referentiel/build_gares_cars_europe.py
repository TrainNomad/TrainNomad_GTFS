"""
Référentiel des gares TrainNomad — arrêts des cars des pays de CARS_EUROPE (Irlande, Estonie, Suède, Tchéquie, Italie…).

Source : CARS_EUROPE/*_gtfs.zip, préparés par CARS_EUROPE/ingest_cars_europe.py (noms irlandais « Ville (arrêt) », NaPTAN).

Comme FlixBus, PACO et ALSA : un arrêt = un arrêt du flux, de type « arret_car », jamais cherché dans
OpenRailwayMap ; position du flux, ville par géocodage, puis fusion.py (attach_bus_stops) le range dans la ville
qui ouvre son nom. Un dossier de sortie par compagnie : referentiel/operateurs/<OP>/.

Usage :
    python referentiel/build_gares_cars_europe.py      (python CARS_EUROPE/ingest_cars_europe.py d'abord)
    python referentiel/build_gares_cars_europe.py --op AIRCOACH,LUX_EXPRESS
    python referentiel/build_gares_cars_europe.py --offline
"""
import logging
import os
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import GTFS_DIR, run  # noqa: E402

FEEDS = {
    "BUS_EIREANN": ("bus_eireann_gtfs.zip", "Bus Éireann", "IE"),
    "AIRCOACH": ("aircoach_gtfs.zip", "Aircoach", "IE"),
    "IRISH_CITYLINK": ("irish_citylink_gtfs.zip", "Irish Citylink", "IE"),
    "DUBLIN_COACH": ("dublin_coach_gtfs.zip", "Dublin Coach", "IE"),
    "JJ_KAVANAGH": ("jj_kavanagh_gtfs.zip", "JJ Kavanagh", "IE"),
    "WEXFORD_BUS": ("wexford_bus_gtfs.zip", "Wexford Bus", "IE"),
    "LUX_EXPRESS": ("lux_express_gtfs.zip", "Lux Express", "EE"),
    "GOBUS": ("gobus_gtfs.zip", "GoBus", "EE"),
    "ESTONIAN_LINES": ("estonian_lines_gtfs.zip", "Estonian Lines", "EE"),
    "NOR_WAY": ("nor_way_gtfs.zip", "NOR-WAY", "NO"),
    "VY_BUSS": ("vy_buss_gtfs.zip", "Vy Buss", "NO"),
    "VY_BUS4YOU": ("vy_bus4you_gtfs.zip", "Vy Bus4You", "NO"),
    "ARRIVA_SI": ("arriva_si_gtfs.zip", "Arriva Slovenija", "SI"),
    "NOMAGO": ("nomago_gtfs.zip", "Nomago", "SI"),
    "APMS": ("apms_gtfs.zip", "AP Murska Sobota", "SI"),
    "Y_BUSS": ("y_buss_gtfs.zip", "Y-Buss", "SE"),
    "MASEXPRESSEN": ("masexpressen_gtfs.zip", "Masexpressen", "SE"),
    "BERGKVARA": ("bergkvara_gtfs.zip", "Bergkvara", "SE"),
    "VASTERVIK_EXPRESS": ("vastervik_express_gtfs.zip", "Västervik Express", "SE"),
    "SILVERLINJEN": ("silverlinjen_gtfs.zip", "Silverlinjen", "SE"),
    "KOMBARDO": ("kombardo_gtfs.zip", "Kombardo Expressen", "SE"),
    "HARJEDALINGEN": ("harjedalingen_gtfs.zip", "Härjedalingen", "SE"),
    "COTRAL": ("cotral_gtfs.zip", "Cotral", "IT"),
    "ARST_CAR": ("arst_car_gtfs.zip", "ARST Car", "IT"),
    "CALABRIA_CAR": ("calabria_car_gtfs.zip", "Cars Calabre", "IT"),
    "GALEB": ("galeb_gtfs.zip", "Galeb", "MK"),
    "LIVNOBUS": ("livnobus_gtfs.zip", "Livno-Bus", "BA"),
    "REGIOJET_CAR": ("regiojet_car_gtfs.zip", "RegioJet Bus", "CZ"),
    "BUSLINE_CZ": ("busline_cz_gtfs.zip", "BusLine", "CZ"),
    "ARRIVA_CZ_CAR": ("arriva_cz_car_gtfs.zip", "Arriva Bus", "CZ"),
    "UNITED_BUSES": ("united_buses_gtfs.zip", "United Buses", "CZ"),
    "TRADO_BUS": ("trado_bus_gtfs.zip", "Trado-Bus", "CZ"),
    "SAD_PRESOV": ("sad_presov_gtfs.zip", "SAD Prešov", "SK"),
    "SAD_HUMENNE": ("sad_humenne_gtfs.zip", "SAD Humenné", "SK"),
    "SAD_ZVOLEN": ("sad_zvolen_gtfs.zip", "SAD Zvolen", "SK"),
    "ARRIVA_MICHALOVCE": ("arriva_michalovce_gtfs.zip", "Arriva Michalovce", "SK"),
    "PLUSBUS": ("plusbus_gtfs.zip", "PlusBus", "PL"),
}


def names(st, f, country):
    name = " ".join(st["nom_gtfs"].split())
    return name, name, name


def loader(op: str):
    path = os.path.join(GTFS_DIR, "CARS_EUROPE", FEEDS[op][0])

    def load() -> list[dict]:
        if not os.path.exists(path):
            sys.exit(f"❌ {path} absent : lancer d'abord python CARS_EUROPE/ingest_cars_europe.py")
        z = zipfile.ZipFile(path)
        stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False)
        used = set(pd.read_csv(z.open("stop_times.txt"), dtype=str, usecols=["stop_id"])["stop_id"])
        out = []
        for r in stops[stops["stop_id"].isin(used)].itertuples(index=False):
            out.append({"cle": r.stop_id, "uic": "", "nom_gtfs": r.stop_name,
                        "lat": float(r.stop_lat), "lon": float(r.stop_lon), "type": "arret_car", "trains": "",
                        "cars": FEEDS[op][1], "codes": [(op, r.stop_id)]})
        logging.info(f"   {len(out)} arrêts {op}")
        return out
    return load


if __name__ == "__main__":
    only = {o.upper() for o in sys.argv[sys.argv.index("--op") + 1].split(",")} if "--op" in sys.argv else set(FEEDS)
    for op, (_, title, country) in FEEDS.items():
        if op not in only:
            continue
        run(op, f"Arrêts {title}", loader(op), op_country=country, names=names, chercher_uic=False)
