"""
Région de chaque gare SNCF -> referentiel/regions_ter.csv (uic;region;lat;lon), lu par build_network.py pour donner
aux TER la marque de leur région (NOMAD, BreizhGo, Rémi…).

Source : gares de voyageurs, SNCF Gares & Connexions (ressources.data.sncf.com, licence ODbL), code commune INSEE.
À relancer une fois par an ou après l'ouverture d'une gare :
    python referentiel/build_regions_ter.py [--fichier gares-de-voyageurs.csv]
"""
import argparse
import csv
import io
import os
import re
import urllib.request

URL = ("https://ressources.data.sncf.com/api/explore/v2.1/catalog/datasets/gares-de-voyageurs/exports/csv"
       "?select=codes_uic,codeinsee,position_geographique&delimiter=%3B")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "regions_ter.csv")

DEPARTEMENTS = {
    "ARA": "01 03 07 15 26 38 42 43 63 69 73 74", "BFC": "21 25 39 58 70 71 89 90", "BRE": "22 29 35 56",
    "CVL": "18 28 36 37 41 45", "GES": "08 10 51 52 54 55 57 67 68 88", "HDF": "02 59 60 62 80",
    "IDF": "75 77 78 91 92 93 94 95", "NOR": "14 27 50 61 76", "NAQ": "16 17 19 23 24 33 40 47 64 79 86 87",
    "OCC": "09 11 12 30 31 32 34 46 48 65 66 81 82", "PDL": "44 49 53 72 85", "PAC": "04 05 06 13 83 84",
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fichier", help="export CSV déjà téléchargé")
    args = parser.parse_args()
    if args.fichier:
        with open(args.fichier, encoding="utf-8-sig") as f:
            text = f.read()
    else:
        with urllib.request.urlopen(URL, timeout=60) as r:
            text = r.read().decode("utf-8-sig")
    region = {d: r for r, ds in DEPARTEMENTS.items() for d in ds.split()}
    rows = {}
    for x in csv.DictReader(io.StringIO(text), delimiter=";"):
        reg = region.get((x["codeinsee"] or "")[:2])
        if not reg or not x["position_geographique"]:
            continue
        lat, lon = (round(float(v), 5) for v in x["position_geographique"].split(","))
        for uic in re.findall(r"\d{8}", x["codes_uic"]):
            rows[uic] = (uic, reg, lat, lon)
    if len(rows) < 2500:
        raise SystemExit(f"❌ {len(rows)} gares seulement : fichier incomplet, {OUT} gardé")
    with open(OUT, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";", lineterminator="\n")
        w.writerow(["uic", "region", "lat", "lon"])
        w.writerows(rows[k] for k in sorted(rows))
    print(f"✅ {len(rows)} gares -> {OUT}")


if __name__ == "__main__":
    main()
