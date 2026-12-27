"""
Cars longue distance d'Irlande, d'Estonie, de Norvège, de Suède, de Slovénie, de Tchéquie, de Slovaquie, d'Italie, de
Pologne, de Macédoine du Nord et de Bosnie : un GTFS par compagnie, extrait des GTFS de ces pays. Sans compte ; seule la
Suède utilise la clé TRAFIKLAB_KEY si elle est présente (sinon la copie du même fichier chez Transitous).

Sources :
  - Irlande : National Transport Authority (transportforireland.ie, CC BY 4.0), un GTFS par compagnie. Noms d'arrêts
    complétés par NaPTAN et NPTG, les bases officielles des arrêts et des localités de la NTA (même page) :
    « Dublin (Heuston Station) », comme les cars britanniques.
  - Estonie : lignes interurbaines nationales du registre des transports publics (eu-gtfs.remix.com/kaugliinid.zip)
  - Norvège et Suède : Entur (NLOD), un GTFS par compagnie. FlixBus Norvège n'est pas repris (déjà dans le flux Flix).
  - Slovénie : GTFS national IJPP publié par DUJPP (CC BY-SA 4.0), le même que celui des trains SŽ
  - Suède : GTFS national de Trafiklab (Samtrafiken, CC0)
  - Italie : Cotral (Latium), ARST (Sardaigne) et Région Calabre (IODL 2.0), publiés par eux-mêmes
  - Macédoine du Nord : Galeb ; Bosnie : Livno-Bus ; publiés par les compagnies
  - NON OFFICIEL, Tchéquie : horaires nationaux JDF convertis par le projet Oběhy (CC BY 4.0, © Oběhy, DELFI)
  - NON OFFICIEL, Slovaquie : horaires convertis par transiq.xhyrom.dev, licence non précisée
  - NON OFFICIEL, Pologne : PlusBus, converti par files.girlc.at (CC0)
Écartés : BusOne (Italie, usage commercial soumis à accord écrit), ShowMeBus (Albanie, vendeur de billets concurrent),
Vamus et Autna (Portugal, CC BY-ND : modification interdite).

En Tchéquie, Slovaquie et Italie, un car s'arrête dix fois dans la même ville : un seul arrêt par ville est gardé
(gare routière, sinon le plus desservi), plus les deux bouts de la ligne et les aéroports.

Seuls les cars dont le premier et le dernier arrêt sont à plus de LONG_KM sont gardés : pas de bus urbain ni de
navette. Les quais sont ramenés à leur gare routière quand le flux la donne (parent_station). shapes.txt est gardé :
ce sont les vrais tracés routiers, découpés par traces/build_traces_bus.py --op (OSRM seulement en secours).

Un pays injoignable n'empêche pas les autres : ses compagnies sont signalées et leur GTFS publié est conservé.

Usage :
    python CARS_EUROPE/ingest_cars_europe.py
    python CARS_EUROPE/ingest_cars_europe.py --pays IE,EE
    python CARS_EUROPE/ingest_cars_europe.py --dossier chemin/      (fichiers déjà téléchargés, nommés <cle>.zip)
"""
import argparse
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

import numpy as np
import pandas as pd
import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VILLES = os.path.join(BASE_DIR, "..", "referentiel", "villes.csv")
GTFS_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, os.path.join(GTFS_DIR, "GERMANY"))
from ingest_de_gtfs import download  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

