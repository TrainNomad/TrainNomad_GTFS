"""
Cars interurbains des régions françaises : un GTFS par région, assemblé depuis les GTFS officiels publiés sur
transport.data.gouv.fr (Licence Ouverte 2.0 ou ODbL selon la région, voir operators.json). Sans compte ni clé.

Seules les lignes utiles à un voyage entre villes sont gardées :
  - pas de circuits scolaires : route_type 712 et 713, noms (collège, RPI...), et lignes qui ne roulent ni le samedi
    ni pendant des vacances (24 décembre - 2 janvier, 10 juillet - 25 août : toujours des vacances, partout)
  - pas de transport à la demande (route_type 715, « TAD », trajets entièrement sur réservation)
  - terminus à plus de LONG_KM l'un de l'autre, ou PORT_KM si le car dessert un port (car pour l'île d'Yeu, Bréhat...)
  - un seul arrêt par commune traversée : celui de la gare, sinon la gare routière, sinon l'arrêt le plus desservi.
    L'arrêt d'un port ou d'un aéroport est gardé en plus. Sans cela, 60 000 arrêts pour toute la France.

Noms d'arrêts « Commune (arrêt) », comme CARS_REGIONAUX : commune trouvée par la Géoplateforme (data.geopf.fr, envoi
groupé), sinon geo.api.gouv.fr, gardée dans communes.csv (lat;lon;insee;commune). shapes.txt est gardé (tracés
routiers officiels), découpé par traces/build_traces_bus.py --op <OP>.

Une région injoignable ou un fichier abîmé n'empêche pas les autres : la région est signalée et son GTFS déjà publié
est conservé. Une région dont il manque un département n'est pas publiée (sinon ses lignes disparaîtraient).

Usage :
    python CARS_REGIONS/ingest_cars_regions.py
    python CARS_REGIONS/ingest_cars_regions.py --op BREIZHGO_CAR,ALEOP_CAR
    python CARS_REGIONS/ingest_cars_regions.py --dossier chemin/      (fichiers déjà téléchargés : <cle>.zip)
"""
import argparse
import csv
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import numpy as np
import pandas as pd
from scipy.spatial import cKDTree

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from ingest_de_gtfs import download  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

