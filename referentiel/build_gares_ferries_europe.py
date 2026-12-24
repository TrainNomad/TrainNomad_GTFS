"""
Référentiel des gares TrainNomad — ports des ferries d'Europe (Corse, îles françaises, Estonie, Norvège, Danemark,
Écosse, Pays-Bas).

Source : FERRIES_EUROPE/*_gtfs.zip, préparés par FERRIES_EUROPE/ingest_ferries_europe.py.

Comme Brittany Ferries : un port = un arrêt du flux, de type « port », jamais cherché dans OpenRailwayMap ;
position du flux, ville par géocodage, puis fusion.py (attach_ports) le range avec la gare de sa ville. Les noms
des flux sont ramenés à « Ville (port) » : PORTS pour ceux qui ne donnent pas la ville, clean() pour les autres.
Un dossier de sortie par compagnie : referentiel/operateurs/<OP>/.

Usage :
    python referentiel/build_gares_ferries_europe.py      (python FERRIES_EUROPE/ingest_ferries_europe.py d'abord)
    python referentiel/build_gares_ferries_europe.py --op CALMAC,NORTHLINK
    python referentiel/build_gares_ferries_europe.py --offline
"""
import logging
import math
import os
import re
import sys
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import commun  # noqa: E402
from commun import GTFS_DIR, km, run  # noqa: E402

FEEDS = {
    "CORSICA_LINEA": ("Corsica Linea", "FR"),
    "CORSICA_FERRIES": ("Corsica Ferries", "FR"),
    "YEU_CONTINENT": ("Yeu-Continent", "FR"),
    "ILES_BRETAGNE": ("bateaux des îles bretonnes", "FR"),
    "GIRONDE_FERRIES": ("bacs de la Gironde", "FR"),
    "TS_LAEVAD": ("TS Laevad", "EE"),
    "FJORD_LINE": ("Fjord Line", "NO"),
    "NORDLAND": ("bateaux du Nordland", "NO"),
    "MOLSLINJEN": ("Molslinjen", "DK"),
    "SAMSO_REDERI": ("Samsø Rederi", "DK"),
    "AEROFAERGERNE": ("Ærøfærgerne", "DK"),
    "LAESOEFAERGEN": ("Læsøfærgen", "DK"),
    "CALMAC": ("Caledonian MacBrayne", "GB"),
    "NORTHLINK": ("NorthLink Ferries", "GB"),
    "PENTLAND_FERRIES": ("Pentland Ferries", "GB"),
    "DOEKSEN": ("Rederij Doeksen", "NL"),
    "TESO": ("TESO", "NL"),
    "WAGENBORG": ("Wagenborg", "NL"),
    "WESTERSCHELDE_FERRY": ("Westerschelde Ferry", "NL"),
}

# nom du flux -> nom du port, quand le flux ne donne pas la ville ou l'écrit mal
PORTS = {
    # Corse
    "BASTIA": "Bastia (port)", "MARSEILLE": "Marseille (port de la Joliette)", "AJACCIO": "Ajaccio (port)",
    "PROPRIANO": "Propriano (port)", "L'ÎLE-ROUSSE": "L'Île-Rousse (port)", "SÈTE": "Sète (port)",
    "Ile-Rousse": "L'Île-Rousse (port)", "Sete": "Sète (port)", "PortoFerraio": "Portoferraio (port)",
    "Minorque": "Ciutadella de Menorca (port)", "Savone": "Savone - Vado Ligure (port)",
    # îles françaises, Gironde
    "Port de Fromentine": "Fromentine (port)", "Port de Joinville": "L'Île-d'Yeu (Port-Joinville)",
    "Embarcadère Île d'Arz": "Île-d'Arz (port)", "Embarcadère Séné": "Séné (embarcadère)",
    "Gare maritime Vannes": "Vannes (gare maritime)",
    "Embarcadère Pointe de l'Arcouest": "Ploubazlanec (pointe de l'Arcouest)",
    "Embarcadère Île de Bréhat": "Île-de-Bréhat (port)", "Hoëdic": "Hoëdic (port)", "Houat": "Houat (port)",
    "Belle-Île-en-Mer - Gare maritime": "Belle-Île-en-Mer (Le Palais)", "Île de Groix - Gare maritime": "Île de Groix (port)",
    "Lorient - Gare maritime": "Lorient (gare maritime)", "Quiberon - Gare maritime": "Quiberon (gare maritime)",
    "Gare maritime LE CONQUET": "Le Conquet (port)", "Gare maritime de BREST": "Brest (gare maritime)",
    "Gare maritime AUDIERNE": "Audierne (port)", "Gare maritime CAMARET": "Camaret-sur-Mer (port)",
    "Gare maritime OUESSANT": "Ouessant (port)", "Gare maritime de SEIN": "Île-de-Sein (port)",
    "Gare maritime MOLENE": "Île-Molène (port)",
    "Embarcadère du Verdon": "Le Verdon-sur-Mer (embarcadère)", "Embarcadère de Blaye": "Blaye (embarcadère)",
    "Embarcadère de Lamarque": "Lamarque (embarcadère)", "Embarcadère de Royan": "Royan (embarcadère)",
    # Norvège, Danemark
    "Risavika utenriksterminal": "Stavanger (Risavika)", "Bergen Jektevik terminal": "Bergen (Jekteviken)",
    "Hirtshals Fjordlineterminalen": "Hirtshals (Fjord Line)", "Gardsøya kai Vega": "Vega (Gardsøya)",
    "Havnepladsen (Frederikshavn Færgeleje)": "Frederikshavn (port)",
    "Vesterø Færgehavn (Læsø Kommune)": "Læsø (Vesterø Havn)", "Søby Havn (Ærø Kommune)": "Søby Ærø (port)",
    "Aarhus Havn, Dokk1 (færge)": "Aarhus (Dokk1)", "Svendborg Færgehavn": "Svendborg (port)",
    # Écosse
    "Mallaig (CalMac) Ferry Terminal": "Mallaig (port)", "Tarbert (Loch Fyne) Ferry Terminal": "Tarbert Loch Fyne (port)",
    "Tarbert (Harris) Ferry Terminal": "Tarbert Harris (port)",
    "Kirkwall Orkney Hatston Ferry Terminal": "Kirkwall (Hatston)",
    "Lerwick Shetland Holmsgarth Ferry Terminal": "Lerwick (Holmsgarth)",
    "Stromness Orkney Ferry Terminal": "Stromness (port)",
    # Pays-Bas
    "Texel": "Texel ('t Horntje)", "Holwert": "Holwerd (port)", "Vlissingen, Westerhavenweg": "Vlissingen (port)",
    "Breskens, Veerhaven": "Breskens (port)",
}


