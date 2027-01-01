"""
Prix britanniques « à partir de » : tarifs officiels National Rail (flux RSPS5045), lus par prix/build_prix.py.

Compte : celui des horaires (National Rail Data Portal), variables NR_EMAIL / NR_PASSWORD. Sans elles, l'e-mail et
le mot de passe sont demandés à l'écran ; ils ne sont ni affichés ni enregistrés. Le flux (3 parutions par an) est
gardé dans prix/cache/ et repris tel quel pendant 30 jours.
Licence : gratuite, usage commercial permis, mention « National Rail Enquiries » obligatoire, prix non modifiés.

Pour chaque liaison directe de nos horaires (UK/uk_gtfs.zip), en aller simple adulte :
  prix_min  le billet le moins cher du barème (Advance quand il existe) ; il n'est pas toujours en vente
  prix_max  le plus cher (Anytime en général)
  billet    le billet du prix_min et sa condition, ex. « ADVANCE · AVANTI WC ONLY »

Fichiers lus, champs à position fixe : FFL (liaisons RF et prix RT), LOC (gares et groupes), FSC (grappes de gares),
TTY (types de billets), RTE (conditions d'itinéraire), NDF/NFO (prix particuliers).
"""
import csv
import datetime
import getpass
import io
import itertools
import json
import os
import subprocess
import sys
import time
import urllib.parse
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
GTFS = os.path.join(ROOT, "..", "UK", "uk_gtfs.zip")
CODES = os.path.join(ROOT, "..", "referentiel", "codes.csv")
CACHE = os.path.join(ROOT, "cache", "uk_fares.zip")
PORTAIL = "https://opendata.nationalrail.co.uk/"
AGE_MAX = 30 * 86400
# Billets adultes ordinaires, reconnus au début de leur nom. Le flux en contient des centaines d'autres : enfants,
# groupes, soldes ponctuels (« SALE ADVANCE »), essais, prix symboliques entre compagnies...
BILLETS = ("ADVANCE", "ANYTIME", "OFF-PEAK", "SUPER OFFPEAK", "SUPER OFF-PEAK", "SUP OFFPK", "LUMOFIXED", "SEMI FLEX")
PRIX_BAS, PRIX_FICTIF = 100, 99900  # pence : sous 1 £ prix symbolique, à partir de 999 £ « pas de prix »


def curl(args: list, entree: str = None) -> bytes:
    # les secrets passent par l'entrée standard : ils n'apparaissent pas dans la liste des processus
    r = subprocess.run(["curl", "-sSL", *args], capture_output=True, input=entree.encode() if entree else None)
    if r.returncode:
        sys.exit("❌ National Rail : " + r.stderr.decode(errors="replace").strip())
    return r.stdout


def telecharger():
    """Met le flux dans CACHE. Renvoie False si aucun identifiant n'est disponible."""
    if os.path.exists(CACHE) and time.time() - os.path.getmtime(CACHE) < AGE_MAX:
        return True
    email, mdp = os.environ.get("NR_EMAIL", "").strip(), os.environ.get("NR_PASSWORD", "")
    if not (email and mdp) and sys.stdin.isatty():
        print("🔐 Compte National Rail Data Portal (Entrée pour passer le Royaume-Uni)")
        try:
            email = email or input("   E-mail : ").strip()
            mdp = mdp or (getpass.getpass("   Mot de passe (rien ne s'affiche) : ") if email else "")
        except EOFError:  # lancé sans clavier
            print()
    if not (email and mdp):
        return os.path.exists(CACHE)
    rep = curl(["-m", "60", "-H", "Accept: application/json", "--data", "@-", PORTAIL + "authenticate"],
               urllib.parse.urlencode({"username": email, "password": mdp}))
    try:
        jeton = json.loads(rep)["token"]
    except (ValueError, KeyError, TypeError):
        sys.exit("❌ National Rail : connexion refusée, vérifie l'e-mail et le mot de passe.")
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{jeton}")
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    print("   Téléchargement des tarifs...")
    code = curl(["-m", "900", "-o", CACHE + ".part", "-w", "%{http_code}", "-H", "@-",
                 PORTAIL + "api/staticfeeds/2.0/fares"], f"X-Auth-Token: {jeton}\n").decode()
    if code != "200" or not zipfile.is_zipfile(CACHE + ".part"):
        if os.path.exists(CACHE + ".part"):
            os.remove(CACHE + ".part")
        sys.exit(f"❌ National Rail : flux refusé (HTTP {code}). Sur {PORTAIL}, active « Fares » dans ton compte.")
    os.replace(CACHE + ".part", CACHE)
    return True


