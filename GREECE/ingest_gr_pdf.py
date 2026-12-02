"""
Construit le GTFS d'Hellenic Train (Grèce) à partir des fiches horaires PDF officielles publiées sur
hellenictrain.gr. La Grèce ne publie aucun GTFS officiel (ni Hellenic Train, ni nap.gov.gr, ni data.gov.gr).

Source : les pages « réseau » du site d'Hellenic Train (une fiche PDF par ligne, liens relevés à chaque passage,
leurs adresses changeant à chaque nouvelle fiche) :
  - Athènes - Thessalonique (IC), réseau du nord, du centre et du sud, Katakolo - Pyrgos - Olympie, crémaillère
    Diakopto - Kalavryta
  - pas la banlieue (Proastiakos d'Athènes, de Thessalonique et de Patras), comme pour la France

Lecture des fiches : chaque fiche est un tableau (une colonne par train, une ligne par gare, souvent deux
tableaux côte à côte ou l'un sous l'autre pour l'aller et le retour). Le texte est lu avec sa position :
  - ligne « Αριθμός Δρομολογίου » (numéro du train) : les numéros donnent les colonnes ; sans elle (Larissa -
    Thessalonique), les colonnes sont déduites de la position des heures et le train n'a pas de numéro
  - libellé de gare « Grec/Latin » (« Λάρισα/Larissa ») : le nom latin est gardé ; une heure appartient à la
    gare dont la case la contient (cases hautes : heure centrée, libellé en haut)
  - « ... » ou « … » : le train ne s'arrête pas ; case vide : il ne passe pas
  - numéro « Cxxx » : car de remplacement (icône de bus sur la fiche), route_type 3
  - note « ... ΔΕΝ ΚΥΚΛΟΦΟΡΟΥΝ ΣΑΒΒΑΤΟ ΚΥΡΙΑΚΕΣ & ΑΡΓΙΕΣ » : ces numéros ne circulent que du lundi au vendredi
    (jours fériés grecs non retirés) ; les autres tous les jours
Une fiche sans texte (image : Athènes - Thessalonique) est lue dans GREECE/manuel/<nom de la fiche>.csv,
transcrit à la main (numero,ordre,gare,heure). L'empreinte de la fiche transcrite y est notée : si la fiche
change, le script prévient qu'il faut la retranscrire et garde l'ancienne transcription.

Gares : GREECE/gares.csv (nom latin de la fiche -> identifiant, position), tiré d'OpenStreetMap et complété à la
main. Une gare absente de gares.csv arrête le script (liste des noms à ajouter).

Calendrier : les fiches ne donnent pas de date de fin ; le GTFS est valable d'hier à J+120 (build_network.py
prolonge ensuite comme pour les autres flux).

Usage :
    python GREECE/ingest_gr_pdf.py
    python GREECE/ingest_gr_pdf.py --pdf-dir dossier/      (fiches déjà téléchargées, sans accès au site)
    python GREECE/ingest_gr_pdf.py --verifier              (affiche les trains lus, sans écrire le GTFS)
"""
import argparse
import atexit
import csv
import glob
import hashlib
import io
import logging
import os
import re
import shutil
import sys
import tempfile
import unicodedata
import zipfile
from collections import defaultdict
from datetime import date, timedelta

import pandas as pd
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_ZIP = os.path.join(BASE_DIR, "gr_gtfs.zip")
GARES_CSV = os.path.join(BASE_DIR, "gares.csv")
MANUEL_DIR = os.path.join(BASE_DIR, "manuel")

SITE = "https://www.hellenictrain.gr"
PAGES = ["/en/athens-thessaloniki/", "/en/northern-greece-network/", "/en/central-greece-rail-network/",
         "/en/southern-greece-rail-network/",
         "/en/katakolo-archaia-olympia/",        # Katakolo - Pyrgos - Olympie (ligne isolée du reste du réseau)
         "/en/diakopto-kalavryta-rack-railway/"]  # crémaillère Diakopto - Kalavryta (correspondance à Diakopto)
# pas le train du Pélion (/en/the-pelion-train/) : train touristique à vapeur, saisonnier
EXCLUS = re.compile(r"proastiak|sindos|aerodromio|peiraias", re.I)  # banlieue : pas dans TrainNomad
HEADERS = {"User-Agent": "Mozilla/5.0 (TrainNomad)", "Accept-Encoding": "identity"}
VALIDITE_JOURS = 120

