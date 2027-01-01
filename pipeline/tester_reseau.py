"""
Test du réseau compilé avec le vrai moteur Europe (dépôt TrainNomad_SQL), avant publication.

Le workflow lance l'API sur network.bin.gz, puis ce script vérifie qu'elle répond et qu'une relation
par pays trouve des trajets (J+3, 8 h). Une relation sans résultat = un pays cassé : réseau non publié.
Les relations d'une compagnie absente du réseau (désactivée dans operators.json) sont sautées.

Usage :
    python pipeline/tester_reseau.py [http://localhost:8000] [--forcer]
"""
import datetime
import json
import os
import sys
import time
import urllib.parse
import urllib.request

# (départ, arrivée, compagnie testée)
RELATIONS = [
    ("Paris", "Lyon", "SNCF"),
    ("Paris", "London", "EUROSTAR"),
    ("Madrid", "Barcelona", "RENFE"),
    ("Lisboa", "Porto", "CP"),
    ("London", "Edinburgh", "NATIONAL_RAIL"),
    ("Milano", "Roma", "TRENITALIA"),
    ("Zürich", "Genève", "SWISS"),
    ("Bruxelles", "Liège", "SNCB"),
    # « Munich » : « München » désigne d'abord la ville de Münchenbuchsee (Suisse) dans la recherche
    ("Berlin", "Munich", "DB"),
    ("Lübeck", "Kiel", "DB_REGIO"),      # aucun train grandes lignes
    ("Amsterdam", "Utrecht", "NS"),
    ("Milano", "Tirano", "TRENORD"),
    ("Salzburg", "Innsbruck", "OBB"),
    ("Warszawa", "Kraków", "PKP"),
    ("Bratislava", "Košice", "ZSSK"),
    ("Budapest", "Debrecen", "MAV"),
    ("Zagreb", "Split", "HZPP"),
    ("Ljubljana", "Maribor", "SZ"),
    ("Dublin", "Cork", "IRISH_RAIL"),
    ("Belfast", "Coleraine", "NI_RAILWAYS"),
    ("Vilnius", "Kaunas", "LTG_LINK"),
    ("Riga", "Daugavpils", "VIVI"),
    ("Tallinn", "Tartu", "ELRON"),
    ("Luxembourg", "Esch-sur-Alzette", "CFL"),
    ("Helsinki", "Tampere", "VR"),
    ("Bucarest", "Brașov", "CFR"),
    ("Madrid", "Barcelone", "IRYO"),
    ("Belgrade", "Novi Sad", "SRBIJAVOZ"),
    ("Podgorica", "Bar", "ZPCG"),
    ("Sofia", "Plovdiv", "BDZ"),
    ("Skopje", "Bitola", "MZT"),
    ("Athènes", "Thessalonique", "HELLENIC_TRAIN"),
    ("Copenhague", "Aarhus", "DSB"),
    ("Oslo", "Bergen", "VY"),
    ("Stockholm", "Göteborg", "SJ"),
    # traversées en ferry
    ("Marseille", "Ajaccio", "CORSICA_LINEA"),
    # Bréhat et non Groix : seule liaison du flux breton dont l'horaire dépasse le 31 décembre (les autres îles sont
    # publiées année par année, et la nouvelle année arrive tard)
    ("Ploubazlanec", "Île-de-Bréhat", "ILES_BRETAGNE"),
    ("Glasgow", "Brodick", "CALMAC"),
    ("Amsterdam", "Texel", "TESO"),
    ("Ystad", "Rønne", "MOLSLINJEN"),
]
IN_CI = os.environ.get("GITHUB_ACTIONS") == "true"
OPERATORS_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "operators.json")
RECU_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recu")  # GTFS publiés et leur fiche <OP>.json


def feed_end(op: str) -> str:
    """Dernier jour (AAAA-MM-JJ) de l'horaire publié de la compagnie, "" si inconnu (fiche absente : en local)."""
    try:
        with open(os.path.join(RECU_DIR, f"{op}.json"), encoding="utf-8") as f:
            d = str(json.load(f).get("date_fin") or "")
    except (OSError, ValueError):
        return ""
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 else ""