VILLE_MAX_KM = 25.0         # ville trouvée plus loin que ça : le point est en mer, le géocodage a rendu un pays ou une région
ANNEAU_KM = (0.4, 1.0)      # points essayés autour du quai pour retomber sur la terre
_city_of = commun.city_of
_noms: dict[tuple, str] = {}  # position du port -> son nom sans parenthèse, ville provisoire si le géocodage ne dit rien


def city_of_port(nominatim, wd, lat, lon, country_hint=""):
    """Ville d'un port. Un quai est souvent posé sur l'eau, hors de toute commune (Ajaccio, Fromentine ->
    « France métropolitaine ») : la commune est alors cherchée en anneau autour de lui."""
    def ok(res):
        coord = res[1].get("coord")
        return bool(res[0]) and bool(coord) and coord[0] is not None and km(lat, lon, *coord[:2]) <= VILLE_MAX_KM

    first = _city_of(nominatim, wd, lat, lon, country_hint)
    if ok(first):
        return first
    for r in ANNEAU_KM:
        for dy, dx in ((0, 1), (0, -1), (1, 0), (-1, 0)):
            res = _city_of(nominatim, wd, lat + dy * r / 111, lon + dx * r / (111 * math.cos(math.radians(lat))), country_hint)
            if ok(res):
                return res
    # nom de commune sans fiche Wikidata : gardé ; pays, région ou rien (--offline, serveur muet) : ville provisoire
    # au nom du port, cherchée de nouveau au prochain passage
    if first[1] and not first[0]:
        return first
    name = _noms.get((lat, lon))
    return ("", {"fr": name, "en": name, "coord": None, "p17": [], "country": country_hint}) if name else ("", {})


commun.city_of = city_of_port


def clean(name: str) -> str:
    name = " ".join(name.split())
    if name in PORTS:
        return PORTS[name]
    fast = re.sub(r"\s+hurtigbåtkai\b", "", name)
    if fast != name:
        return f"{fast} (bateau rapide)"  # ponton distinct du quai des ferries (Bodø, Svolvær)
    base = re.sub(r"\s+(Ferry Terminal|ferjekai|ferjeterminal|sadam|Havn \(færge\))$", "", name)
    return f"{base} (port)"


def names(st, f, country):
    fr = st["nom_gtfs"]
    en = (fr.replace("(port)", "(ferry terminal)").replace("(gare maritime)", "(ferry terminal)")
          .replace("(embarcadère)", "(ferry pier)").replace("(bateau rapide)", "(express boat)"))
    return fr, en, en if country == "GB" else fr


def loader(op: str):
    path = os.path.join(GTFS_DIR, "FERRIES_EUROPE", f"{op.lower()}_gtfs.zip")

    def load() -> list[dict]:
        z = zipfile.ZipFile(path)
        stops = pd.read_csv(z.open("stops.txt"), dtype=str, keep_default_na=False)
        out = [{"cle": r.stop_id, "uic": "", "nom_gtfs": clean(r.stop_name), "lat": float(r.stop_lat),
                "lon": float(r.stop_lon), "type": "port", "trains": "", "cars": "FERRY", "codes": [(op, r.stop_id)]}
               for r in stops.itertuples(index=False)]
        _noms.update({(p["lat"], p["lon"]): re.sub(r"\s*\(.*$", "", p["nom_gtfs"]) for p in out})
        logging.info(f"   {len(out)} ports {op}")
        return out
    return path, load


if __name__ == "__main__":
    only = {o.upper() for o in sys.argv[sys.argv.index("--op") + 1].split(",")} if "--op" in sys.argv else set(FEEDS)
    done = 0
    for op, (title, country) in FEEDS.items():
        path, load = loader(op)
        if op not in only:
            continue
        if not os.path.exists(path):
            logging.warning(f"⚠️ {op} : {os.path.basename(path)} absent, référentiel inchangé")
            continue
        run(op, f"Ports {title}", load, op_country=country, names=names, chercher_uic=False)
        done += 1
    if not done:
        sys.exit("❌ aucun GTFS : lancer d'abord python FERRIES_EUROPE/ingest_ferries_europe.py")
