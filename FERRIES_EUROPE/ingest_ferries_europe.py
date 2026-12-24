"""
Ferries d'Europe : un GTFS par compagnie, extrait des GTFS officiels. Tous sans compte ni clé.
(Brittany Ferries, Transmanche et Irish Ferries ont leur propre script : FERRIES/ingest_ferries.py.)

Sources :
  - France : transport.data.gouv.fr. Corsica Linea, Corsica Ferries, Yeu-Continent (Licence Ouverte 2.0) ; îles
    bretonnes et estuaire de la Gironde (ODbL)
  - Estonie : registre des transports publics, TS Laevad (Saaremaa / Muhu et Hiiumaa)
  - Norvège : Entur (NLOD), Fjord Line et les bateaux du comté de Nordland (Bodø - Lofoten)
  - Danemark : Rejseplanen, le même GTFS national que les trains DSB
  - Écosse : Bus Open Data Service (Open Government Licence)
  - Pays-Bas : OVapi, le même GTFS national que les trains NS

Ce que fait le script :
  ✓ lignes de type bateau (4, 1000 à 1299) de la compagnie, traversées d'au moins `min_km`
  ✓ quais ramenés à leur port (parent_station)
  ✓ traversées identiques (mêmes ports, mêmes heures) réunies en un trajet avec toutes ses dates : TS Laevad
    publie un trajet par date (16 800), le réseau n'en garde que les horaires différents
  ✓ dates passées et shapes.txt retirés (tracés en mer : lignes route=ferry d'OpenStreetMap, traces/build_traces.py)

Écartés exprès :
  - Corsica Linea vers l'Algérie et la Tunisie : hors du périmètre européen du site
  - six lignes CalMac déjà dans le flux National Rail (UK/ingest_uk_gtfs.py), pour ne pas les proposer deux fois

Une source injoignable n'empêche pas les autres : ses compagnies sont signalées et leur GTFS publié est conservé.

Usage :
    python FERRIES_EUROPE/ingest_ferries_europe.py
    python FERRIES_EUROPE/ingest_ferries_europe.py --op CALMAC,NORTHLINK
    python FERRIES_EUROPE/ingest_ferries_europe.py --dossier chemin/      (fichiers déjà téléchargés, nommés <cle>.zip)
"""
import argparse
import io
import logging
import os
import shutil
import sys
import tempfile
import zipfile
from datetime import date, timedelta

import numpy as np
import pandas as pd

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from ingest_de_gtfs import download  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