def disabled_operators() -> set:
    """Compagnies désactivées dans operators.json : leur flux n'est pas dans le réseau, même si l'API les
    cite (trains transfrontaliers d'un autre flux attribués à ZSSK, PKP...)."""
    try:
        with open(OPERATORS_FILE, encoding="utf-8") as f:
            return {o["id"].upper() for o in json.load(f) if not o.get("enabled", True)}
    except (OSError, ValueError):
        return set()


def get(url: str, timeout: int = 120):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    forcer = "--forcer" in sys.argv
    base = (args[0] if args else "http://localhost:8000").rstrip("/")

    for _ in range(180):  # le chargement du réseau prend quelques secondes à une minute
        try:
            health = get(f"{base}/health", timeout=5)
            break
        except OSError:
            time.sleep(1)
    else:
        print("::error::l'API ne répond pas sur /health" if IN_CI else "❌ l'API ne répond pas")
        return 1

    day = (datetime.date.today() + datetime.timedelta(days=3)).isoformat()
    rows = ["| Relation | Trajets |", "|---|---|"]
    failures, expired = [], []
    operators = {o["id"] if isinstance(o, dict) else o for o in health.get("operators") or []}
    disabled = disabled_operators()
    build = health.get("build") or {}  # statistiques de l'assemblage : trips_<OP> pour chaque GTFS chargé
    for a, b, op in RELATIONS:
        if op in disabled:
            rows.append(f"| {a} → {b} | {op} désactivé dans operators.json, non testé |")
            continue
        if operators and op not in operators:
            rows.append(f"| {a} → {b} | {op} absent du réseau, non testé |")
            continue
        if build and f"trips_{op}" not in build:
            # compagnie activée mais son GTFS n'est pas encore publié (workflow « GTFS · … » pas encore lancé,
            # ex. Croatie activée en semaine, publiée le dimanche) : seuls ses trains transfrontaliers venus d'un
            # autre flux sont dans le réseau, la relation intérieure ne peut pas répondre
            rows.append(f"| {a} → {b} | GTFS {op} pas encore publié, non testé |")
            continue
        end = feed_end(op)
        if end and end < day:
            # horaire publié terminé avant le jour du test (changement d'horaire de décembre, nouvel horaire pas
            # encore publié par la source) : pas un pays cassé, le nouvel horaire arrivera avec le flux suivant
            rows.append(f"| {a} → {b} | ⚠️ horaire {op} publié jusqu'au {end} seulement, non testé |")
            expired.append(f"{op} ({end})")
            continue
        # sans résultat, les jours suivants sont essayés : aucun train en Irlande ni presque en Grande-Bretagne
        # le 25 et le 26 décembre, ce n'est pas un pays cassé
        for k in range(4):
            d = (datetime.date.fromisoformat(day) + datetime.timedelta(days=k)).isoformat()
            q = urllib.parse.urlencode({"from": a, "to": b, "date": d, "time": "08:00"})
            try:
                n, err = len(get(f"{base}/search?{q}").get("journeys") or []), ""
            except OSError as e:
                n, err = 0, str(e)
            if n or err:
                break
        rows.append(f"| {a} → {b} | {n if n else '❌ ' + (err or 'aucun')}{f' (le {d})' if n and d != day else ''} |")
        if not n:
            failures.append(f"{a} → {b}")

    lines = [f"### Test du moteur ({health.get('trips')} trajets, horaires du {health.get('valid_from')} "
             f"au {health.get('valid_to')}, chargé en {health.get('load_ms')} ms)", "", *rows]
    text = "\n".join(lines) + "\n"
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text)

    if expired:
        msg = (f"horaires terminés avant le {day}, à republier (workflow « GTFS · … » de la compagnie) : "
               f"{', '.join(expired)}")
        print(f"::warning::{msg}" if IN_CI else msg)
    if failures:
        level = "warning" if forcer else "error"
        msg = f"aucun trajet trouvé pour : {', '.join(failures)}"
        print(f"::{level}::{msg}" if IN_CI else msg)
        return 0 if forcer else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