TIME = re.compile(r"^(\d{1,2})[:.](\d{2})$")  # « 10:40 » ou « 10.40 » (Florina)
PASS = {"...", "…", "..", "-", "—"}
GREEK = re.compile(r"[Ͱ-Ͽἀ-῿]")
LATIN = re.compile(r"[A-Za-z]")
SEMAINE_SEULE = re.compile(r"ΔΕΝ\s+ΚΥΚΛΟΦΟΡ\w*\s+ΣΑΒΒΑΤ", re.I)


# ---------------------------------------------------------------------------
# Téléchargement des fiches
# ---------------------------------------------------------------------------

def liens_fiches() -> list[str]:
    urls = []
    for page in PAGES:
        r = requests.get(SITE + page, headers=HEADERS, timeout=60)
        r.raise_for_status()
        for u in re.findall(r"https?://[^\"' ]+?\.pdf", r.text):
            if u not in urls and not EXCLUS.search(u):
                urls.append(u)
    if not urls:
        raise RuntimeError("aucune fiche horaire trouvée sur hellenictrain.gr (pages déplacées ?)")
    return urls


def telecharger(urls: list[str], dossier: str) -> list[str]:
    os.makedirs(dossier, exist_ok=True)
    out = []
    for u in urls:
        dst = os.path.join(dossier, os.path.basename(u))
        r = requests.get(u, headers=HEADERS, timeout=120)
        r.raise_for_status()
        if not r.content.startswith(b"%PDF"):
            raise RuntimeError(f"{u} : réponse qui n'est pas un PDF ({r.headers.get('Content-Type')})")
        with open(dst, "wb") as f:
            f.write(r.content)
        out.append(dst)
    logging.info(f"   {len(out)} fiches téléchargées")
    return out


# ---------------------------------------------------------------------------
# Lecture d'une fiche
# ---------------------------------------------------------------------------

def nom_latin(label: str) -> str:
    """« Λάρισα / Larissa » -> « Larissa » ; « Άδενδρο Adendro » -> « Adendro »."""
    label = re.sub(r"\(.*", "", label).strip()
    if "/" in label:
        latin = label.split("/", 1)[1]
    else:
        latin = " ".join(w for w in label.split() if LATIN.search(w) and not GREEK.search(w))
    return " ".join(latin.replace("/", " ").split()).strip(" -")


def est_libelle(text: str) -> bool:
    """Libellé de gare : grec + latin, sans chiffre ni titre (« ΚΙΑΤΟ - ΠΑΤΡΑ (Kiato - Patra) »)."""
    t = re.sub(r"\(.*", "", text).strip()
    return bool(GREEK.search(t) and LATIN.search(t) and not re.search(r"\d", t) and " - " not in t
                and not t.startswith("Αριθμ"))


def lire_fiche(path: str) -> list[dict]:
    """Trains d'une fiche : [{numero, car, semaine, arrets: [(gare latine, 'HH:MM')]}]."""
    import pymupdf  # pip install pymupdf
    trains = []
    with pymupdf.open(path) as doc:
        for page in doc:
            trains += lire_page(page)
    return trains


