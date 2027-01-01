#!/usr/bin/env python3
"""
Tous les prix officiels dans un seul fichier : prix/sortie/prix.csv (et prix_sources.json : licences, dates, liens).

    python prix/build_prix.py

Sources (officielles) :
  SNCF  Tarifs TGV INOUI / OUIGO et Intercités, open data SNCF Voyageurs, licence ODbL
  NS    Barème et distances tarifaires des Pays-Bas, NDOV Loket, domaine public (CC0)
  National Rail  Tarifs britanniques, compte gratuit nécessaire (voir prix/national_rail.py) ; ignorés sans compte

Ce sont des barèmes, pas les prix du jour.
Une ligne = une liaison, un train, une classe, un tarif :
  gare_a, gare_b  identifiant de la gare sur le site ("TN" + UIC)
  deux_sens       oui : le prix vaut aussi de B vers A. La SNCF ne publie qu'un sens pour INOUI et Intercités.
  tarif           normal, avantage (carte Avantage), etudiant (abonnement élève-étudiant-apprenti), reglemente
  prix_min/max    dans la devise de la ligne (EUR, GBP) ; identiques quand le prix est fixe
  billet          Royaume-Uni : billet du prix_min et sa condition
NS 1re classe : prix_min = week-end, prix_max = semaine. Prix NS sans le supplément du billet à usage unique,
ni celui de certains trains (Intercity Direct, ICE).
"""
import csv
import datetime
import io
import json
import os
import re
import subprocess
import sys
import urllib.parse
import zipfile

from national_rail import prix_uk

ROOT = os.path.dirname(os.path.abspath(__file__))
GARES = os.path.join(ROOT, "..", "referentiel", "gares.csv")
SORTIE = os.path.join(ROOT, "sortie")
SNCF = "https://ressources.data.sncf.com/api/explore/v2.1/catalog/datasets/"
NS = "http://data.ndovloket.nl/tarieven/trein/ns/"
COLONNES = ["pays", "operateur", "train", "gare_a", "nom_a", "gare_b", "nom_b", "deux_sens", "classe", "place",
            "tarif", "prix_min", "prix_max", "devise", "source", "billet"]
TARIFS = {"Tarif Normal": "normal", "Tarif Avantage": "avantage", "Tarif Réglementé": "reglemente",
          "Tarif Elève - Etudiant - Apprenti": "etudiant"}
# points tarifaires SNCF qui ont un autre code que la gare elle-même
ALIAS = {"8749669": "8754524",   # JUVISY TGV
         "8767791": "7111600",   # IRUN FRANCE
         "8778595": "7179315"}   # PORT BOU.
MINIMUM = {"sncf_tgv": 25000, "sncf_intercites": 1500, "ns": 40000, "national_rail": 20000}  # en dessous, la source a changé : on arrête


def telecharger(url: str) -> bytes:
    # curl et non requests : l'antivirus du PC casse le SSL de Python
    r = subprocess.run(["curl", "-fsSL", "--retry", "3", "-m", "180", url], capture_output=True)
    if r.returncode or not r.stdout:
        sys.exit(f"❌ Téléchargement impossible : {url}\n{r.stderr.decode(errors='replace')}")
    return r.stdout


def lire_gares() -> dict:
    """{UIC à 7 chiffres: nom}"""
    with open(GARES, encoding="utf-8-sig", newline="") as f:
        return {g["uic"]: g["nom_force"] or g["nom_fr"] for g in csv.DictReader(f, delimiter=";") if g["uic"]}


def lire_ids() -> dict:
    """{identifiant de la gare dans le référentiel: UIC}"""
    with open(GARES, encoding="utf-8-sig", newline="") as f:
        return {g["id"]: g["uic"] for g in csv.DictReader(f, delimiter=";") if g["uic"]}


def prix(v) -> str:
    return f"{float(v):.2f}"