NTA = "https://www.transportforireland.ie/transitData/Data/"
ENTUR = "https://storage.googleapis.com/marduk-production/outbound/gtfs/rb_{}-aggregated-gtfs.zip"
SK_URL = "https://transiq.xhyrom.dev/gtfs/sk/"
# « GTFS Sverige 2 », comme les trains : la clé n'ouvre pas « Sweden 3 » (403), dont les arrêts ont d'autres identifiants
TRAFIKLAB = "https://api.resrobot.se/gtfs/sweden.zip?key="
# fichier source -> (pays, URL)
SOURCES = {
    "ie_be": ("IE", NTA + "GTFS_Bus_Eireann.zip"),
    "ie_air": ("IE", NTA + "GTFS_Aircoach.zip"),
    "ie_city": ("IE", NTA + "GTFS_Citylink.zip"),
    "ie_dc": ("IE", NTA + "GTFS_dublin_coach.zip"),
    "ie_JJ_Kavanagh": ("IE", NTA + "GTFS_JJ_Kavanagh.zip"),
    "ie_Wexford_Bus": ("IE", NTA + "GTFS_Wexford_Bus.zip"),
    "ee": ("EE", "https://eu-gtfs.remix.com/kaugliinid.zip"),
    "no_nwy": ("NO", ENTUR.format("nwy")),
    "no_vyx": ("NO", ENTUR.format("vyx")),
    "no_vyb": ("NO", ENTUR.format("vyb")),
    "si": ("SI", "https://dujpp.si/gtfs/dujpp-ijpp.zip"),
    "se": ("SE", "https://api.transitous.org/gtfs/se_Trafiklab.gtfs.zip"),     # TRAFIKLAB_KEY : voir source_urls
    "it_cotral": ("IT", "http://travel.mob.cotralspa.it:7777/GTFS/GTFS_COTRAL.zip"),
    "it_arst": ("IT", "https://www.arstspa.info/arst-cagliari-it.zip"),
    "it_calabria": ("IT", "https://mobilita.regione.calabria.it/gtfs/otp_gtfs.zip"),
    "mk_galeb": ("MK", "https://galeb.mk/gtfs/galeb-gtfs.zip"),
    "ba_livnobus": ("BA", "https://livnobus.com/gtfs/google-transit"),
    "cz_jdf": ("CZ", "https://motis.obehy.cz/get-feeds/cz-jdf-filtered-gtfs.zip"),
    "sk_presov": ("SK", SK_URL + "sad-presov-sk.zip"),
    "sk_humenne": ("SK", SK_URL + "sad-humenne-as.zip"),
    "sk_zvolen": ("SK", SK_URL + "sad-zvolen-as.zip"),
    "sk_michalovce": ("SK", SK_URL + "arriva-michalovce-as.zip"),
    "pl_plusbus": ("PL", "https://files.girlc.at/gtfs/plusbus.zip"),
}
# opérateur TrainNomad -> (fichier source, début du nom de la compagnie dans agency.txt ; "" = toutes)
COMPAGNIES = {
    "BUS_EIREANN": ("ie_be", "Bus Éireann"),
    "AIRCOACH": ("ie_air", ""),
    "IRISH_CITYLINK": ("ie_city", ""),
    "DUBLIN_COACH": ("ie_dc", ""),
    "JJ_KAVANAGH": ("ie_JJ_Kavanagh", ""),
    "WEXFORD_BUS": ("ie_Wexford_Bus", ""),
    "LUX_EXPRESS": ("ee", "AS Lux Express"),
    "GOBUS": ("ee", "GoBus"),
    "ESTONIAN_LINES": ("ee", "Estonian Lines"),
    "NOR_WAY": ("no_nwy", ""),
    "VY_BUSS": ("no_vyx", ""),
    "VY_BUS4YOU": ("no_vyb", ""),
    "ARRIVA_SI": ("si", "Arriva"),
    "NOMAGO": ("si", "Nomago"),
    "APMS": ("si", "Avtobusni promet Murska Sobota"),
    "Y_BUSS": ("se", "Y-Buss"),
    "MASEXPRESSEN": ("se", "Masexpressen"),
    "BERGKVARA": ("se", "Bergkvara"),
    "VASTERVIK_EXPRESS": ("se", "Västervik Express"),
    "SILVERLINJEN": ("se", "Silverlinjen"),
    "KOMBARDO": ("se", "Kombardo"),
    "HARJEDALINGEN": ("se", "Härjedalingen"),
    "COTRAL": ("it_cotral", ""),
    "ARST_CAR": ("it_arst", ""),
    "CALABRIA_CAR": ("it_calabria", ""),
    "GALEB": ("mk_galeb", ""),
    "LIVNOBUS": ("ba_livnobus", ""),
    "REGIOJET_CAR": ("cz_jdf", "STUDENT AGENCY"),
    "BUSLINE_CZ": ("cz_jdf", "BusLine"),
    "ARRIVA_CZ_CAR": ("cz_jdf", "ARRIVA"),
    "UNITED_BUSES": ("cz_jdf", "UNITED BUSES"),
    "TRADO_BUS": ("cz_jdf", "TRADO-BUS"),
    "SAD_PRESOV": ("sk_presov", ""),
    "SAD_HUMENNE": ("sk_humenne", ""),
    "SAD_ZVOLEN": ("sk_zvolen", ""),
    "ARRIVA_MICHALOVCE": ("sk_michalovce", ""),
    "PLUSBUS": ("pl_plusbus", ""),
}
ONE_PER_TOWN = {"CZ", "SK", "IT"}
SK_SHORT = {" n.": " nad ", " p.": " pod ", "B.Bystrica": "Banská Bystrica", " N.Ves": " Nová Ves",
            "Sl.Kľačany": "Slovenské Kľačany", "Trn.Hora": "Trnavá Hora"}