def lire_page(page) -> list[dict]:
    words = page.get_text("words")  # x0, y0, x1, y1, texte, bloc, ligne, mot
    if not words:
        return []
    texte = page.get_text()
    # lignes de texte (libellés de gare)
    lignes = []
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            t = "".join(s["text"] for s in l["spans"]).strip()
            if t:
                lignes.append((l["bbox"], t))
    # suite d'un libellé sur plusieurs lignes : « Θεσσαλονίκη/Thessaloniki (Σύνδεση με » puis « IC Αθήνα-
    # Θεσσαλονίκη/Connection with » ; une ligne collée sous une parenthèse non fermée n'est pas une gare
    libelles, ouvertes = [], []  # ouvertes : (bbox, parenthèse encore ouverte) des lignes déjà vues
    for bb, t in sorted(lignes, key=lambda x: (x[0][1], x[0][0])):
        dessus = [o for o in ouvertes if abs(o[0][0] - bb[0]) < 4 and -2 < bb[1] - o[0][3] < 5]
        suite = bool(dessus and dessus[-1][1])
        ouverte = (suite or "(" in t) and t.count("(") >= t.count(")") and not t.rstrip().endswith(")")
        ouvertes.append((bb, ouverte))
        if not suite and est_libelle(t):
            libelles.append((bb, t))
    heures = [w for w in words if TIME.match(w[4]) or w[4] in PASS]
    entetes = [w for w in words if w[4].startswith("Αριθμ")]

    # tableaux : un par en-tête « Αριθμός Δρομολογίου » ; sans en-tête, un par colonne de libellés
    tableaux = []
    if entetes:
        for h in entetes:
            hy = (h[1] + h[3]) / 2
            # numéros : mots à droite de l'en-tête sur sa ligne, jusqu'à l'en-tête suivant
            droite = min([e[0] for e in entetes if e[0] > h[2] + 5 and abs((e[1] + e[3]) / 2 - hy) < 15]
                         + [page.rect.x1])
            nums = sorted([w for w in words if abs((w[1] + w[3]) / 2 - hy) < 15 and h[2] < w[0] < droite
                           and re.match(r"^[A-Z]?\d+[A-Z]?$", w[4])], key=lambda w: w[0])
            if not nums:
                continue
            x_min = max([bb[0] for bb, _ in libelles if bb[0] < h[0] and bb[1] > h[3]] + [0]) - 5
            x_min = min([bb[0] for bb, _ in libelles if x_min <= bb[0] < h[0] and bb[1] > h[3]] + [h[0]]) - 5
            tableaux.append({"y0": h[3], "x0": x_min, "x1": droite,
                             "cols": [((w[0] + w[2]) / 2, w[4]) for w in nums]})
        # limite basse : l'en-tête suivant au-dessous dans la même bande
        for t in tableaux:
            below = [u["y0"] for u in tableaux if u is not t and u["y0"] > t["y0"] + 20
                     and u["x0"] < t["x1"] and t["x0"] < u["x1"]]
            t["y1"] = min(below) - 30 if below else page.rect.y1
    else:
        # colonnes de libellés (x0 arrondi) : un tableau par colonne
        xs = sorted({round(bb[0] / 20) * 20 for bb, _ in libelles})
        for i, x in enumerate(xs):
            x1 = xs[i + 1] - 5 if i + 1 < len(xs) else page.rect.x1
            hs = [w for w in heures if x < w[0] < x1 and TIME.match(w[4])]
            centres = []
            for c in sorted((w[0] + w[2]) / 2 for w in hs):
                if centres and c - centres[-1][-1] < 12:
                    centres[-1].append(c)
                else:
                    centres.append([c])
            cols = [(sum(c) / len(c), "") for c in centres if len(c) >= 3]
            tableaux.append({"y0": 0, "y1": page.rect.y1, "x0": x - 10, "x1": x1, "cols": cols})

    semaine = set()
    m = SEMAINE_SEULE.search(texte)
    if m:
        avant = texte[:m.start()]
        semaine = set(re.findall(r"[A-Z]?\d+[A-Z]?", avant.split("\n\n")[-1] if "\n\n" in avant else avant[-200:]))

    trains = []
    for t in tableaux:
        if not t["cols"]:
            continue
        labs = sorted([(bb, nom_latin(txt)) for bb, txt in libelles
                       if t["x0"] <= bb[0] < t["cols"][0][0] - 15 and t["y0"] < bb[1] < t["y1"]],
                      key=lambda x: x[0][1])
        if len(labs) < 2:
            continue
        pas = [round((t["cols"][i + 1][0] - t["cols"][i][0]) / 2) for i in range(len(t["cols"]) - 1)]
        demi = min(pas) if pas else 25
        grille = defaultdict(dict)  # colonne -> rang de gare -> heure
        for w in heures:
            cx, cy = (w[0] + w[2]) / 2, (w[1] + w[3]) / 2
            if not (t["x0"] < cx < t["x1"] + demi and t["y0"] < cy < t["y1"] + 15):
                continue
            col = min(range(len(t["cols"])), key=lambda i: abs(t["cols"][i][0] - cx))
            if abs(t["cols"][col][0] - cx) > demi:
                continue
            # gare dont la case contient l'heure : dernier libellé qui commence au-dessus (marge 4 pt)
            rang = max((i for i, (bb, _) in enumerate(labs) if bb[1] <= cy + 4), default=None)
            if rang is None or cy - labs[rang][0][3] > 40:
                continue
            grille[col][rang] = w[4]
        for col, (_, numero) in enumerate(t["cols"]):
            arrets = [(labs[r][1], h) for r, h in sorted(grille[col].items()) if TIME.match(h)]
            # même gare sur deux lignes de suite (arrivée et départ) : une fois, heure de départ
            fusion = []
            for g, h in arrets:
                if fusion and fusion[-1][0] == g:
                    fusion[-1] = (g, h)
                else:
                    fusion.append((g, h))
            arrets = fusion
            if len(arrets) >= 2:
                trains.append({"numero": numero, "car": numero.upper().startswith("C"),
                               "semaine": numero in semaine, "arrets": arrets})
    return trains


