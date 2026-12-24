"""
Télécharge et prépare les GTFS ferroviaires de Serbie (Srbija Voz), du Monténégro (ŽPCG) et de Bulgarie (BDŽ).

Aucun des deux pays ne publie de GTFS officiel (ni srbvoz.rs, ni data.gov.rs, ni zpcg.me) ; la Bosnie-Herzégovine
(ŽFBH, ŽRS) non plus, et aucun flux ne la couvre : elle n'est pas traitée ici. Sources (bénévoles, à ne pas
activer sans accord des compagnies, voir operators.json) :
  - Serbie : GTFS généré chaque jour depuis le site officiel des horaires de Srbija Voz (w3.srbvoz.rs) par le
    projet gtfs-generators (gitlab.com/vekejsn/gtfs-generators, « srbijavoz merged ») ; seule l'agence Srbija Voz
    est gardée (les trains MÁV Subotica - Szeged sont publiés par le flux hongrois, ceux de ŽPCG ci-dessous)
  - Bulgarie : GTFS BDŽ de jbb.ghsq.de, aucun GTFS officiel (BDŽ ne publie que razpisanie.bdz.bg et Google
    Maps) ; les trains CFR Călători qui entrent en Bulgarie (Bucarest - Roussé) sont écartés : ils sont dans le
    flux roumain (ROMANIA/ingest_ro_xml.py)
  - Monténégro : GTFS ŽPCG de jbb.ghsq.de (même hébergeur que MÁV et European Sleeper), tous les trains de
    voyageurs dont Bar - Belgrade (aussi publié par Srbija Voz sous le même numéro : dédoublonné par
    build_network.py)

Particularités :
  - Serbie : route_short_name = catégorie + numéro (« Re 2901 », « ReX 8001 », « B 431 », « IC 1001 ») ;
    pas de trip_short_name. Le numéro va dans trip_short_name, la catégorie dans le type affiché
    (« Srbija Voz Re »). Noms de gares en cyrillique ; stop_id = code UIC à 7 chiffres (72xxxxx), ce qui facilite
    le référentiel (referentiel/build_gares_srbijavoz.py)
  - Monténégro : numéro dans trip_short_name ; stop_id internes, gares cherchées par nom et position
  - Bulgarie : même forme que la Serbie (stop_id = UIC, 52xxxxx en Bulgarie, 53xxxxx en Roumanie), mais
    route_short_name = catégorie facultative + numéro (« 10215 », « BV 1611 » rapide, « MBV 461 » international,
    « KPV » banlieue, écartée) ; type affiché « BDŽ », « BDŽ Barz », « BDŽ International »
  - horaire publié jusqu'au changement de service de décembre : build_network.py prolonge ensuite

Usage :
    python BALKANS/ingest_balkans_gtfs.py            (pays activés dans operators.json)
    python BALKANS/ingest_balkans_gtfs.py rs         (un seul pays : rs, me, bg)
    python BALKANS/ingest_balkans_gtfs.py rs --input fichier.zip
"""
import io
import json
import logging
import os
import re
import sys
import zipfile
from datetime import date, timedelta

import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from ingest_de_gtfs import download  # noqa: E402

FEEDS = {
    "rs": {"url": "https://gitlab.com/api/v4/projects/vekejsn%2Fgtfs-generators/packages/generic/"
                  "srbijavoz-merged-gtfs/latest/srbijavoz_merged.zip",
           "out": os.path.join(BASE_DIR, "rs_gtfs.zip"), "type": "Srbija Voz", "agencies": {"Srbija Voz"},
           "number": "route_category"},
    "me": {"url": "https://jbb.ghsq.de/gtfs/me-zpcg.gtfs.zip",
           "out": os.path.join(BASE_DIR, "me_gtfs.zip"), "type": "ŽPCG", "agencies": None, "number": "trip"},
    "bg": {"url": "https://jbb.ghsq.de/gtfs/bg-bdz.gtfs.zip",
           "out": os.path.join(BASE_DIR, "bg_gtfs.zip"), "type": "BDŽ", "agencies": None, "number": "route_number"},
}
# Bulgarie : catégorie devant le numéro -> type affiché ; sans catégorie : train de voyageurs ordinaire.
# KPV (крайградски влак) : trains de banlieue, écartés comme les banlieues des autres pays
BG_CATEGORIES = {"BV": "BDŽ Barz", "MBV": "BDŽ International", "PV": "BDŽ", "": "BDŽ"}
BG_EXCLUDED = {"KPV"}
BG_EXCLUDED_AGENCIES = {"CFR Calatori"}  # trains roumains : publiés par le flux CFR
# route_type ferroviaires (GTFS de base et étendus) ; les bus de remplacement éventuels sont écartés
RAIL_ROUTE_TYPES = {"2"} | {str(t) for t in range(100, 118)}
# Serbie : catégorie -> type affiché
RS_CATEGORIES = {"Re": "Srbija Voz Regio", "ReX": "Srbija Voz Regio Express", "B": "Srbija Voz Brzi",
                 "IC": "Srbija Voz InterCity", "IR": "Srbija Voz InterRegio"}