def liaisons() -> set:
    """Couples ordonnés de gares (codes CRS) reliées par un train direct, dans l'ordre des arrêts."""
    suites, course, arrets = set(), None, []
    with zipfile.ZipFile(GTFS) as z, z.open("stop_times.txt") as b:
        lignes = csv.reader(io.TextIOWrapper(b, encoding="utf-8-sig"))
        titres = next(lignes)
        t, s = titres.index("trip_id"), titres.index("stop_id")
        for r in lignes:
            if r[t] != course:
                suites.add(tuple(arrets))
                course, arrets = r[t], []
            arrets.append(r[s])
        suites.add(tuple(arrets))
    return {p for suite in suites for p in itertools.combinations(suite, 2) if p[0] != p[1]}


class Flux:
    def __init__(self, chemin: str):
        self.z = zipfile.ZipFile(chemin)
        self.jour = datetime.date.today().strftime("%Y%m%d")

    def lignes(self, ext: str, obligatoire=True):
        noms = [n for n in self.z.namelist() if n.upper().endswith("." + ext)]
        if not noms:
            if obligatoire:
                sys.exit(f"❌ National Rail : fichier .{ext} absent du flux.")
            return
        with self.z.open(noms[0]) as f:
            for l in io.TextIOWrapper(f, encoding="latin-1", newline=None):
                l = l.rstrip("\n")
                if l and l[0] not in "/D":  # / commentaire, D suppression
                    yield l

    def valide(self, l: str, fin: int, debut: int) -> bool:
        """Dates JJMMAAAA à ces positions, encadrant aujourd'hui."""
        f, d = l[fin:fin + 8], l[debut:debut + 8]
        return d[4:] + d[2:4] + d[:2] <= self.jour <= f[4:] + f[2:4] + f[:2]