DATAGOUV = "https://www.data.gouv.fr/api/1/datasets/r/"
ENTUR = "https://storage.googleapis.com/marduk-production/outbound/gtfs/rb_{}-aggregated-gtfs.zip"
SOURCES = {
    "corsica_linea": DATAGOUV + "13977931-86ae-4b7a-9598-d222333a5fbd",
    "corsica_ferries": DATAGOUV + "b95d6838-1143-4653-840f-eebc33c16fa7",
    "yeu": DATAGOUV + "b57c66f2-ecaf-4934-a530-753bcb8aad04",
    "bretagne": DATAGOUV + "8c7b32d0-6481-4bb8-b903-c50a04c72fec",
    "gironde": DATAGOUV + "c3f86058-0be8-41f2-aa98-82d3a5625f22",
    "tslaevad": "https://eu-gtfs.remix.com/tslaevad.zip",
    "no_fjl": ENTUR.format("fjl"),
    "no_nor": ENTUR.format("nor"),
    "dk": "https://www.rejseplanen.info/labs/GTFS.zip",
    "sco": "https://data.bus-data.dft.gov.uk/timetable/download/gtfs-file/scotland/",
    "nl": "https://gtfs.ovapi.nl/nl/gtfs-nl.zip",
}
# opérateur -> source, agences (débuts de agency_name ; "" = toutes), distance minimale, et exclusions
COMPAGNIES = {
    "CORSICA_LINEA": {"src": "corsica_linea", "agences": ("",), "sans_ports": {"ALG", "BEJ", "TUN"}},
    "CORSICA_FERRIES": {"src": "corsica_ferries", "agences": ("",)},
    "YEU_CONTINENT": {"src": "yeu", "agences": ("",)},
    "ILES_BRETAGNE": {"src": "bretagne", "agences": ("Liaison maritime", "Liaisons maritimes"), "min_km": 1},
    "GIRONDE_FERRIES": {"src": "gironde", "agences": ("",)},
    "TS_LAEVAD": {"src": "tslaevad", "agences": ("",)},
    "FJORD_LINE": {"src": "no_fjl", "agences": ("",)},
    # 155 pontons dans le flux : seules restent les lignes qui touchent une gare (Bodø, Mosjøen) ou les Lofoten
    "NORDLAND": {"src": "no_nor", "agences": ("",), "min_km": 15,
                 "ports_requis": ("Bodø", "Mosjøen", "Svolvær", "Lødingen", "Moskenes")},
    "MOLSLINJEN": {"src": "dk", "agences": ("Mols-Linien",)},
    "SAMSO_REDERI": {"src": "dk", "agences": ("Samsø Rederi",)},
    "AEROFAERGERNE": {"src": "dk", "agences": ("Ærøfærgerne",)},
    "LAESOEFAERGEN": {"src": "dk", "agences": ("NT",)},
    # Dunoon, Rothesay, Craignure, Armadale, Barra / South Uist, Stornoway : déjà dans National Rail
    "CALMAC": {"src": "sco", "agences": ("Caledonian MacBrayne",),
               "sans_lignes": {"CM1", "CM3", "CM11", "CM18", "CM20", "CM25"}},
    "NORTHLINK": {"src": "sco", "agences": ("Northlink Ferries", "NorthLink Ferries")},
    "PENTLAND_FERRIES": {"src": "sco", "agences": ("Pentland Ferries",)},
    "DOEKSEN": {"src": "nl", "agences": ("Rederij Doeksen",)},
    "TESO": {"src": "nl", "agences": ("TESO",)},
    "WAGENBORG": {"src": "nl", "agences": ("Wagenborg Passagiersdiensten",)},
    "WESTERSCHELDE_FERRY": {"src": "nl", "agences": ("Westerschelde Ferry",)},
}
# OVapi : la zone d'arrêt (parent) est mal placée ou mal nommée (Lauwersoog, « Haven » au Texel), le quai est juste
SANS_PARENT = {"nl"}
MIN_KM = 2.0            # port de départ -> port le plus éloigné, à vol d'oiseau
CHUNK = 2_000_000
JOURS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def out_path(op: str) -> str:
    return os.path.join(BASE_DIR, f"{op.lower()}_gtfs.zip")


def chunks(z: zipfile.ZipFile, name: str):
    for c in pd.read_csv(z.open(name), dtype=str, keep_default_na=False, encoding="utf-8-sig", chunksize=CHUNK):
        c.columns = c.columns.str.strip()
        yield c


def read(z: zipfile.ZipFile, name: str) -> pd.DataFrame:
    return pd.concat(list(chunks(z, name)), ignore_index=True)