def read(z: zipfile.ZipFile, name: str, **kw):
    df = pd.read_csv(z.open(name), dtype=str, keep_default_na=False, encoding="utf-8-sig", skipinitialspace=True, **kw)
    if isinstance(df, pd.DataFrame):
        df.columns = [c.strip() for c in df.columns]
    return df


def running_services(cal: pd.DataFrame, cd: pd.DataFrame, since: str) -> set:
    """service_id ayant au moins un jour de circulation à partir de since (AAAAMMJJ)."""
    out = set(cal.loc[cal["end_date"] >= since, "service_id"]) if "end_date" in cal else set()
    if "date" in cd:
        out |= set(cd.loc[(cd["exception_type"] == "1") & (cd["date"] >= since), "service_id"])
    return out


def build(src: str, dst: str, feed: dict) -> dict:
    stats = {}
    since = (date.today() - timedelta(days=1)).strftime("%Y%m%d")
    with zipfile.ZipFile(src) as z:
        names = set(z.namelist())
        agency, routes, stops, trips = (read(z, n) for n in ("agency.txt", "routes.txt", "stops.txt", "trips.txt"))
        cal = read(z, "calendar.txt") if "calendar.txt" in names else pd.DataFrame(columns=["service_id"])
        cd = read(z, "calendar_dates.txt") if "calendar_dates.txt" in names else pd.DataFrame(columns=["service_id"])
        st = read(z, "stop_times.txt")
    if "agency_id" not in routes:
        routes["agency_id"] = agency["agency_id"].iloc[0] if "agency_id" in agency and len(agency) else ""
    agency["agency_name"] = agency["agency_name"].str.strip()

    # 1. trains de la compagnie qui circulent encore
    routes = routes[routes["route_type"].isin(RAIL_ROUTE_TYPES)].copy()
    if feed["agencies"]:
        ids = set(agency.loc[agency["agency_name"].isin(feed["agencies"]), "agency_id"])
        if not ids:
            raise RuntimeError(f"agence {feed['agencies']} absente du flux (agences : "
                               f"{', '.join(agency['agency_name'])})")
        routes = routes[routes["agency_id"].isin(ids)]
    trips = trips[trips["route_id"].isin(set(routes["route_id"]))]
    trips = trips[trips["service_id"].isin(running_services(cal, cd, since))].copy()
    stats["lignes_train"] = len(routes)

    # 2. numéro et type affiché
    short = routes.set_index("route_id")["route_short_name"].str.strip()
    if "trip_short_name" not in trips:
        trips["trip_short_name"] = ""
    if feed["number"] == "route_category":
        # « Re 2901 » -> catégorie Re, numéro 2901
        parts = trips["route_id"].map(short).fillna("").str.extract(r"^\s*([A-Za-z]*)\s*(\d+)")
        trips["trip_short_name"] = parts[1].fillna("")
        trips["route_desc"] = parts[0].fillna("").map(lambda c: RS_CATEGORIES.get(c, feed["type"]))
    elif feed["number"] == "route_number":
        # Bulgarie : « 10215 », « BV 1611 », « MBV 461 » : catégorie (facultative) + numéro
        parts = trips["route_id"].map(short).fillna("").str.extract(r"^\s*([A-Za-z]*)\s*(\d+)")
        cat = parts[0].fillna("")
        names = dict(zip(agency["agency_id"], agency["agency_name"]))
        brand = trips["route_id"].map(routes.set_index("route_id")["agency_id"]).map(names)
        keep_trip = ~cat.isin(BG_EXCLUDED) & ~brand.isin(BG_EXCLUDED_AGENCIES)
        stats["banlieue_et_cfr_ecartes"] = int((~keep_trip).sum())
        trips, cat, parts = trips[keep_trip].copy(), cat[keep_trip], parts[keep_trip]
        trips["trip_short_name"] = parts[1].fillna("")
        trips["route_desc"] = cat.map(lambda c: BG_CATEGORIES.get(c, feed["type"]))
    else:
        trips["trip_short_name"] = trips["trip_short_name"].str.strip().map(
            lambda s: s if re.fullmatch(r"\d+", s) else "")
        trips["route_desc"] = feed["type"]
    routes = routes.drop(columns=["route_desc"], errors="ignore").merge(trips.drop_duplicates("route_id")[["route_id", "route_desc"]], on="route_id", how="left")
    routes["route_desc"] = routes["route_desc"].fillna(feed["type"])

    # 3. points de simple passage retirés ; trajets d'au moins deux arrêts
    st = st[st["trip_id"].isin(set(trips["trip_id"]))]
    if "pickup_type" in st and "drop_off_type" in st:
        st = st[~((st["pickup_type"] == "1") & (st["drop_off_type"] == "1"))]
    counts = st.groupby("trip_id").size()
    st = st[st["trip_id"].isin(counts[counts >= 2].index)]
    trips = trips[trips["trip_id"].isin(set(st["trip_id"]))]
    if trips.empty:
        raise ValueError("aucun train dans le flux")

    used = set(st["stop_id"])
    parents = set(stops.loc[stops["stop_id"].isin(used), "parent_station"]) - {""} if "parent_station" in stops else set()
    stops = stops[stops["stop_id"].isin(used | parents)]
    routes = routes[routes["route_id"].isin(set(trips["route_id"]))]
    agency = agency[agency["agency_id"].isin(set(routes["agency_id"]))] if "agency_id" in agency else agency
    services = set(trips["service_id"])
    cal, cd = cal[cal["service_id"].isin(services)], cd[cd["service_id"].isin(services)]
    keep = lambda df, cols: df[[c for c in cols if c in df]]  # noqa: E731
    tables = {
        "agency.txt": keep(agency, ("agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang")),
        "routes.txt": keep(routes, ("route_id", "agency_id", "route_short_name", "route_long_name", "route_desc",
                                    "route_type")),
        "stops.txt": keep(stops, ("stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon", "location_type",
                                  "parent_station", "stop_timezone")),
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

    days = pd.concat([cal.get("start_date", pd.Series(dtype=str)), cal.get("end_date", pd.Series(dtype=str)),
                      cd.get("date", pd.Series(dtype=str))])
    stats.update({"du": days.min() if len(days) else "", "au": days.max() if len(days) else "",
                  "trajets": len(trips), "passages": len(st), "gares": len(stops),
                  "sans_numero": int((trips["trip_short_name"] == "").sum()),
                  "types": trips["route_desc"].value_counts().to_dict()})
    return stats


def main():
    args = sys.argv[1:]
    local = args[args.index("--input") + 1] if "--input" in args else None
    # sans argument : les pays activés dans operators.json (une source en panne et désactivée ne bloque pas les autres)
    with open(os.path.join(GTFS_DIR, "operators.json"), encoding="utf-8") as f:
        active = {os.path.basename(o.get("gtfs_path") or "") for o in json.load(f) if o.get("enabled", True)}
    chosen = [a for a in args if a in FEEDS] or [n for n in FEEDS if os.path.basename(FEEDS[n]["out"]) in active]
    if local and len(chosen) != 1:
        sys.exit("--input : préciser un seul pays (rs, me ou bg)")
    print("=" * 60)
    print("🚆 Ingestion GTFS Serbie (Srbija Voz), Monténégro (ŽPCG), Bulgarie (BDŽ)")
    print("=" * 60)
    failed = []
    for name in chosen:
        feed = FEEDS[name]
        raw = local or feed["out"] + ".raw"
        try:
            if not local:
                download(feed["url"], raw)
            stats = build(raw, feed["out"], feed)
            for k, v in stats.items():
                logging.info(f"   [{name}] {k} : {v}")
            print(f"✅ {feed['out']} ({os.path.getsize(feed['out']) / 1e6:.2f} Mo)")
        except Exception as e:
            # un pays en panne n'empêche pas l'autre ; sa version déjà publiée reste en place
            logging.error(f"❌ [{name}] {type(e).__name__} : {e}")
            failed.append(name)
        finally:
            if not local and os.path.exists(raw):
                os.remove(raw)
    if failed:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::error::Balkans (Serbie, Monténégro, Bulgarie) : échec pour {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