R = "https://www.data.gouv.fr/api/1/datasets/r/"
T = "https://transport.data.gouv.fr/resources/"
# opérateur -> {clé du fichier: URL}
SOURCES = {
    "BREIZHGO_CAR": {
        "bre35": R + "69948a62-0bac-4081-8ae0-d71c4d5b751d", "bre22": R + "d09facf8-2bc9-4d8c-ad43-d5cb05f39406",
        "bre29": R + "c407501a-ee0d-425d-b954-42927c0eaffa", "bre56": R + "1b9a895a-1843-4620-bcd4-3bbd08c396c0"},
    "ALEOP_CAR": {"pdl": R + "916752e4-5daa-48bd-8bc1-4dd8d64f1d4a"},
    "NOMAD_CAR": {"nor": T + "82317/download"},
    "REMI_CAR": {"cvl": R + "6c52238c-1c1e-4c5a-922b-8b66c0415a9e"},
    "MOBIGO_CAR": {"bfc": R + "28d3c8bf-97f7-40ed-be9f-00e737f74757"},   # lignes régulières de toute la région
    "LIO_CAR": {"occ": R + "d747fe79-2915-4cdd-8cc5-51a810baaca5"},
    "FLUO_CAR": {"ges": T + "83635/download"},
    "ZOU_PROXIMITE": {"pac": R + "9c8116cb-2f1a-4045-b149-c5bf6cae6bef"},
    "ARA_CAR": {
        "ara01": R + "723f0cc2-476a-464c-a40e-bf8686f7bd8d", "ara03": R + "edf15063-dbbb-4543-a39d-60a39a418ee3",
        "ara07": R + "4e69fff6-6ae5-4ac0-9fa4-9c24ac92f291", "ara15": R + "2053f06d-439c-43fe-87fb-528179a8502e",
        "ara26": R + "fda59af2-0eb3-4a8a-8e59-593f768f836a", "ara38": R + "40ee9d6c-3bb9-409e-b670-986212de63f2",
        "ara38t": T + "82729/download",     # Transaltitude : stations de ski de l'Isère, l'hiver
        "ara42": R + "d22ab458-e6b4-4334-96dc-18590a3d9e5d", "ara43": R + "6dc48e22-edc4-478d-896d-7fdd02bbcda9",
        "ara63": R + "fff9c08f-6172-4c94-b46e-c0144ae0bd10", "ara73t": R + "3f74ea07-5385-467c-be4c-74bca2404333",
        "ara73": R + "4b74f1b9-fcc0-4e59-bf48-7ed4102e5222", "ara74": R + "71926816-92f8-4620-8b8f-e1804f645e26"},
    "NAQ_CAR": {
        "naq16": R + "7eb95c82-711e-455c-86b1-ecf138697ebe", "naq17": R + "161ac8dd-bdd4-40dd-bce7-d9edef4af632",
        "naq19": R + "2b76718b-2ab0-4f95-8528-cce4bb6af4fe", "naq23": R + "b3f2f823-fe55-4265-9efe-605d8156dea2",
        "naq24": R + "f7590323-d782-40ed-a6b2-67e37930f6cd", "naq33": R + "ba4be162-cc7f-4c7c-9d96-376a225e9045",
        "naq40": R + "476fec18-c51f-41e6-9d15-0030174389c3", "naq47": R + "bbf7ffef-9706-42e8-a3c8-7113168621d7",
        "naq64": R + "44806d1e-0798-40e6-8e7e-21d0ddfe81d2", "naq79": R + "73b1b1ee-2b81-445f-8930-b95a2b28a81b",
        "naq86": R + "a70fab11-9ac9-481e-91c8-925e805741ba", "naq87": R + "8d1cc7f8-2b29-4844-b98c-4a5b35075d57"},
    "HDF_CAR": {
        "hdf59a": R + "58babea3-fc7a-4e2d-be16-69936f10e81c", "hdf59b": R + "293d12e7-7db8-42d8-bbb4-543aad13fc7e",
        "hdf59c": R + "1e2937e3-d495-44bc-aec0-bd5da085e3a4", "hdf59d": R + "bb4ce18c-af05-4a8c-b7ae-f9c53bdb3fae",
        "hdf60a": R + "ae3f2c20-ddf9-4469-a953-ebb56e273d3f", "hdf60b": R + "5338146c-d7d5-44fe-aa17-df21e170b7d5",
        "hdf60c": R + "c50a9ec8-98dc-40ee-a842-555738197957", "hdf60d": R + "67129a71-49d0-467d-b388-4672ab1d5593",
        "hdf62": R + "3e744287-1221-47fd-96e0-fa154e79c4f8", "hdf80": R + "429d30fb-ba6e-4e90-ad82-6d589a98cbfd",
        "hdf02": R + "4258bcab-8da4-42fe-a811-0135d7476e85"},
    "GUINGAMP_PAIMPOL": {"gpm": T + "72361/download"},     # Paimpol - embarcadère de Bréhat
    "CORSE_CAR": {"cor": "https://static.data.gouv.fr/resources/gtfs-transport-via-strada/20260707-125009/via-strada.zip"},
}
LONG_KM = 15.0
PORT_KM = 5.0
NEAR_STATION_KM = 0.4
NEAR_PORT_KM = 0.6
SCHOOL = re.compile(r"scolaire|\bsco\b|coll[eè]ges?\b|\bclg\b|lyc[ée]es?\b|\brpi\b|[ée]coles?\b|[ée]tablissements?\b", re.I)
ON_DEMAND = re.compile(r"\btad\b|[àa] la demande|_TAD", re.I)
HUB = re.compile(r"gare routi[eè]re|\bgares?\b|p[oô]le d.?[ée]change|\bpem\b|sncf|halte routi[eè]re", re.I)
NOT_HUB = re.compile(r"ancienne gare|rue de la gare|avenue de la gare|place de la gare|route de la gare", re.I)
AIRPORT = re.compile(r"a[ée]roport|airport", re.I)
ARRONDISSEMENTS = {"75": ("75056", "Paris"), "132": ("13055", "Marseille"), "6938": ("69123", "Lyon")}
COMMUNES_CSV = os.path.join(BASE_DIR, "communes.csv")
BULK_URL = "https://data.geopf.fr/geocodage/reverse/csv/"
POINT_URL = "https://geo.api.gouv.fr/communes?lat={lat}&lon={lon}&fields=nom,code&format=json"
SHAPE_STEP_KM = 0.03    # un point de tracé tous les 30 m suffit (tracé simplifié ensuite par build_traces_bus.py)


