"""
Télécharge et prépare le GTFS ferroviaire suédois : SJ (Snabbtåg Stockholm - Göteborg / Malmö, InterCity, trains
de nuit vers le nord), Snälltåget, Vy Tåg (Norrland, Stockholm - Narvik), Mälartåg, Västtågen, Pågatåg et
Öresundståg (Skånetrafiken), Norrtåg, Krösatåg, Tåg i Bergslagen, X-tåget, Arlanda Express...

Source : Trafiklab / Samtrafiken, GTFS national officiel de tous les transports publics suédois (licence CC0).
Deux jeux, chacun avec sa propre clé API (gratuite, https://developer.trafiklab.se) :
  - « GTFS Sweden 3 » : https://opendata.samtrafiken.se/gtfs-sweden/sweden.zip?key=...
  - « GTFS Sverige 2 » : https://api.resrobot.se/gtfs/sweden.zip?key=... (50 téléchargements par mois en Bronze)
Le script essaie Sweden 3 puis Sverige 2 avec la même clé : variable d'environnement TRAFIKLAB_KEY (secret GitHub
du même nom pour le workflow gtfs-sweden.yml).

Ce que fait le script :
  ✓ trains seuls (route_type 2 et 100 à 117) ; pendeltåg de Stockholm et Göteborg (109, banlieue) non repris,
    comme le S-tog de Copenhague
  ✓ numéro du train dans trip_short_name, sinon route_short_name (chiffres seuls)
  ✓ pendeltåg de Stockholm (SL) et chemins de fer-musées (Lennakatten, TJF) écartés
  ✓ quai ramené à la gare (parent_station) pour le référentiel (referentiel/build_gares_sj.py) ; pas d'UIC
  ✓ type dans route_desc : « SJ Snabbtåg », « SJ Nattåg »..., sinon le nom de la compagnie
  ✓ stop_times lu par morceaux (flux national volumineux)
  Les trains déjà publiés par le flux danois (Öresundståg, Snälltåget) et norvégien (Vy Oslo - Göteborg) sont
  écartés par build_network.py (comparaison des gares et horaires).

Usage :
    TRAFIKLAB_KEY=... python SWEDEN/ingest_se_gtfs.py
    python SWEDEN/ingest_se_gtfs.py --input sweden.zip   (fichier déjà téléchargé)
"""
import argparse
import io
import logging
import os
import re
import sys
import zipfile
from datetime import date, timedelta

import pandas as pd
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from ingest_de_gtfs import download  # noqa: E402

OUTPUT_ZIP = os.path.join(BASE_DIR, "se_gtfs.zip")
# (nom, adresse) : une clé n'ouvre que le jeu pour lequel elle a été créée (403 / 401 sinon)
SOURCES = [("GTFS Sweden 3", "https://opendata.samtrafiken.se/gtfs-sweden/sweden.zip?key={key}"),
           ("GTFS Sverige 2", "https://api.resrobot.se/gtfs/sweden.zip?key={key}")]

RAIL_ROUTE_TYPES = {"2"} | {str(t) for t in range(100, 118)} - {"109"}
# catégorie selon route_type (types étendus GTFS), pour SJ seulement
SJ_CATEGORIES = {"101": "Snabbtåg", "102": "InterCity", "103": "InterCity", "105": "Nattåg", "106": "Regional"}
# compagnies écartées : pendeltåg de Stockholm (classés 106 comme les trains régionaux, numérotés par ligne 40, 41,
# 43...) et chemins de fer-musées (Lennakatten Uppsala - Faringe, TJF Hultsfred - Västervik)
EXCLUDED_AGENCIES = {"Storstockholms Lokaltrafik", "Lennakatten", "TJF"}
# agence (autorité organisatrice) -> marque des trains affichée
BRANDS = {"Västtrafik": "Västtågen", "Skånetrafiken": "Pågatåg", "Östgötatrafiken": "Östgötapendeln",
          "X-trafik": "X-tåget", "Jönköpings Länstrafik": "Krösatåg", "Krösatågen Öst": "Krösatåg",
          "Krösatågen Syd": "Krösatåg", "Tågåkeriet i Bergslagen": "Tåg i Bergslagen"}


