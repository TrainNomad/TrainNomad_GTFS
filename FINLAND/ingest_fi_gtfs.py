"""
Télécharge et prépare le GTFS ferroviaire finlandais : VR (Pendolino, InterCity, trains de nuit, trains
régionaux), dont Oulu - Haparanda en Suède.

Source : Fintraffic, Digitraffic rautatieliikenne (officiel, licence CC BY 4.0 : attribution « Fintraffic /
digitraffic.fi »), fichier gtfs-passenger-stops.zip : trains de voyageurs, arrêts commerciaux seuls. Régénéré
chaque jour vers 05:00 (heure finlandaise), horaire publié jusqu'à la fin de l'année d'horaire suivante.

Structure du flux :
  - agency.txt : une seule compagnie, VR ; fuseau Europe/Helsinki
  - routes.txt : route_type 102 = grandes lignes et trains régionaux, route_short_name = catégorie + numéro
    ("IC 407", "S 946", "PYO 262", "HDM 480") ; 109 = trains de banlieue (lähijunat : Helsinki, Tampere, Lahti,
    Kouvola), désignés par une lettre ("R", "Z", "A")
  - trips.txt : trip_short_name = "IC 407" ; banlieue "E (HL 8192)"
  - stops.txt : gare = code court ("HKI" = Helsinki, location_type 1), voies "HKI_1" rattachées par
    parent_station ; stop_times référence les voies

Ce que fait le script :
  ✓ grandes lignes et trains régionaux seuls (route_type 102) : pas de trains de banlieue (comme la France : TER
    oui, RER non)
  ✓ type du train dans route_desc ("VR Pendolino", "VR InterCity", "VR Yöjuna", "VR Taajamajuna")
  ✓ arrêts ramenés à leur gare (stop_id = code de la gare) ; Haaparanta pohjoinen sous son nom suédois
  ✓ trajets sans aucun jour de circulation à partir d'hier écartés
  ✓ shapes.txt et translations.txt non repris

Usage :
    python FINLAND/ingest_fi_gtfs.py
    python FINLAND/ingest_fi_gtfs.py --input gtfs-passenger-stops.zip   (fichier déjà téléchargé)
"""
import argparse
import io
import logging
import os
import sys
import zipfile
from datetime import date, timedelta

import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from ingest_de_gtfs import download  # noqa: E402

OUTPUT_ZIP = os.path.join(BASE_DIR, "fi_gtfs.zip")
GTFS_URL = "https://rata.digitraffic.fi/api/v1/trains/gtfs-passenger-stops.zip"

RAIL_ROUTE_TYPES = {"102"}  # 109 : trains de banlieue, écartés
CATEGORIES = {"S": "VR Pendolino", "IC": "VR InterCity", "PYO": "VR Yöjuna", "HDM": "VR Taajamajuna",
              "H": "VR Taajamajuna"}
# gares hors de Finlande : nom local (le flux les nomme en finnois)
LOCAL_NAMES = {"HPA": "Haparanda"}


def read(z: zipfile.ZipFile, name: str) -> pd.DataFrame:
    return pd.read_csv(z.open(name), dtype=str, keep_default_na=False, encoding="utf-8-sig")


def running_services(cal: pd.DataFrame, cd: pd.DataFrame, since: str) -> set:
    """service_id ayant au moins un jour de circulation à partir de since (AAAAMMJJ)."""
    out = set(cal.loc[cal["end_date"] >= since, "service_id"]) if "end_date" in cal else set()
    if "date" in cd:
        out |= set(cd.loc[(cd["exception_type"] == "1") & (cd["date"] >= since), "service_id"])
    return out