def lire_manuel(path_pdf: str) -> list[dict] | None:
    """Fiche en image : transcription GREECE/manuel/<fiche>.csv (sans le suffixe -1, -2 des nouvelles versions)."""
    stem = re.sub(r"(-\d+)?\.pdf$", "", os.path.basename(path_pdf))
    csv_path = os.path.join(MANUEL_DIR, stem + ".csv")
    if not os.path.exists(csv_path):
        return None
    with open(path_pdf, "rb") as f:
        empreinte = hashlib.sha256(f.read()).hexdigest()[:16]
    with open(csv_path, encoding="utf-8") as f:
        premiere = f.readline()
        rows = list(csv.DictReader(f))
    attendue = re.search(r"sha256=(\w+)", premiere)
    if attendue and attendue.group(1) != empreinte:
        msg = (f"{os.path.basename(path_pdf)} a changé (empreinte {empreinte}, transcrite {attendue.group(1)}) : "
               f"à retranscrire dans {csv_path}, l'ancienne transcription est gardée")
        logging.warning(f"⚠️ {msg}")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::warning::Grèce : {msg}")
    par_train = defaultdict(list)
    for r in rows:
        par_train[r["numero"]].append((int(r["ordre"]), r["gare"], r["heure"]))
    return [{"numero": n, "car": n.upper().startswith("C"), "semaine": False,
             "arrets": [(g, h) for _, g, h in sorted(a)]} for n, a in par_train.items()]


# ---------------------------------------------------------------------------
# GTFS
# ---------------------------------------------------------------------------