def read(z: zipfile.ZipFile, name: str) -> pd.DataFrame:
    return pd.read_csv(z.open(name), dtype=str, keep_default_na=False, encoding="utf-8-sig")


def build(src: str, dst: str) -> dict:
    since = (date.today() - timedelta(days=1)).strftime("%Y%m%d")
    stats = {}
    with zipfile.ZipFile(src) as z:
        names = set(z.namelist())
        agency, routes, stops, trips = (read(z, n) for n in ("agency.txt", "routes.txt", "stops.txt", "trips.txt"))
        cal = read(z, "calendar.txt") if "calendar.txt" in names else pd.DataFrame(columns=["service_id"])
        cd = read(z, "calendar_dates.txt") if "calendar_dates.txt" in names else \
            pd.DataFrame(columns=["service_id", "date", "exception_type"])
        stats["types_de_lignes"] = routes["route_type"].value_counts().to_dict()
        routes = routes[routes["route_type"].isin(RAIL_ROUTE_TYPES)].copy()
        excluded = set(agency.loc[agency["agency_name"].isin(EXCLUDED_AGENCIES), "agency_id"])
        routes = routes[~routes["agency_id"].isin(excluded)]
        active = set(cal.loc[cal["end_date"] >= since, "service_id"]) if "end_date" in cal else set()
        active |= set(cd.loc[(cd["date"] >= since) & (cd["exception_type"] == "1"), "service_id"])
        trips = trips[trips["route_id"].isin(set(routes["route_id"])) & trips["service_id"].isin(active)].copy()
        keep_ids = set(trips["trip_id"])
        parts = []
        for chunk in pd.read_csv(z.open("stop_times.txt"), dtype=str, keep_default_na=False, encoding="utf-8-sig",
                                 chunksize=1_000_000):
            parts.append(chunk[chunk["trip_id"].isin(keep_ids)])
        st = pd.concat(parts) if parts else pd.DataFrame(columns=["trip_id", "stop_id", "stop_sequence"])

    # compagnie et type
    names_by_id = dict(zip(agency["agency_id"], agency["agency_name"]))
    routes["agency_name"] = routes["agency_id"].map(names_by_id).fillna("")
    routes["route_desc"] = [f"SJ {SJ_CATEGORIES.get(rt, 'Tåg')}" if a == "SJ" else BRANDS.get(a, a or "Tåg")
                            for a, rt in zip(routes["agency_name"], routes["route_type"])]
    trips = trips.drop(columns=["route_desc"], errors="ignore")
    trips = trips.merge(routes[["route_id", "route_desc", "route_short_name"]], on="route_id", how="left")
    # numéro du train : trip_short_name, sinon route_short_name (GTFS Sverige 2 : une ligne par numéro de train,
    # « 274 » = SJ 274 Stockholm - Ljusdal, « 383 » = Vy Göteborg - Oslo)
    short = trips["trip_short_name"] if "trip_short_name" in trips else pd.Series("", index=trips.index)
    short = short.str.strip().where(short.str.strip().str.fullmatch(r"\d+"), trips["route_short_name"].str.strip())
    trips["trip_short_name"] = short.map(lambda s: s.lstrip("0") if re.fullmatch(r"\d+", s) else "")
    trips = trips.drop(columns="route_short_name")

    # quai -> gare
    parent = dict(zip(stops["stop_id"], stops["parent_station"])) if "parent_station" in stops else {}
    st = st.copy()
    st["stop_id"] = st["stop_id"].map(lambda s: parent.get(s) or s)
    if "pickup_type" in st and "drop_off_type" in st:
        st = st[~((st["pickup_type"] == "1") & (st["drop_off_type"] == "1"))]
    st["seq"] = st["stop_sequence"].astype(int)
    st = st.sort_values(["trip_id", "seq"])
    st = st[~((st["trip_id"] == st["trip_id"].shift()) & (st["stop_id"] == st["stop_id"].shift()))]
    counts = st.groupby("trip_id").size()
    st = st[st["trip_id"].isin(counts[counts >= 2].index)].drop(columns="seq")
    trips = trips[trips["trip_id"].isin(set(st["trip_id"]))]
    if trips.empty:
        raise ValueError("aucun train dans le flux suédois")

    stops = stops[stops["stop_id"].isin(set(st["stop_id"]))].copy()
    routes = routes[routes["route_id"].isin(set(trips["route_id"]))]
    agency = agency[agency["agency_id"].isin(set(routes["agency_id"]))]
    services = set(trips["service_id"])
    cal, cd = cal[cal["service_id"].isin(services)], cd[cd["service_id"].isin(services)]

    keep = lambda df, cols: df[[c for c in cols if c in df]]  # noqa: E731
    tables = {
        "agency.txt": keep(agency, ("agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang")),
        "routes.txt": keep(routes, ("route_id", "agency_id", "route_short_name", "route_long_name", "route_desc",
                                    "route_type")),
        "stops.txt": keep(stops, ("stop_id", "stop_name", "stop_lat", "stop_lon")),
        "trips.txt": keep(trips, ("route_id", "service_id", "trip_id", "trip_headsign", "trip_short_name",
                                  "direction_id", "route_desc")),
        "calendar.txt": cal, "calendar_dates.txt": cd,
        "stop_times.txt": keep(st, ("trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence",
                                    "pickup_type", "drop_off_type")),
    }
    tmp = dst + ".part"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as out:
        for name, df in tables.items():
            if name in ("calendar.txt", "calendar_dates.txt") and df.empty:
                continue
            buf = io.StringIO()
            df.to_csv(buf, index=False, lineterminator="\n")
            out.writestr(name, buf.getvalue())
    os.replace(tmp, dst)
    days = pd.concat([cal.get("end_date", pd.Series(dtype=str)), cd.get("date", pd.Series(dtype=str))])
    stats.update({"au": days.max() if len(days) else "", "trajets": len(trips),
                  "trajets_numerotes": int((trips["trip_short_name"] != "").sum()), "passages": len(st),
                  "gares": len(stops), "types": trips["route_desc"].value_counts().to_dict()})
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", help="GTFS Sverige 2 déjà téléchargé")
    args = ap.parse_args()
    print("=" * 60)
    print("🚆 Ingestion GTFS Suède (SJ, Snälltåget, Vy, trains régionaux)")
    print("=" * 60)
    raw = args.input or OUTPUT_ZIP + ".raw"
    try:
        if not args.input:
            key = os.environ.get("TRAFIKLAB_KEY")
            if not key:
                raise RuntimeError("clé Trafiklab absente (variable TRAFIKLAB_KEY, secret GitHub du même nom)")
            for i, (label, url) in enumerate(SOURCES):
                try:
                    # Samtrafiken refuse (HTTP 406) toute requête qui n'accepte pas gzip ; download() la défait
                    download(url.format(key=key), raw, {"Accept-Encoding": "gzip"})
                    logging.info(f"   source : {label}")
                    break
                except requests.HTTPError as e:
                    code = e.response.status_code if e.response is not None else 0
                    if code not in (401, 403) or i == len(SOURCES) - 1:
                        raise
                    logging.info(f"   clé refusée par {label} (HTTP {code}) : essai de {SOURCES[i + 1][0]}")
        stats = build(raw, OUTPUT_ZIP)
    finally:
        if not args.input and os.path.exists(raw):
            os.remove(raw)
    for k, v in stats.items():
        logging.info(f"   {k} : {v}")
    print(f"\n✅ {OUTPUT_ZIP} ({os.path.getsize(OUTPUT_ZIP) / 1e6:.1f} Mo)")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except Exception as e:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            # la clé ne doit pas apparaître dans le résumé
            msg = re.sub(r"key=[^&\s]+", "key=***", " ".join(str(e).split()))
            print(f"::error::Suède : {type(e).__name__} : {msg[:500]}")
        raise