def out_path(op: str) -> str:
    return os.path.join(BASE_DIR, f"{op.lower()}_gtfs.zip")


def km(lat1, lon1, lat2, lon2):
    return np.hypot((lat2 - lat1) * 111.2, (lon2 - lon1) * 111.2 * np.cos(np.radians((lat1 + lat2) / 2)))


def fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", re.sub(r"\bsaint(e?)\b", r"st\1", s)).strip()


# ---------------------------------------------------------------------------
# Communes
# ---------------------------------------------------------------------------

def curl(*args) -> bytes:
    """curl plutôt que requests : l'antivirus qui intercepte le SSL en local bloque Python."""
    return subprocess.run(["curl", "-sSf", "--retry", "3", "-m", "120", "-A", "TrainNomad-pipeline", *args],
                          capture_output=True, check=True).stdout


class Communes:
    """Commune (code INSEE, nom) d'un point, gardée dans communes.csv d'une fois sur l'autre."""

    def __init__(self):
        self.cache = {}
        if os.path.exists(COMMUNES_CSV):
            with open(COMMUNES_CSV, encoding="utf-8", newline="") as f:
                self.cache = {(r["lat"], r["lon"]): (r["insee"], r["commune"]) for r in csv.DictReader(f, delimiter=";")}

    @staticmethod
    def key(lat, lon):
        return f"{float(lat):.4f}", f"{float(lon):.4f}"

    def load(self, points):
        todo = sorted({self.key(*p) for p in points} - set(self.cache))
        if not todo:
            return
        logging.info(f"   {len(todo)} points à situer dans leur commune")
        for i in range(0, len(todo), 5000):
            part = todo[i:i + 5000]
            with tempfile.TemporaryDirectory() as d:
                src = os.path.join(d, "points.csv")
                with open(src, "w", encoding="utf-8", newline="") as f:
                    csv.writer(f).writerows([("lat", "lon"), *part])
                try:
                    out = curl("-F", f"data=@{src}", "-F", "result_columns=result_citycode",
                               "-F", "result_columns=result_city", BULK_URL).decode("utf-8-sig")
                except (subprocess.CalledProcessError, OSError) as e:
                    logging.warning(f"   géocodage groupé indisponible : {e}")
                    continue
            for r in csv.DictReader(io.StringIO(out)):
                if r["result_citycode"]:
                    self.cache[(r["lat"], r["lon"])] = self.whole_city(r["result_citycode"], r["result_city"])
        # campagne sans adresse proche : un point à la fois
        alone = [p for p in todo if p not in self.cache]
        if alone:
            logging.info(f"   {len(alone)} points sans adresse proche, un par un")

        def one(p):
            try:
                return p, json.loads(curl(POINT_URL.format(lat=p[0], lon=p[1])))
            except (subprocess.CalledProcessError, OSError, ValueError):
                return p, None  # redemandé au prochain passage
        with ThreadPoolExecutor(6) as pool:   # limite de geo.api.gouv.fr : 50 appels par seconde
            for p, data in pool.map(one, alone):
                if data is not None:
                    self.cache[p] = self.whole_city(data[0]["code"], data[0]["nom"]) if data else ("", "")
        self.save()

    @staticmethod
    def whole_city(insee: str, name: str) -> tuple:
        for prefix, city in ARRONDISSEMENTS.items():
            if insee.startswith(prefix):
                return city
        return insee, name

    def get(self, lat, lon) -> tuple:
        return self.cache.get(self.key(lat, lon), ("", ""))

    def save(self):
        with open(COMMUNES_CSV, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(["lat", "lon", "insee", "commune"])
            w.writerows([*k, *v] for k, v in sorted(self.cache.items()))


# ---------------------------------------------------------------------------
# Noms
# ---------------------------------------------------------------------------

SMALL = {"de", "du", "des", "la", "le", "les", "et", "en", "sur", "sous", "aux", "au", "a", "l", "d", "lès", "les"}
KEPT_UPPER = {"SNCF", "ZA", "ZI", "ZAC", "PEM", "TGV", "RN", "RD", "II", "III", "IV", "XIII", "CHU"}


def readable(name: str) -> str:
    """« GARE ROUTIERE » -> « Gare Routiere » ; un nom déjà en minuscules est laissé tel quel."""
    name = " ".join(str(name).replace("_", " ").split())
    if any(c.islower() for c in name):
        return name

    def word(m):
        w = m.group(0)
        return w if w in KEPT_UPPER else w.lower() if w.lower() in SMALL and m.start() else w.capitalize()
    return re.sub(r"[^\W\d_]+", word, name)


def stop_name(name: str, commune: str) -> str:
    """« Gare Routière » à Gap -> « Gap (Gare Routière) » ; « GAP - Gare Routière » -> « Gap (Gare Routière) »."""
    name = readable(name)
    if not commune:
        return name
    fn, fc = fold(name), fold(commune)
    if fn == fc:
        return commune
    if fn.startswith(fc + " "):
        rest = re.sub(r"^[\W_]+", "", " ".join(name.split()))
        n = len(fc.split())
        words = re.findall(r"[\w]+|[^\w]+", rest)
        seen, i = 0, 0
        while i < len(words) and seen < n:
            seen += len(fold(words[i]).split())
            i += 1
        rest = "".join(words[i:]).strip(" -–—_,;:/.()'’")
        return f"{commune} ({rest})" if rest else commune
    return f"{commune} ({name})"


# ---------------------------------------------------------------------------
# Lecture d'un GTFS
# ---------------------------------------------------------------------------

def read(z: zipfile.ZipFile, name: str, **kw) -> pd.DataFrame:
    df = pd.read_csv(z.open(name), dtype=str, keep_default_na=False, encoding="utf-8-sig", **kw)
    df.columns = df.columns.str.strip()
    return df


def service_days(cal: dict) -> dict:
    """{service_id: jours de circulation}"""
    days = {}
    c = cal.get("calendar.txt")
    names = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    if c is not None:
        for r in c.to_dict("records"):
            s = days.setdefault(r["service_id"], set())
            on = [r[n].strip() == "1" for n in names]
            d, end = parse_day(r["start_date"]), parse_day(r["end_date"])
            while any(on) and d <= end:
                if on[d.weekday()]:
                    s.add(d)
                d += timedelta(days=1)
    c = cal.get("calendar_dates.txt")
    if c is not None:
        for sid, d, x in zip(c["service_id"], c["date"], c["exception_type"]):
            s = days.setdefault(sid, set())
            s.add(parse_day(d)) if x.strip() == "1" else s.discard(parse_day(d))
    return days


def parse_day(s: str) -> date:
    s = s.strip()
    return date(int(s[:4]), int(s[4:6]), int(s[6:8]))


def not_school_only(d: date) -> bool:
    return d.weekday() == 5 or (d.month, d.day) >= (12, 24) or (d.month, d.day) <= (1, 2) \
        or (7, 10) <= (d.month, d.day) <= (8, 25)


def load_feed(key: str, path: str) -> dict:
    """Lignes régulières d'un fichier, identifiants préfixés par la clé du fichier."""
    with zipfile.ZipFile(path) as z:
        bad = z.testzip()
        if bad:
            raise zipfile.BadZipFile(f"{key} : {bad} abîmé")
        files = set(z.namelist())
        agency, routes, stops = read(z, "agency.txt"), read(z, "routes.txt"), read(z, "stops.txt")
        trips, st = read(z, "trips.txt"), read(z, "stop_times.txt")
        cal = {n: read(z, n) for n in ("calendar.txt", "calendar_dates.txt") if n in files}
        shapes = read(z, "shapes.txt") if "shapes.txt" in files else pd.DataFrame(
            columns=["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"])
    n0 = len(routes)
    if "agency_id" not in routes.columns:
        routes["agency_id"] = agency["agency_id"].iloc[0] if "agency_id" in agency.columns else ""
    for c in ("route_short_name", "route_long_name"):
        if c not in routes.columns:
            routes[c] = ""
    rt = pd.to_numeric(routes["route_type"], errors="coerce").fillna(-1).astype(int)
    label = routes["route_short_name"] + " " + routes["route_long_name"]
    routes = routes[((rt == 3) | rt.between(200, 299) | rt.isin([700, 701, 702, 703, 704]))
                    & ~label.str.contains(SCHOOL) & ~label.str.contains(ON_DEMAND)]
    trips = trips[trips["route_id"].isin(set(routes["route_id"]))]
    days = service_days(cal)
    useful = {s for s, d in days.items() if any(not_school_only(x) for x in d)}
    running = {s for s, d in days.items() if d}
    trips = trips[trips["service_id"].isin(running)]
    good = set(trips.loc[trips["service_id"].isin(useful), "route_id"])
    trips = trips[trips["route_id"].isin(good)].copy()
    st = st[st["trip_id"].isin(set(trips["trip_id"]))].copy()

    for c in ("pickup_type", "drop_off_type"):
        if c not in st.columns:
            st[c] = ""
    # trajet entièrement sur réservation (2 = appeler) : transport à la demande
    asked = st.assign(a=st["pickup_type"].eq("2")).groupby("trip_id")["a"].mean()
    trips = trips[~trips["trip_id"].isin(set(asked.index[asked > 0.9]))].copy()
    st = st[st["trip_id"].isin(set(trips["trip_id"])) & ~(st["pickup_type"].eq("1") & st["drop_off_type"].eq("1"))
            & (st["departure_time"].ne("") | st["arrival_time"].ne(""))].copy()
    st["arrival_time"] = st["arrival_time"].where(st["arrival_time"].ne(""), st["departure_time"])
    st["departure_time"] = st["departure_time"].where(st["departure_time"].ne(""), st["arrival_time"])

    if "shape_id" not in trips.columns:
        trips["shape_id"] = ""
    if "trip_headsign" not in trips.columns:
        trips["trip_headsign"] = ""
    stops = stops[stops["stop_id"].isin(set(st["stop_id"]))].drop_duplicates("stop_id").copy()
    shapes = shapes[shapes["shape_id"].isin(set(trips["shape_id"]) - {""})].copy()
    p = key + ":"
    for df, cols in ((routes, ["route_id"]), (trips, ["route_id", "service_id", "trip_id"]), (st, ["trip_id", "stop_id"]),
                     (stops, ["stop_id"]), (shapes, ["shape_id"]), *((c, ["service_id"]) for c in cal.values())):
        for c in cols:
            df[c] = p + df[c]
    trips["shape_id"] = [p + s if s else "" for s in trips["shape_id"]]
    logging.info(f"   {key} : {len(good)} lignes gardées sur {n0}, {len(trips)} trajets, {len(stops)} arrêts")
    return {"routes": routes[routes["route_id"].isin(set(trips["route_id"]))], "trips": trips, "st": st, "stops": stops,
            "shapes": shapes, **cal}


# ---------------------------------------------------------------------------
# Un arrêt par commune
# ---------------------------------------------------------------------------

def rail_and_ports():
    g = pd.read_csv(os.path.join(GTFS_DIR, "referentiel", "gares.csv"), sep=";", dtype=str, keep_default_na=False,
                    usecols=["type", "lat", "lon", "pays"])
    g = g[g["pays"].isin(["FR", "MC", ""]) & g["lat"].ne("")]
    out = {}
    for t in ("gare", "port"):
        xy = g.loc[g["type"] == t, ["lat", "lon"]].astype(float).to_numpy()
        out[t] = cKDTree(np.c_[xy[:, 0] * 111.2, xy[:, 1] * 111.2 * np.cos(np.radians(46.5))]) if len(xy) else None
    return out


def near(tree, lat, lon, limit):
    if tree is None:
        return np.zeros(len(lat), bool)
    d, _ = tree.query(np.c_[lat * 111.2, lon * 111.2 * np.cos(np.radians(46.5))])
    return d <= limit


def build(op: str, feeds: list[dict], communes: Communes, places: dict) -> str:
    routes, trips, st, stops, shapes = (pd.concat([f[k] for f in feeds], ignore_index=True)
                                        for k in ("routes", "trips", "st", "stops", "shapes"))
    cal = {n: pd.concat([f[n] for f in feeds if n in f], ignore_index=True)
           for n in ("calendar.txt", "calendar_dates.txt") if any(n in f for f in feeds)}
    stops["lat"], stops["lon"] = (pd.to_numeric(stops[c], errors="coerce") for c in ("stop_lat", "stop_lon"))
    stops = stops[stops["lat"].between(41, 52) & stops["lon"].between(-6, 10.5)].reset_index(drop=True)
    st = st[st["stop_id"].isin(set(stops["stop_id"]))].copy()
    communes.load(zip(stops["lat"], stops["lon"]))
    situ = [communes.get(a, b) for a, b in zip(stops["lat"], stops["lon"])]
    stops["insee"] = [c[0] or f"?{s}" for c, s in zip(situ, stops["stop_id"])]
    stops["stop_name"] = [stop_name(n, c[1]) for n, c in zip(stops["stop_name"], situ)]
    lat, lon = stops["lat"].to_numpy(), stops["lon"].to_numpy()
    hub = stops["stop_name"].str.contains(HUB) & ~stops["stop_name"].str.contains(NOT_HUB)
    stops["port"] = near(places["port"], lat, lon, NEAR_PORT_KM)
    airport = stops["stop_name"].str.contains(AIRPORT)
    # deux arrêts gardés au plus par commune : le principal, et celui du port ou de l'aéroport
    stops["groupe"] = np.where(stops["port"], 1, np.where(airport, 2, 0))
    stops["rang"] = near(places["gare"], lat, lon, NEAR_STATION_KM) * 2.0 + hub * 1.0
    served = st["stop_id"].value_counts()
    stops["passages"] = stops["stop_id"].map(served).fillna(0)

    st["_seq"] = pd.to_numeric(st["stop_sequence"])
    st = st.sort_values(["trip_id", "_seq"], kind="stable").merge(
        stops[["stop_id", "insee", "groupe", "rang", "passages", "lat", "lon", "port"]], on="stop_id")
    st = st.sort_values(["trip_id", "_seq"], kind="stable").reset_index(drop=True)
    # suite d'arrêts dans la même commune -> le meilleur
    new_run = (st["trip_id"] != st["trip_id"].shift()) | (st["insee"] != st["insee"].shift())
    st["run"] = new_run.cumsum()
    best = st.sort_values(["run", "groupe", "rang", "passages"], ascending=[True, True, False, False], kind="stable") \
        .drop_duplicates(["run", "groupe"])
    st = best.sort_values(["trip_id", "_seq"], kind="stable")
    g = st.groupby("trip_id", sort=False)
    ends = g.agg(la=("lat", "first"), lo=("lon", "first"), lb=("lat", "last"), lp=("lon", "last"), port=("port", "any"),
                 n=("stop_id", "size"))
    d = km(ends["la"], ends["lo"], ends["lb"], ends["lp"])
    ok = set(ends.index[(ends["n"] >= 2) & ((d >= LONG_KM) | (ends["port"] & (d >= PORT_KM)))])
    st = st[st["trip_id"].isin(ok)]
    trips = trips[trips["trip_id"].isin(ok)]
    # même car publié deux fois (deux départements, renfort) : mêmes arrêts, mêmes heures, mêmes jours
    sig = st.assign(s=st["insee"] + "@" + st["departure_time"]).groupby("trip_id")["s"].agg("|".join)
    trips = trips.assign(_s=trips["trip_id"].map(sig)).drop_duplicates(["_s", "service_id"])
    st = st[st["trip_id"].isin(set(trips["trip_id"]))]
    if not len(trips):
        raise RuntimeError(f"{op} : aucun trajet gardé")

    routes = routes[routes["route_id"].isin(set(trips["route_id"]))].copy()
    routes["agency_id"], routes["route_type"] = op, "3"
    used, svc = set(st["stop_id"]), set(trips["service_id"])
    shapes = shapes[shapes["shape_id"].isin(set(trips["shape_id"]))].copy()
    if len(shapes):
        for c in ("shape_pt_lat", "shape_pt_lon"):
            shapes[c] = pd.to_numeric(shapes[c]).round(5)
        shapes["_q"] = pd.to_numeric(shapes["shape_pt_sequence"])
        shapes = shapes.sort_values(["shape_id", "_q"], kind="stable")
        same = shapes["shape_id"] == shapes["shape_id"].shift()
        step = km(shapes["shape_pt_lat"].shift(), shapes["shape_pt_lon"].shift(), shapes["shape_pt_lat"],
                  shapes["shape_pt_lon"]).where(same, 0).fillna(0)
        cell = (step.groupby(shapes["shape_id"]).cumsum() / SHAPE_STEP_KM).astype(int)
        last = shapes["shape_id"] != shapes["shape_id"].shift(-1)
        shapes = shapes[~((cell == cell.shift()) & same) | last]
    tables = {
        "agency.txt": pd.DataFrame([{"agency_id": op, "agency_name": op, "agency_url": "https://transport.data.gouv.fr",
                                     "agency_timezone": "Europe/Paris"}]),
        "routes.txt": routes[["route_id", "agency_id", "route_short_name", "route_long_name", "route_type"]],
        "trips.txt": trips[["route_id", "service_id", "trip_id", "trip_headsign", "shape_id"]],
        "stop_times.txt": st[["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "pickup_type",
                              "drop_off_type"]],
        "stops.txt": stops.loc[stops["stop_id"].isin(used), ["stop_id", "stop_name", "stop_lat", "stop_lon"]],
        "shapes.txt": shapes[["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"]],
        **{n: df[df["service_id"].isin(svc)] for n, df in cal.items()},
    }
    dst = out_path(op)
    with zipfile.ZipFile(dst + ".part", "w", zipfile.ZIP_DEFLATED, compresslevel=6) as out:
        for name, df in tables.items():
            out.writestr(name, df.to_csv(index=False))
    os.replace(dst + ".part", dst)
    return (f"{len(trips)} trajets, {len(routes)} lignes, {len(used)} arrêts, "
            f"{trips['shape_id'].isin(set(shapes['shape_id'])).mean():.0%} avec tracé, {os.path.getsize(dst) / 1e6:.2f} Mo")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--op", default="", help="régions à traiter (toutes par défaut)")
    ap.add_argument("--dossier", help="fichiers déjà téléchargés : <cle>.zip")
    args = ap.parse_args()
    wanted = [o.strip().upper() for o in args.op.split(",") if o.strip()] or list(SOURCES)
    unknown = [o for o in wanted if o not in SOURCES]
    if unknown:
        sys.exit(f"❌ inconnu : {', '.join(unknown)}")
    communes, places = Communes(), rail_and_ports()
    stats, failed = {}, []
    for op in wanted:
        logging.info(f"🚌 {op}")
        # jamais un GTFS d'une exécution précédente republié à la place de celui qui manque
        if os.path.exists(out_path(op)):
            os.remove(out_path(op))
        tmp = args.dossier or tempfile.mkdtemp()
        try:
            feeds = []
            for key, url in SOURCES[op].items():
                path = os.path.join(tmp, f"{key}.zip")
                if not args.dossier:
                    download(url, path)
                feeds.append(load_feed(key, path))
            stats[op] = build(op, feeds, communes, places)
        except Exception as e:  # noqa: BLE001 : une région en panne n'arrête pas les autres
            logging.error(f"❌ {op} : {type(e).__name__} {e}")
            failed.append(op)
        finally:
            if not args.dossier:
                shutil.rmtree(tmp, ignore_errors=True)
    for op, v in stats.items():
        logging.info(f"   {op} : {v}")
    if failed:
        logging.warning(f"⚠️ sans GTFS cette fois : {', '.join(failed)}")
    if not stats:
        sys.exit("❌ aucun GTFS produit")
    print("\n✅ GTFS prêts dans CARS_REGIONS/")
    print("➡️  Puis : python referentiel/build_gares_cars_regions.py et python referentiel/fusion.py")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