def lire(paires: set) -> dict:
    """{(CRS, CRS, classe): (mini, billet, maxi)} en pence."""
    flux = Flux(CACHE)
    utiles = {c for p in paires for c in p}

    # Une gare a son prix à elle, ou celui de son groupe (LONDON TERMINALS) ou de sa grappe (Q814)
    nlc, parents = {}, {}
    for l in flux.lignes("LOC"):
        if l[1] == "L" and flux.valide(l, 9, 17) and l[56:59] in utiles and l[36:40].strip():
            nlc.setdefault(l[56:59], set()).add(l[36:40])
        elif l[1] == "M":
            parents.setdefault(l[19:23], set()).add(l[4:8])
    for l in flux.lignes("FSC"):
        if flux.valide(l, 9, 17):
            parents.setdefault(l[5:9], set()).add(l[1:5])
    gares_du_code = {}
    for crs, codes in nlc.items():
        niveau1 = {p for c in codes for p in parents.get(c, ())}
        niveau2 = {p for c in niveau1 for p in parents.get(c, ())}
        for c in codes | niveau1 | niveau2:
            gares_du_code.setdefault(c, set()).add(crs)

    billets = {}  # code -> (classe, nom)
    for l in flux.lignes("TTY"):
        nom = " ".join(l[28:43].split())
        groupe = l[57:60].isdigit() and int(l[57:60]) > 1   # minimum de voyageurs
        if (l[43] in "12" and l[44] == "S" and flux.valide(l, 4, 12) and not groupe
                and nom.upper().startswith(BILLETS) and "STDPREM" not in nom.upper()):
            billets[l[1:4]] = (l[43], nom)
    if len(billets) < 20:
        sys.exit(f"❌ National Rail : {len(billets)} types de billets reconnus seulement, le format a dû changer.")
    routes = {l[2:7]: " ".join(l[31:47].split()) for l in flux.lignes("RTE") if l[1] == "R" and flux.valide(l, 7, 15)}

    # Prix particuliers : ils remplacent le prix ordinaire du même billet sur la même liaison
    particuliers = {}
    for ext in ("NDF", "NFO"):
        for l in flux.lignes(ext, obligatoire=False):
            if (not l[14:17].strip() and l[17:20] in billets and flux.valide(l, 21, 29)
                    and l[1:5] in gares_du_code and l[5:9] in gares_du_code):
                pence = int(l[46:54]) if l[46:54].isdigit() and l[45] != "Y" else None
                particuliers[l[1:5], l[5:9], l[9:14], l[17:20]] = pence

    # une liaison du flux ne sert que si elle couvre au moins un de nos couples de gares
    def couvre(o: str, d: str) -> list:
        return [(a, b) for a in gares_du_code[o] for b in gares_du_code[d] if (a, b) in paires]

    couples, flows = {}, {}
    for l in flux.lignes("FFL"):
        if l[1] != "F":
            continue
        o, d = l[2:6], l[6:10]
        if o not in gares_du_code or d not in gares_du_code or not flux.valide(l, 20, 28):
            continue
        sens = []  # R : le prix vaut aussi au retour ; chaque sens est suivi à part (prix particuliers)
        for cle in ((o, d), (d, o)) if l[19] == "R" else ((o, d),):
            if cle not in couples:
                couples[cle] = couvre(*cle)
            if couples[cle]:
                sens.append(cle)
        if sens:
            flows[l[42:49]] = (sens, l[10:15])

    extremes = {}  # ((o, d), classe) -> [mini, billet, route, maxi]

    def noter(cle, route, billet, pence):
        if pence is None or not PRIX_BAS <= pence < PRIX_FICTIF:
            return
        k = (cle, billets[billet][0])
        e = extremes.get(k)
        if e is None:
            extremes[k] = [pence, billet, route, pence]
        else:
            if pence < e[0]:
                e[:3] = pence, billet, route
            if pence > e[3]:
                e[3] = pence

    for l in flux.lignes("FFL"):
        if l[1] == "T" and l[9:12] in billets and l[2:9] in flows:
            sens, route = flows[l[2:9]]
            for cle in sens:
                if (*cle, route, l[9:12]) not in particuliers:
                    noter(cle, route, l[9:12], int(l[12:20]))
    for (o, d, route, billet), pence in particuliers.items():
        cle = (o, d)
        if cle not in couples:
            couples[cle] = couvre(o, d)
        if couples[cle]:
            noter(cle, route, billet, pence)

    resultat = {}
    for (cle, classe), (mini, billet, route, maxi) in extremes.items():
        for a, b in couples[cle]:
            r = resultat.get((a, b, classe))
            texte = billets[billet][1]
            if routes.get(route) and "ANY PERMITTED" not in routes[route].upper():
                texte += " · " + routes[route]
            if r is None:
                resultat[a, b, classe] = (mini, texte, maxi)
            else:
                resultat[a, b, classe] = (*min(r[:2], (mini, texte)), max(r[2], maxi))
    return resultat


def prix_uk(gares: dict, ids: dict) -> tuple:
    """(lignes du fichier commun, date du flux), ou ([], None) sans compte National Rail."""
    if not telecharger():
        return [], None
    paires = liaisons()
    resultat = lire(paires)
    with open(CODES, encoding="utf-8-sig", newline="") as f:
        ref = {r["code"]: r["gare_id"] for r in csv.DictReader(f, delimiter=";") if r["source"] == "CRS"}
    uic = {crs: ids[gid] for crs, gid in ref.items() if ids.get(gid) in gares}
    lignes = []
    for (a, b, classe), (mini, billet, maxi) in resultat.items():
        if a not in uic or b not in uic or uic[a] == uic[b]:
            continue
        retour = resultat.get((b, a, classe))
        deux = retour == (mini, billet, maxi)
        if deux and b < a:
            continue  # déjà écrit par l'autre sens
        lignes.append(["GB", "NATIONAL_RAIL", "National Rail", "TN" + uic[a], gares[uic[a]], "TN" + uic[b],
                       gares[uic[b]], "oui" if deux else "non", classe, "assise", "normal",
                       f"{mini / 100:.2f}", f"{maxi / 100:.2f}", "GBP", "national_rail", billet])
    couvertes = len({(a, b) for a, b, _ in resultat})
    print(f"   {couvertes} liaisons directes avec un prix sur {len(paires)}")
    return lignes, datetime.date.fromtimestamp(os.path.getmtime(CACHE)).isoformat()