def sncf(jeu: str, source: str, gares: dict, champs: dict, manquantes: dict) -> tuple:
    texte = telecharger(f"{SNCF}{jeu}/exports/csv?delimiter=%3B").decode("utf-8-sig")
    maj = json.loads(telecharger(f"{SNCF}{jeu}"))["metas"]["default"]["data_processed"][:10]
    brut = []
    for r in csv.DictReader(io.StringIO(texte), delimiter=";"):
        uic = []
        for cote in ("a", "b"):
            u = r[champs["uic_" + cote]][:7]
            u = ALIAS.get(u, u)
            if u not in gares:
                manquantes[r[champs["nom_" + cote]]] = manquantes.get(r[champs["nom_" + cote]], 0) + 1
            uic.append(u)
        if uic[0] not in gares or uic[1] not in gares:
            continue
        train = " ".join(r["transporteur"].split())
        brut.append(((train, *uic, r["classe"], r.get("type_place") or "assise", TARIFS[r["profil_tarifaire"]]),
                     (prix(r[champs["min"]]), prix(r[champs["max"]]))))
    # Deux points tarifaires peuvent tomber sur la même gare (Juvisy) : on garde la fourchette la plus large
    par_cle = {}
    for k, (mini, maxi) in brut:
        a = par_cle.get(k)
        par_cle[k] = (mini, maxi) if a is None else (min(a[0], mini, key=float), max(a[1], maxi, key=float))
    lignes = []
    for (train, a, b, classe, place, tarif), (mini, maxi) in par_cle.items():
        retour = par_cle.get((train, b, a, classe, place, tarif))
        if train.startswith("OUIGO"):       # publié dans les deux sens
            if retour == (mini, maxi) and b < a:
                continue                    # déjà écrit par l'autre sens
            deux = retour == (mini, maxi)
        else:                               # INOUI, Intercités : un seul sens publié pour les deux
            deux = retour is None
        lignes.append(["FR", "SNCF", train, "TN" + a, gares[a], "TN" + b, gares[b], "oui" if deux else "non",
                       classe, place, tarif, mini, maxi, "EUR", source, ""])
    return lignes, maj


def ns(gares: dict, manquantes: dict) -> tuple:
    page = telecharger(NS).decode("utf-8", "replace")
    fichiers = [urllib.parse.unquote(h.replace("&amp;", "&")) for h in re.findall(r'href="([^"]+)"', page)]
    aujourdhui = datetime.date.today()
    baremes = {}
    for f in fichiers:
        m = re.search(r"prijstabel.*?(20\d\d)", f, re.I)
        if m:
            baremes.setdefault(int(m[1]), []).append(f)
    lisibles = [a for a, fs in baremes.items() if a <= aujourdhui.year and any(f.lower().endswith(".csv") for f in fs)]
    if not lisibles:
        sys.exit("❌ NS : aucun barème CSV trouvé sur " + NS)
    annee = max(lisibles)
    if annee < aujourdhui.year:
        print(f"⚠️  NS : pas de barème CSV {aujourdhui.year}, prix {annee} utilisés "
              f"(fichiers {aujourdhui.year} : {baremes.get(aujourdhui.year, 'aucun')})")
    bareme = next(f for f in baremes[annee] if f.lower().endswith(".csv"))
    distances = max((int(m[1]), f) for f in fichiers if (m := re.search(r"(?:ndov_data|tariefdata)_(\d+).*\.zip$", f)))[1]

    tarifs, col = {}, None
    for r in csv.reader(io.StringIO(telecharger(NS + urllib.parse.quote(bareme)).decode("utf-8-sig", "replace")), delimiter=";"):
        titres = [" ".join(c.lower().split()) for c in r]
        if titres and titres[0].startswith("tarief-eenheden"):
            col = [titres.index(t) for t in ("enkele reis 2e klas vol", "enkele reis 1e klas vol weekend",
                                             "enkele reis 1e klas vol week")]
        elif col and r and r[0].isdigit():
            tarifs[int(r[0])] = [prix(r[c].replace(",", ".")) for c in col]
    if len(tarifs) < 200:
        sys.exit(f"❌ NS : barème illisible ({bareme})")

    with zipfile.ZipFile(io.BytesIO(telecharger(NS + urllib.parse.quote(distances)))) as z:
        nom = next(n for n in z.namelist() if "vv_tariefeenheden" in n)
        table = z.read(nom).decode("latin-1").splitlines()[1:]
    jour, valides = aujourdhui.strftime("%Y%m%d"), {}
    for ligne in table:
        transporteur, a, b, debut, fin, _, unites = ligne.split("|")
        # 64 = NS seul : le barème NS ne vaut pas pour Arriva, Keolis, Qbuzz ni les trajets mixtes
        if transporteur != "64" or a >= b or debut > jour or (fin and fin < jour):
            continue
        if a not in gares or b not in gares:
            for u in (a, b):
                if u not in gares:
                    manquantes["NS " + u] = manquantes.get("NS " + u, 0) + 1
            continue
        if (a, b) not in valides or debut > valides[a, b][0]:
            valides[a, b] = (debut, int(unites))
    lignes = []
    for (a, b), (_, unites) in valides.items():
        # après 250 unités le barème saute à 999 (prix plafond) : on prend le palier suivant
        p2, p1_weekend, p1_semaine = tarifs[min(u for u in tarifs if u >= unites)]
        for classe, mini, maxi in (("2", p2, p2), ("1", p1_weekend, p1_semaine)):
            lignes.append(["NL", "NS", "NS", "TN" + a, gares[a], "TN" + b, gares[b], "oui", classe, "assise",
                           "normal", mini, maxi, "EUR", "ns", ""])
    return lignes, str(annee), [bareme, distances]