def cle(nom: str) -> str:
    s = unicodedata.normalize("NFKD", nom).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def charger_gares() -> dict:
    """nom latin normalisé -> {id, nom, lat, lon}"""
    gares = {}
    with open(GARES_CSV, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            for alias in [r["nom"]] + [a for a in r.get("alias", "").split("|") if a]:
                gares[cle(alias)] = r
    return gares


def secondes(h: str) -> int:
    m = TIME.match(h)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60


def gtfs_time(s: int) -> str:
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:00"


def construire(trains: list[dict], dst: str) -> dict:
    gares = charger_gares()
    inconnues = sorted({g for t in trains for g, _ in t["arrets"] if cle(g) not in gares})
    if inconnues:
        raise RuntimeError(f"gares absentes de GREECE/gares.csv : {', '.join(inconnues)}")

    # un même train sur deux fiches (Larissa - Thessalonique avec et sans numéros) : même gare et heure de départ ;
    # la version la plus complète est gardée, avec le numéro de l'autre s'il lui manque
    par_depart = {}
    for t in trains:
        k = t["arrets"][0]
        d = par_depart.get(k)
        if d is None:
            par_depart[k] = t
            continue
        garde, autre = (t, d) if len(t["arrets"]) > len(d["arrets"]) else (d, t)
        garde["numero"] = garde["numero"] or autre["numero"]
        par_depart[k] = garde
    trains = list(par_depart.values())

    debut = date.today() - timedelta(days=1)
    fin = date.today() + timedelta(days=VALIDITE_JOURS)
    agency = pd.DataFrame([{"agency_id": "HT", "agency_name": "Hellenic Train", "agency_url": SITE,
                            "agency_timezone": "Europe/Athens", "agency_lang": "el"}])
    cal = pd.DataFrame([
        {"service_id": sid, "monday": 1, "tuesday": 1, "wednesday": 1, "thursday": 1, "friday": 1,
         "saturday": int(sid == "tous"), "sunday": int(sid == "tous"),
         "start_date": debut.strftime("%Y%m%d"), "end_date": fin.strftime("%Y%m%d")}
        for sid in ("tous", "semaine")])
    routes, trips, st, used = [], [], [], {}
    for i, t in enumerate(trains):
        tid = f"HT{i + 1:04d}_{t['numero'] or 'sn'}"
        routes.append({"route_id": tid, "agency_id": "HT", "route_short_name": t["numero"],
                       "route_long_name": f"{t['arrets'][0][0]} - {t['arrets'][-1][0]}",
                       "route_type": 3 if t["car"] else 2,
                       "route_desc": "Hellenic Train Bus" if t["car"] else "Hellenic Train"})
        trips.append({"route_id": tid, "service_id": "semaine" if t["semaine"] else "tous", "trip_id": tid,
                      "trip_short_name": t["numero"], "trip_headsign": t["arrets"][-1][0]})
        prev, jour, seq = -1, 0, 0
        for g, h in t["arrets"]:
            s = secondes(h) + jour
            if s < prev and prev - s > 12 * 3600:  # passage de minuit
                jour += 86400
                s += 86400
            elif s < prev:  # heure qui recule : coquille de la fiche (Lykoporia 8:39 avant Lygia 8:33), arrêt omis
                logging.warning(f"   ⚠️ {t['numero'] or '?'} : {g} {h} avant l'arrêt précédent, omis")
                continue
            prev = s
            seq += 1
            gare = gares[cle(g)]
            used[gare["id"]] = gare
            st.append({"trip_id": tid, "arrival_time": gtfs_time(s), "departure_time": gtfs_time(s),
                       "stop_id": gare["id"], "stop_sequence": seq})
    stops = pd.DataFrame([{"stop_id": g["id"], "stop_name": g["nom"], "stop_lat": g["lat"], "stop_lon": g["lon"]}
                          for g in used.values()])
    tables = {"agency.txt": agency, "routes.txt": pd.DataFrame(routes), "trips.txt": pd.DataFrame(trips),
              "calendar.txt": cal, "stop_times.txt": pd.DataFrame(st), "stops.txt": stops}
    tmp = dst + ".part"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for name, df in tables.items():
            buf = io.StringIO()
            df.to_csv(buf, index=False, lineterminator="\n")
            z.writestr(name, buf.getvalue())
    os.replace(tmp, dst)
    return {"trains": sum(not t["car"] for t in trains), "cars": sum(t["car"] for t in trains),
            "semaine_seulement": sum(t["semaine"] for t in trains), "gares": len(used),
            "du": debut.isoformat(), "au": fin.isoformat()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pdf-dir", help="fiches déjà téléchargées (sinon : téléchargées depuis hellenictrain.gr)")
    ap.add_argument("--verifier", action="store_true", help="affiche les trains lus, sans écrire le GTFS")
    args = ap.parse_args()
    print("=" * 60)
    print("🚆 Ingestion Grèce (Hellenic Train, fiches horaires PDF)")
    print("=" * 60)
    if args.pdf_dir:
        fiches = sorted(p for p in glob.glob(os.path.join(args.pdf_dir, "*.pdf")) if not EXCLUS.search(p))
    else:
        tmp = tempfile.mkdtemp(prefix="fiches_gr_")  # fiches téléchargées : jamais dans le dépôt
        atexit.register(shutil.rmtree, tmp, ignore_errors=True)
        fiches = telecharger(liens_fiches(), tmp)
    trains = []
    for p in fiches:
        lus = lire_fiche(p)
        if not lus:
            lus = lire_manuel(p)
            if lus is None:
                msg = f"{os.path.basename(p)} : fiche sans texte (image) et sans transcription dans {MANUEL_DIR}"
                logging.warning(f"⚠️ {msg}")
                if os.environ.get("GITHUB_ACTIONS") == "true":
                    print(f"::warning::Grèce : {msg}")
                continue
            logging.info(f"   {os.path.basename(p)} : {len(lus)} trains (transcription manuelle)")
        else:
            logging.info(f"   {os.path.basename(p)} : {len(lus)} trains")
        if args.verifier:
            for t in lus:
                kind = "car" if t["car"] else "train"
                jours = "lun-ven" if t["semaine"] else "tlj"
                print(f"      {kind} {t['numero'] or '?':6} {jours}  " + " · ".join(f"{g} {h}" for g, h in t["arrets"]))
        trains += lus
    if args.verifier:
        return
    stats = construire(trains, OUTPUT_ZIP)
    for k, v in stats.items():
        logging.info(f"   {k} : {v}")
    print(f"\n✅ {OUTPUT_ZIP} ({os.path.getsize(OUTPUT_ZIP) / 1e3:.0f} ko)")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except Exception as e:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::error::Grèce : {type(e).__name__} : {' '.join(str(e).split())[:500]}")
        raise