def haversine_km(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
    a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * np.arcsin(np.sqrt(a))


def service_days(z: zipfile.ZipFile, wanted: set) -> dict[str, set]:
    """service_id -> dates de circulation (AAAAMMJJ), à partir d'hier (traversées de nuit en cours)."""
    first = date.today() - timedelta(days=1)
    floor = first.strftime("%Y%m%d")
    days: dict[str, set] = {s: set() for s in wanted}
    files = set(z.namelist())
    if "calendar.txt" in files:
        cal = read(z, "calendar.txt")
        for r in cal[cal["service_id"].isin(wanted)].to_dict("records"):
            a = max(date.fromisoformat(f"{r['start_date'][:4]}-{r['start_date'][4:6]}-{r['start_date'][6:]}"), first)
            b = date.fromisoformat(f"{r['end_date'][:4]}-{r['end_date'][4:6]}-{r['end_date'][6:]}")
            b = min(b, first + timedelta(days=400))  # « jusqu'en 2030 » : un an suffit au réseau
            while a <= b:
                if r[JOURS[a.weekday()]] == "1":
                    days[r["service_id"]].add(a.strftime("%Y%m%d"))
                a += timedelta(days=1)
    if "calendar_dates.txt" in files:
        for c in chunks(z, "calendar_dates.txt"):
            c = c[c["service_id"].isin(wanted) & (c["date"] >= floor)]
            for s, d, kind in zip(c["service_id"], c["date"], c["exception_type"]):
                (days[s].add if kind == "1" else days[s].discard)(d)
    return days


def extract(z: zipfile.ZipFile, ops: list[str]) -> dict[str, tuple]:
    """Tables utiles de chaque opérateur ; stop_times.txt n'est lu qu'une fois pour toute la source."""
    agency, routes = read(z, "agency.txt"), read(z, "routes.txt")
    stops = read(z, "stops.txt").drop_duplicates("stop_id")
    rt = pd.to_numeric(routes["route_type"], errors="coerce").fillna(-1).astype(int)
    routes = routes[(rt == 4) | rt.between(1000, 1299)].copy()
    if "agency_id" not in routes.columns:
        routes["agency_id"] = agency["agency_id"].iloc[0]
    routes_of = {}
    for op in ops:
        cfg = COMPAGNIES[op]
        ids = set(agency.loc[agency["agency_name"].str.startswith(cfg["agences"]), "agency_id"])
        r = routes[routes["agency_id"].isin(ids)]
        routes_of[op] = r[~r["route_short_name"].isin(cfg.get("sans_lignes", set()))]
    all_routes = set().union(*(set(r["route_id"]) for r in routes_of.values()))
    # Corsica Ferries répète des trip_id (même trajet, même service)
    trips = pd.concat([c[c["route_id"].isin(all_routes)] for c in chunks(z, "trips.txt")]).drop_duplicates("trip_id")
    wanted = set(trips["trip_id"])
    st = pd.concat([c[c["trip_id"].isin(wanted)] for c in chunks(z, "stop_times.txt")])
    days = service_days(z, set(trips["service_id"]))

    # quai -> port
    known = set(stops["stop_id"])
    if any(COMPAGNIES[op]["src"] in SANS_PARENT for op in ops):
        known = set()
    parent = dict(zip(stops["stop_id"], stops["parent_station"])) if "parent_station" in stops.columns else {}
    st["stop_id"] = [p if (p := parent.get(s, "")) in known else s for s in st["stop_id"]]
    st["_seq"] = pd.to_numeric(st["stop_sequence"])
    st = st.sort_values(["trip_id", "_seq"], kind="stable")
    for c in ("pickup_type", "drop_off_type"):
        if c not in st.columns:
            st[c] = ""
    return {op: (agency, r, trips[trips["route_id"].isin(set(r["route_id"]))], st, stops, days)
            for op, r in routes_of.items()}


def build(op: str, agency, routes, trips, st, stops, days) -> str:
    cfg = COMPAGNIES[op]
    if not len(trips):
        raise ValueError("aucune ligne de ferry dans la source")
    pos = {s: (float(a), float(b)) for s, a, b in zip(stops["stop_id"], stops["stop_lat"], stops["stop_lon"])
           if a.strip() and b.strip()}
    names = dict(zip(stops["stop_id"], stops["stop_name"]))
    needed = cfg.get("ports_requis")
    same: dict[str, str] = {}  # deux quais du même port, sans parent_station (Vesterø, Læsø) -> le premier
    seen: dict[str, str] = {}
    for s in sorted(set(st.loc[st["trip_id"].isin(set(trips["trip_id"])), "stop_id"])):
        first = seen.setdefault(names[s], s)
        same[s] = first if first == s or haversine_km(*pos[first], *pos[s]) < 1 else s
    meta = trips.set_index("trip_id")[["route_id", "service_id"]].to_dict("index")
    banned, min_km = cfg.get("sans_ports", set()), cfg.get("min_km", MIN_KM)
    merged: dict[tuple, set] = {}
    raw = 0
    for tid, g in st[st["trip_id"].isin(meta)].groupby("trip_id", sort=True):
        ids = [same[s] for s in g["stop_id"]]
        dates = days.get(meta[tid]["service_id"])
        if len(ids) < 2 or not dates or banned & set(ids):
            continue
        if needed and not any(names[s].startswith(needed) for s in ids):
            continue
        a = pos[ids[0]]
        if max(haversine_km(*a, *pos[s]) for s in ids[1:]) < min_km:
            continue
        raw += 1
        rows = tuple(zip(ids, g["arrival_time"], g["departure_time"], g["pickup_type"], g["drop_off_type"]))
        merged.setdefault((meta[tid]["route_id"], rows), set()).update(dates)
    if not merged:
        raise ValueError("aucune traversée à venir (horaires expirés ou hors saison)")

    t_rows, s_rows, c_rows = [], [], []
    services: dict[frozenset, str] = {}
    for i, ((route, rows), dates) in enumerate(sorted(merged.items()), 1):
        key = frozenset(dates)
        if key not in services:
            services[key] = f"S{len(services) + 1}"
            c_rows += [(services[key], d, "1") for d in sorted(key)]
        tid = f"{op}-{i}"
        t_rows.append((route, services[key], tid))
        s_rows += [(tid, arr, dep, sid, n, pu, do) for n, (sid, arr, dep, pu, do) in enumerate(rows, 1)]
    used_routes, used_stops = {r[0] for r in t_rows}, {r[3] for r in s_rows}
    routes = routes[routes["route_id"].isin(used_routes)].assign(route_type="4")
    cols = [c for c in ("stop_id", "stop_name", "stop_lat", "stop_lon", "stop_timezone") if c in stops.columns]
    ports = stops.loc[stops["stop_id"].isin(used_stops), cols].copy()
    ports["stop_name"] = [" ".join(n.split()) for n in ports["stop_name"]]
    tables = {
        "agency.txt": agency[agency["agency_id"].isin(set(routes["agency_id"]))],
        "routes.txt": routes[["route_id", "agency_id", "route_short_name", "route_long_name", "route_type"]],
        "trips.txt": pd.DataFrame(t_rows, columns=["route_id", "service_id", "trip_id"]),
        "stop_times.txt": pd.DataFrame(s_rows, columns=["trip_id", "arrival_time", "departure_time", "stop_id",
                                                        "stop_sequence", "pickup_type", "drop_off_type"]),
        "stops.txt": ports,
        "calendar_dates.txt": pd.DataFrame(c_rows, columns=["service_id", "date", "exception_type"]),
    }
    dst = out_path(op)
    with zipfile.ZipFile(dst + ".part", "w", zipfile.ZIP_DEFLATED, compresslevel=6) as out:
        for name, df in tables.items():
            buf = io.StringIO()
            df.to_csv(buf, index=False, lineterminator="\n")
            out.writestr(name, buf.getvalue())
    os.replace(dst + ".part", dst)
    last = max(d for _, d, _ in c_rows)
    return f"{raw} traversées -> {len(t_rows)} trajets, {len(ports)} ports, jusqu'au {last}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--op", default="", help="compagnies à refaire, séparées par des virgules (toutes par défaut)")
    ap.add_argument("--dossier", help="fichiers déjà téléchargés : <cle>.zip")
    args = ap.parse_args()
    ops = [o.strip().upper() for o in args.op.split(",") if o.strip()] or list(COMPAGNIES)
    if unknown := [o for o in ops if o not in COMPAGNIES]:
        sys.exit(f"❌ compagnie inconnue : {', '.join(unknown)} (connues : {', '.join(COMPAGNIES)})")
    tmp = args.dossier or tempfile.mkdtemp()
    stats, failed = {}, {}
    try:
        for key, url in SOURCES.items():
            group = [o for o in ops if COMPAGNIES[o]["src"] == key]
            if not group:
                continue
            # jamais un GTFS d'une exécution précédente republié à la place de celui qui manque
            for op in group:
                if os.path.exists(out_path(op)):
                    os.remove(out_path(op))
            src = os.path.join(tmp, f"{key}.zip")
            try:
                if not args.dossier:
                    download(url, src)
                with zipfile.ZipFile(src) as z:
                    parts = extract(z, group)
            except (OSError, RuntimeError, KeyError, ValueError, zipfile.BadZipFile) as e:
                failed.update({op: f"{type(e).__name__} {e}" for op in group})
                continue
            finally:
                if not args.dossier and os.path.exists(src):
                    os.remove(src)  # l'Écosse fait 470 Mo : pas toutes les sources sur le disque à la fois
            for op in group:
                try:
                    stats[op] = build(op, *parts[op])
                except (KeyError, ValueError) as e:
                    failed[op] = f"{type(e).__name__} {e}"
    finally:
        if not args.dossier:
            shutil.rmtree(tmp, ignore_errors=True)
    for op, v in stats.items():
        logging.info(f"   {op} : {v}")
    for op, why in failed.items():
        logging.error(f"❌ {op} : {' '.join(str(why).split())[:300]}")
    if not stats:
        sys.exit("❌ aucun GTFS produit")
    print("\n✅ GTFS prêts dans FERRIES_EUROPE/")
    print("➡️  Puis : python referentiel/build_gares_ferries_europe.py et python referentiel/fusion.py")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