def main():
    gares, manquantes = lire_gares(), {}
    print("🇫🇷 SNCF : TGV INOUI, OUIGO, Intercités")
    tgv, maj_tgv = sncf("tarifs-tgv-inoui-ouigo", "sncf_tgv", gares, {
        "uic_a": "gare_origine_code_uic", "nom_a": "gare_origine", "uic_b": "gare_destination_code_uic",
        "nom_b": "gare_destination", "min": "prix_minimum", "max": "prix_maximum"}, manquantes)
    ic, maj_ic = sncf("tarifs-intercites", "sncf_intercites", gares, {
        "uic_a": "origine_uic8", "nom_a": "origine", "uic_b": "destination_uic8", "nom_b": "destination",
        "min": "prix_min", "max": "prix_max"}, manquantes)
    print("🇳🇱 NS : barème × distances")
    nl, annee, fichiers = ns(gares, manquantes)

    print("🇬🇧 National Rail")
    uk, maj_uk = prix_uk(gares, lire_ids())
    if not uk:
        print("⚠️  Royaume-Uni ignoré : pas de compte National Rail")

    for nom, lignes in (("sncf_tgv", tgv), ("sncf_intercites", ic), ("ns", nl), ("national_rail", uk)):
        if nom == "national_rail" and maj_uk is None:
            continue
        if len(lignes) < MINIMUM[nom]:
            sys.exit(f"❌ {nom} : {len(lignes)} prix seulement (au moins {MINIMUM[nom]} attendus). Fichier actuel conservé.")
    toutes = sorted(tgv + ic + nl + uk)
    if any(float(l[11]) > float(l[12]) or float(l[11]) <= 0 for l in toutes):
        sys.exit("❌ Prix incohérents (mini > maxi ou nul). Fichier actuel conservé.")

    sources = {
        "sncf_tgv": {"nom": "SNCF Voyageurs – Tarifs TGV INOUI et OUIGO", "licence": "ODbL", "mise_a_jour": maj_tgv,
                     "lien": "https://data.sncf.com/explore/dataset/tarifs-tgv-inoui-ouigo/", "lignes": len(tgv)},
        "sncf_intercites": {"nom": "SNCF Voyageurs – Tarifs Intercités", "licence": "ODbL", "mise_a_jour": maj_ic,
                            "lien": "https://data.sncf.com/explore/dataset/tarifs-intercites/", "lignes": len(ic)},
        "ns": {"nom": "NS – NDOV Loket", "licence": "CC0", "mise_a_jour": annee, "lien": NS, "fichiers": fichiers,
               "lignes": len(nl)},
    }
    if uk:
        sources["national_rail"] = {
            "nom": "National Rail Enquiries – Fares", "licence": "NRE Terms & Conditions (mention obligatoire)",
            "mise_a_jour": maj_uk, "lien": "https://opendata.nationalrail.co.uk/", "lignes": len(uk)}
    os.makedirs(SORTIE, exist_ok=True)
    cible = os.path.join(SORTIE, "prix.csv")
    with open(cible + ".part", "w", encoding="utf-8-sig", newline="") as f:  # BOM : accents corrects dans Excel
        w = csv.writer(f, delimiter=";")
        w.writerow(COLONNES)
        w.writerows(toutes)
    os.replace(cible + ".part", cible)
    with open(os.path.join(SORTIE, "prix_sources.json"), "w", encoding="utf-8") as f:
        json.dump(sources, f, ensure_ascii=False, indent=2)

    for s in sources.values():
        print(f"   {s['nom']} : {s['lignes']} prix ({s['mise_a_jour']}, {s['licence']})")
    print("   gares absentes du référentiel, ignorées : " + ", ".join(f"{k} ({v})" for k, v in sorted(manquantes.items())))
    print(f"✅ {cible} : {len(toutes)} prix, {os.path.getsize(cible) / 1e6:.1f} Mo")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