LONG_KM = 60            # premier -> dernier arrêt à vol d'oiseau
CHUNK = 2_000_000
# zones administratives irlandaises (NPTG) qui sont une ville : leurs arrêts portent le nom de la ville
IE_CITIES = {"822": "Dublin", "823": "Dublin", "824": "Dublin", "825": "Dublin", "846": "Galway", "837": "Cork",
             "840": "Limerick", "844": "Waterford"}


def out_path(op: str) -> str:
    return os.path.join(BASE_DIR, f"{op.lower()}_gtfs.zip")


def clean(df: pd.DataFrame) -> pd.DataFrame:
    df.columns = df.columns.str.strip()
    return df


def read(z: zipfile.ZipFile, name: str) -> pd.DataFrame:
    return clean(pd.read_csv(z.open(name), dtype=str, keep_default_na=False, encoding="utf-8-sig"))


def chunks(z: zipfile.ZipFile, name: str):
    for c in pd.read_csv(z.open(name), dtype=str, keep_default_na=False, encoding="utf-8-sig", chunksize=CHUNK):
        yield clean(c)


def haversine_km(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
    a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * np.arcsin(np.sqrt(a))


# ---------------------------------------------------------------------------
# Irlande : ville devant le nom de l'arrêt
# ---------------------------------------------------------------------------

def text(v) -> str:
    return (v.get("#text") if isinstance(v, dict) else v) or ""


def irish_names(naptan: str, nptg: str) -> dict:
    """Code ATCO -> (nom complet de l'arrêt, ville). Ville = Dublin, Cork, Galway… dans leur zone administrative,
    sinon la localité de l'arrêt."""
    ns = "{http://www.naptan.org.uk/}"
    localities = {}
    for loc in ET.parse(nptg).getroot().iter(f"{ns}NptgLocality"):
        name = loc.findtext(f".//{ns}LocalityName") or ""
        if not name.lower().startswith("test value"):
            # « Lurgan (Galway) » : le comté entre parenthèses distingue les homonymes, il n'est pas dans le nom
            localities[loc.findtext(f"{ns}NptgLocalityCode")] = re.sub(r"\s*\([^)]*\)$|\s+City$", "", name).strip()
    with open(naptan, encoding="utf-8-sig") as f:
        points = json.load(f)["NaPTAN"]["StopPoints"]["StopPoint"]
    return {p["AtcoCode"]: (text(p["Descriptor"].get("CommonName")),
                            IE_CITIES.get(p.get("AdministrativeAreaRef"))
                            or localities.get(p["Place"].get("NptgLocalityRef"), ""))
            for p in points}


def stop_name(name: str, town: str) -> str:
    """« Ville (arrêt) », sauf si le nom commence déjà par la ville (« Dublin Airport Zone 13 »)."""
    name = " ".join(name.split())
    if not town or name.lower().startswith(town.lower()):
        return name
    return f"{town} ({name})"


# ---------------------------------------------------------------------------
# Autres pays : (ville, arrêt) lus dans le nom du flux
# ---------------------------------------------------------------------------

CYRILLIC = dict(zip("абвгдѓежзѕијклљмнњопрстќуфхцчџш",
                    "a b v g d gj e ž z dz i j k l lj m n nj o p r s t kj u f h c č dž š".split()))
STATION = "gare routière"
STREET = re.compile(r"\s+(?=(?:via|viale|piazza|p\.?za|corso|largo|bivio|s\.?p\.?|s\.?s\.?|loc\.?|zona|stazione|"
                    r"autostazione|piazzale|vico|porto|aeroporto|ospedale|scuola|scuole|municipio)\b)", re.I)
AIRPORT = re.compile(r"letišt|letisk|aeroport|fiumicino|ciampino", re.I)
MAIN_STOP = re.compile(r"aut\.\s?(?:nádr|st)|\bAS\b|autobusová stanica|žel\.\s?st|nádraží|autostazione|stazione|"
                       r"capolinea|\bF\.?S\b", re.I)


def latin(s: str) -> str:
    return "".join(CYRILLIC[c] if c in CYRILLIC else CYRILLIC[c.lower()].capitalize() if c.lower() in CYRILLIC else c
                   for c in s)


def title(s: str) -> str:
    """« SAN GAVINO VIA PO » -> « San Gavino Via Po » ; un nom qui a déjà des minuscules n'est pas touché."""
    if s != s.upper():
        return s
    return re.sub(r"[^\W\d_]+", lambda m: m.group().capitalize(), s)


def split_name(name: str, country: str, op_key: str) -> tuple[str, str]:
    """(ville, arrêt) ; ville vide si le nom ne la sépare pas."""
    name = " ".join(name.split())
    if country == "SK":
        for short, full in SK_SHORT.items():
            name = name.replace(short, full)
    if country in ("CZ", "SK", "PL"):
        name = re.sub(r"\s*\[\?\]|,?\s*kier\. .*$", "", name)
        parts = [p.strip() for p in name.split(",") if p.strip()]
        return parts[0], ", ".join(parts[1:])
    if op_key == "it_cotral":       # « RIETI | Via Salaria # f1073 »
        town, _, stop = re.sub(r"\s*#.*$", "", name).partition(" | ")
        return title(town), title(stop)
    if op_key == "it_calabria":     # « Via Nazionale, 30 - Melissa »
        stop, sep, town = name.rpartition(" - ")
        return (title(town), title(stop)) if sep else (title(name), "")
    if op_key == "it_arst":         # « BITTI VIA BRESCIA »
        parts = STREET.split(name, maxsplit=1)
        return title(parts[0]), title(parts[1]) if len(parts) > 1 else ""
    if country in ("MK", "BA"):
        name = latin(name)
        for prefix in ("Avtobuska stanica ", "Autobusni kolodvor "):
            if name.startswith(prefix):
                return name[len(prefix):], STATION
        parts = re.split(r"\s*,\s*|\s*[–-]\s+", name, maxsplit=1)
        return parts[0], parts[1] if len(parts) > 1 else ""
    return "", name


def one_per_town(st: pd.DataFrame, town: dict, label: dict) -> pd.DataFrame:
    """Un arrêt par ville et par car : gare routière, sinon l'arrêt le plus desservi. Les bouts de la ligne et les
    aéroports restent toujours."""
    st = st.reset_index(drop=True)
    served = st["stop_id"].value_counts()
    t = st["stop_id"].map(town)
    score = st["stop_id"].map(served) + 1e6 * st["stop_id"].map(lambda s: bool(MAIN_STOP.search(label[s])))
    end = ~st["trip_id"].duplicated() | ~st["trip_id"].duplicated(keep="last")
    score = score + 1e9 * end
    best = score.groupby([st["trip_id"], t]).transform("max")
    first = ~pd.DataFrame({"r": st["trip_id"], "t": t, "k": score == best}).duplicated()
    airport = st["stop_id"].map(lambda s: bool(AIRPORT.search(label[s])))
    return st[end | airport | ((score == best) & first)]


def place_stops(stops: pd.DataFrame, country: str, key: str) -> tuple:
    """Position factice (-1, -1 dans les fichiers slovaques) : celle des autres arrêts de la commune, sinon le centre
    de la commune (référentiel, nom sans homonyme dans le pays). Rend aussi les arrêts
    ainsi placés, et ceux restés sans position."""
    lat, lon = (pd.to_numeric(stops[c], errors="coerce") for c in ("stop_lat", "stop_lon"))
    ok = lat.between(27, 72) & lon.between(-32, 45)
    if ok.all():
        return stops, set(), set()
    town = pd.Series([split_name(n, country, key)[0] for n in stops["stop_name"]], index=stops.index)
    near = pd.DataFrame({"lat": lat[ok], "lon": lon[ok]}).groupby(town[ok]).median()
    v = pd.read_csv(VILLES, sep=";", dtype=str, keep_default_na=False)
    v = v[(v["pays"] == country) & v["id"].str.startswith("Q")]
    v = v.drop_duplicates("nom_fr", keep=False).set_index("nom_fr")[["lat", "lon"]].apply(pd.to_numeric, errors="coerce")
    v = v[v["lat"].between(27, 72) & v["lon"].between(-32, 45)]
    # un homonyme à l'autre bout du pays n'est pas la commune desservie
    v = v[haversine_km(v["lat"].to_numpy(float), v["lon"].to_numpy(float), lat[ok].median(), lon[ok].median()) <= 100]
    where = pd.concat([near, v[~v.index.isin(near.index)]])
    stops = stops.copy()
    for c, col in (("lat", "stop_lat"), ("lon", "stop_lon")):
        stops.loc[~ok, col] = town[~ok].map(where[c]).map(lambda x: "" if pd.isna(x) else f"{x:.6f}")
    lost = set(stops.loc[~ok & (stops["stop_lat"] == ""), "stop_id"])
    logging.info(f"   {(~ok).sum()} arrêts sans position : {(~ok).sum() - len(lost)} placés dans leur commune, "
                 f"{len(lost)} retirés")
    return stops, set(stops.loc[~ok, "stop_id"]) - lost, lost


def misplaced(st: pd.DataFrame, pos: pd.DataFrame) -> set:
    """Arrêts mal placés (commune homonyme, erreur de la source) : le car y serait à plus de 100 km/h de l'arrêt voisin.
    On retire à chaque tour celui qui est en cause avec le plus d'arrêts différents."""
    t = pd.to_timedelta(st["departure_time"].where(st["departure_time"] != "", st["arrival_time"]), errors="coerce")
    legs = pd.DataFrame({"trip": st["trip_id"].to_numpy(), "s": st["stop_id"].to_numpy(),
                         "min": t.dt.total_seconds().to_numpy() / 60})
    xy, out = pos[~pos.index.duplicated()], set()
    while True:
        a = legs[~legs["s"].isin(out)]
        b = a.shift(-1)
        pairs = pd.DataFrame({"a": a["s"], "b": b["s"], "min": (b["min"] - a["min"]).clip(lower=1)})[a["trip"] == b["trip"]]
        pairs = pairs.groupby(["a", "b"])["min"].max().reset_index()
        p, q = xy.reindex(pairs["a"]).to_numpy(), xy.reindex(pairs["b"]).to_numpy()
        d = haversine_km(p[:, 0], p[:, 1], q[:, 0], q[:, 1])
        bad = pairs[(d > 8) & (d / pairs["min"].to_numpy() * 60 > 100)]
        if not len(bad):
            return out
        out.add(pd.concat([bad["a"], bad["b"]]).value_counts().index[0])


def source_urls(key: str) -> list:
    """Adresses à essayer dans l'ordre : Trafiklab d'abord si la clé est là, sinon ou en cas d'échec sa copie."""
    secret = os.environ.get("TRAFIKLAB_KEY", "").strip()
    return ([TRAFIKLAB + secret] if key == "se" and secret else []) + [SOURCES[key][1]]


def fetch(key: str, dest: str) -> None:
    urls = source_urls(key)
    for i, url in enumerate(urls):
        try:
            # Samtrafiken refuse (HTTP 406) toute requête qui n'accepte pas gzip ; download() la défait
            return download(url, dest, {"Accept-Encoding": "gzip"} if key == "se" else None)
        except (OSError, zipfile.BadZipFile) as e:
            if i == len(urls) - 1:
                raise
            status = getattr(getattr(e, "response", None), "status_code", "")
            logging.warning(f"   {key} : source officielle refusée ({type(e).__name__} {status}), essai de la copie")


# ---------------------------------------------------------------------------
# Un GTFS national ou de compagnie -> un GTFS par opérateur
# ---------------------------------------------------------------------------

def build(src: str, ops: dict, names: dict, key: str = "", country: str = "") -> dict:
    """ops : {opérateur: début du nom de l'agence}. names : noms irlandais (vide ailleurs)."""
    stats = {}
    with zipfile.ZipFile(src) as z:
        files = set(z.namelist())
        agency, routes, stops = read(z, "agency.txt"), read(z, "routes.txt"), read(z, "stops.txt")
        rt = pd.to_numeric(routes["route_type"], errors="coerce").fillna(-1).astype(int)
        routes = routes[(rt == 3) | rt.between(200, 299) | rt.between(700, 799)].copy()
        routes["route_type"] = "3"
        if "agency_id" not in routes.columns:
            routes["agency_id"] = agency["agency_id"].iloc[0] if "agency_id" in agency.columns else ""
        if "agency_id" not in agency.columns:
            agency["agency_id"] = ""
        for c in ("route_short_name", "route_long_name"):
            if c not in routes.columns:
                routes[c] = ""
        if len(agency) == 1:        # agency_id facultatif quand il n'y a qu'une compagnie
            routes["agency_id"] = agency["agency_id"].iloc[0]
        agencies = {op: set(agency.loc[agency["agency_name"].str.startswith(prefix), "agency_id"])
                    for op, prefix in ops.items()}
        routes = routes[routes["agency_id"].isin(set().union(*agencies.values()))]
        trips = read(z, "trips.txt")
        trips = trips[trips["route_id"].isin(set(routes["route_id"]))]
        wanted = set(trips["trip_id"])
        st = pd.concat([c[c["trip_id"].isin(wanted)] for c in chunks(z, "stop_times.txt")])
        cal = {n: read(z, n) for n in ("calendar.txt", "calendar_dates.txt") if n in files}

        # quai -> gare routière
        stops = stops.drop_duplicates("stop_id")
        parent = dict(zip(stops["stop_id"], stops["parent_station"])) if "parent_station" in stops.columns else {}
        known = set(stops["stop_id"])
        st["stop_id"] = [p if (p := parent.get(s, "")) in known else s for s in st["stop_id"]]

        stops, guessed, nowhere = place_stops(stops, country, key)
        st = st[~st["stop_id"].isin(nowhere)]

        st["_seq"] = pd.to_numeric(st["stop_sequence"])
        st = st.sort_values(["trip_id", "_seq"], kind="stable")
        pos = stops.set_index("stop_id")[["stop_lat", "stop_lon"]].apply(pd.to_numeric, errors="coerce").astype(float)
        if guessed:
            wrong = misplaced(st, pos)
            st = st[~st["stop_id"].isin(wrong)]
            logging.info(f"   {len(wrong)} arrêts retirés : position incohérente avec l'horaire")
        ends = st.groupby("trip_id")["stop_id"].agg(["first", "last"])
        a, b = pos.reindex(ends["first"]).to_numpy(), pos.reindex(ends["last"]).to_numpy()
        km = haversine_km(a[:, 0], a[:, 1], b[:, 0], b[:, 1])
        long_trips = set(ends.index[km >= LONG_KM])
        if not long_trips:
            logging.error(f"❌ {', '.join(ops)} : aucun car de plus de {LONG_KM} km dans la source")
            return stats
        trips = trips[trips["trip_id"].isin(long_trips)].copy()
        st = st[st["trip_id"].isin(long_trips)]
        for c in ("pickup_type", "drop_off_type"):
            if c not in st.columns:
                st[c] = ""
        # ni montée ni descente : point de passage, pas un arrêt pour le voyageur
        st = st[~((st["pickup_type"] == "1") & (st["drop_off_type"] == "1"))]

        if "shape_id" not in trips.columns:
            trips["shape_id"] = ""
        shape_ids = set(trips["shape_id"]) - {""}
        shapes = pd.DataFrame(columns=["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"])
        if shape_ids and "shapes.txt" in files:
            shapes = pd.concat([c.loc[c["shape_id"].isin(shape_ids), list(shapes.columns)]
                                for c in chunks(z, "shapes.txt")])
            for c in ("shape_pt_lat", "shape_pt_lon"):
                shapes[c] = pd.to_numeric(shapes[c]).round(5)

    if names:
        stops["stop_name"] = [stop_name(*names[s]) if s in names and names[s][0] else " ".join(n.split())
                              for s, n in zip(stops["stop_id"], stops["stop_name"])]
    else:
        parts = [split_name(n, country, key) for n in stops["stop_name"]]
        stops["stop_name"] = [f"{t} ({s})" if t and s else t or s for t, s in parts]
        if country in ONE_PER_TOWN:
            st = one_per_town(st, {i: t or s for i, (t, s) in zip(stops["stop_id"], parts)},
                              dict(zip(stops["stop_id"], stops["stop_name"])))

    for op, ids in agencies.items():
        r = routes[routes["agency_id"].isin(ids)]
        t = trips[trips["route_id"].isin(set(r["route_id"]))]
        if not len(t):
            logging.error(f"❌ {op} : aucun car de plus de {LONG_KM} km dans la source")
            continue
        r = r[r["route_id"].isin(set(t["route_id"]))]
        s = st[st["trip_id"].isin(set(t["trip_id"]))]
        used, svc = set(s["stop_id"]), set(t["service_id"])
        sh = shapes[shapes["shape_id"].isin(set(t["shape_id"]))]
        if "trip_headsign" not in t.columns:
            t = t.assign(trip_headsign="")
        tables = {
            "agency.txt": agency[agency["agency_id"].isin(set(r["agency_id"]))],
            "routes.txt": r[["route_id", "agency_id", "route_short_name", "route_long_name", "route_type"]],
            "trips.txt": t[["route_id", "service_id", "trip_id", "trip_headsign", "shape_id"]],
            "stop_times.txt": s[["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence",
                                 "pickup_type", "drop_off_type"]],
            "stops.txt": stops.loc[stops["stop_id"].isin(used), ["stop_id", "stop_name", "stop_lat", "stop_lon"]],
            "shapes.txt": sh,
            **{n: df[df["service_id"].isin(svc)] for n, df in cal.items()},
        }
        dst = out_path(op)
        with zipfile.ZipFile(dst + ".part", "w", zipfile.ZIP_DEFLATED, compresslevel=6) as out:
            for name, df in tables.items():
                buf = io.StringIO()
                df.to_csv(buf, index=False)
                out.writestr(name, buf.getvalue())
        os.replace(dst + ".part", dst)
        drawn = t["shape_id"].isin(set(sh["shape_id"])).mean()
        stats[op] = (f"{len(t)} trajets, {len(r)} lignes, {len(used)} arrêts, {drawn:.0%} avec tracé, "
                     f"{os.path.getsize(dst) / 1e6:.2f} Mo")
    return stats


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pays", default="", help="IE,EE,NO,SI,SE,IT,CZ,SK,PL,MK,BA (tous par défaut)")
    ap.add_argument("--dossier", help="fichiers déjà téléchargés : <cle>.zip, naptan_ie.json, nptg_ie.xml")
    args = ap.parse_args()
    pays = {p.strip().upper() for p in args.pays.split(",") if p.strip()}
    keys = [k for k, (p, _) in SOURCES.items() if not pays or p in pays]
    if not keys:
        sys.exit(f"❌ aucun pays dans « {args.pays} » (IE, EE, NO, SI, SE, IT, CZ, SK, PL, MK, BA)")
    tmp = args.dossier or tempfile.mkdtemp()
    stats, failed, names = {}, [], None
    try:
        for key in keys:
            country = SOURCES[key][0]
            ops = {op: prefix for op, (k, prefix) in COMPAGNIES.items() if k == key}
            # jamais un GTFS d'une exécution précédente republié à la place de celui qui manque
            for op in ops:
                if os.path.exists(out_path(op)):
                    os.remove(out_path(op))
            src = os.path.join(tmp, f"{key}.zip")
            try:
                if not args.dossier:
                    fetch(key, src)
                if country == "IE" and names is None:
                    paths = {n: os.path.join(tmp, n) for n in ("naptan_ie.json", "nptg_ie.xml")}
                    if not args.dossier:
                        for n, remote in (("naptan_ie.json", "NaPTAN.json"), ("nptg_ie.xml", "NPTG.xml")):
                            resp = requests.get(NTA + remote, headers={"User-Agent": "Mozilla/5.0"}, timeout=300)
                            resp.raise_for_status()
                            with open(paths[n], "wb") as f:
                                f.write(resp.content)
                    names = irish_names(paths["naptan_ie.json"], paths["nptg_ie.xml"])
                    logging.info(f"   {len(names)} arrêts irlandais (NaPTAN)")
                stats.update(build(src, ops, names if country == "IE" else {}, key, country))
            except (OSError, RuntimeError, KeyError, ValueError, zipfile.BadZipFile, ET.ParseError) as e:
                logging.error(f"❌ {', '.join(ops)} : {type(e).__name__} {e}")
            failed += [op for op in ops if op not in stats]
    finally:
        if not args.dossier:
            shutil.rmtree(tmp, ignore_errors=True)
    for op, v in stats.items():
        logging.info(f"   {op} : {v}")
    if failed:
        logging.warning(f"⚠️ sans GTFS cette fois : {', '.join(failed)}")
    if not stats:
        sys.exit("❌ aucun GTFS produit")
    print("\n✅ GTFS prêts dans CARS_EUROPE/")
    print("➡️  Puis : python referentiel/build_gares_cars_europe.py et python referentiel/fusion.py")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