def build(src: str, dst: str, since: str | None = None) -> dict:
    stats = {}
    since = since or (date.today() - timedelta(days=1)).strftime("%Y%m%d")
    with zipfile.ZipFile(src) as z:
        names = set(z.namelist())
        agency, routes, stops, trips = (read(z, n) for n in ("agency.txt", "routes.txt", "stops.txt", "trips.txt"))
        cal = read(z, "calendar.txt") if "calendar.txt" in names else pd.DataFrame(columns=["service_id"])
        cd = read(z, "calendar_dates.txt") if "calendar_dates.txt" in names else pd.DataFrame(columns=["service_id"])
        st = read(z, "stop_times.txt")
    stats["lignes_total"] = len(routes)

    # 1. grandes lignes et trains régionaux seuls
    routes = routes[routes["route_type"].isin(RAIL_ROUTE_TYPES)].copy()
    routes["categorie"] = routes["route_short_name"].str.split().str[0].fillna("")
    unknown = sorted(set(routes["categorie"]) - set(CATEGORIES))
    if unknown:
        logging.warning(f"   ⚠️ catégories de train inconnues (type « VR Juna ») : {unknown}")
    routes["route_desc"] = routes["categorie"].map(CATEGORIES).fillna("VR Juna")
    trips = trips[trips["route_id"].isin(set(routes["route_id"]))]
    trips = trips[trips["service_id"].isin(running_services(cal, cd, since))].copy()
    trips = trips.drop(columns=["route_desc"], errors="ignore").merge(routes[["route_id", "route_desc"]],
                                                                      on="route_id", how="left")
    trips["trip_short_name"] = trips["trip_short_name"].str.strip()
    stats["lignes_train"] = len(routes)

    # 2. arrêts ramenés à leur gare ; trajets d'un seul arrêt écartés
    parent = dict(zip(stops["stop_id"], stops["parent_station"]))
    st = st[st["trip_id"].isin(set(trips["trip_id"]))].copy()
    st["stop_id"] = [parent.get(s) or s for s in st["stop_id"]]
    counts = st.groupby("trip_id").size()
    st = st[st["trip_id"].isin(counts[counts >= 2].index)]
    trips = trips[trips["trip_id"].isin(set(st["trip_id"]))]
    if trips.empty:
        raise RuntimeError("aucun train VR en circulation dans le fichier")

    # 3. tables réduites à ce qui sert
    stops = stops[stops["stop_id"].isin(set(st["stop_id"]))].copy()
    stops["location_type"], stops["parent_station"] = "", ""
    stops["stop_name"] = [LOCAL_NAMES.get(i, " ".join(n.split())) for i, n in zip(stops["stop_id"], stops["stop_name"])]
    routes = routes[routes["route_id"].isin(set(trips["route_id"]))]
    services = set(trips["service_id"])
    cal = cal[cal["service_id"].isin(services)]
    cd = cd[cd["service_id"].isin(services)]
    routes = routes[[c for c in ("route_id", "agency_id", "route_short_name", "route_long_name", "route_desc",
                                 "route_type") if c in routes]]
    trips = trips[[c for c in ("route_id", "service_id", "trip_id", "trip_headsign", "trip_short_name",
                               "direction_id", "route_desc") if c in trips]]
    st = st[[c for c in ("trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "pickup_type",
                         "drop_off_type") if c in st]]
    stops = stops[["stop_id", "stop_name", "stop_lat", "stop_lon", "location_type", "parent_station"]]

    tables = {"agency.txt": agency, "routes.txt": routes, "stops.txt": stops, "trips.txt": trips,
              "calendar.txt": cal, "calendar_dates.txt": cd, "stop_times.txt": st}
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
                  "types": trips["route_desc"].value_counts().to_dict()})
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", help="gtfs-passenger-stops.zip déjà téléchargé")
    ap.add_argument("--depuis", help="AAAAMMJJ : garder les trajets qui roulent à partir de ce jour (défaut : hier)")
    args = ap.parse_args()
    print("=" * 60)
    print("🚆 Ingestion GTFS Finlande (VR)")
    print("=" * 60)
    raw = args.input or OUTPUT_ZIP + ".raw"
    try:
        if not args.input:
            # Digitraffic refuse (HTTP 406) toute requête qui n'accepte pas gzip (décembre 2026)
            download(GTFS_URL, raw, {"Accept-Encoding": "gzip"})
        stats = build(raw, OUTPUT_ZIP, args.depuis)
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
        # message visible dans le résumé du workflow (sinon seulement « code 1 » au fond du journal)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::error::Finlande : {type(e).__name__} : {' '.join(str(e).split())[:500]}")
        raise
