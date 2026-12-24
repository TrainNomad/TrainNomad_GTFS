#!/usr/bin/env python3
"""
Carte des bus au départ des villes de la page /bus/ : le calcul de cartes_villes.py (mêmes lignes écartées côte à
côte, même fond, mêmes filtres sauf les trains de nuit), avec :
  - les villes des liaisons en bus du site (src/lib/seoPagesBus.json, écrit par scripts/seo-pages.mjs) ;
  - les trajets de l'API avec mode=bus (cars seulement) : API locale par défaut, la seule qui a FlixBus pour
    l'instant (BUS_API_URL ou --api pour une autre) ;
  - le parcours sur les routes de FlixBus (traces/sortie/FLIXBUS, traces/build_traces_bus.py), sinon un trait droit.

Écrit, pour la carte de la page /bus/ :
  public/cartes-bus/europe.svg, public/cartes-bus/reseau/<ville>.json, src/lib/cartesBus.json
Réponses de l'API gardées 3 jours dans traces/cache/cartes_bus/.

    python traces/cartes_bus.py --toutes
    python traces/cartes_bus.py --toutes --manquantes --part 1/2      (2 terminaux en parallèle : 1/2, 2/2)
    python traces/cartes_bus.py --ville Paris
"""
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cartes_villes as cv  # noqa: E402
from build_traces import OUT_DIR  # noqa: E402
from globe import decode_polyline  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
BUS_TRACES = os.path.join(OUT_DIR, "FLIXBUS", "gares")
BUS_TYPES = {"FlixBus", "PACO", "ALSA"}   # busTypeNames de Backend/Europe/engine.go

# --api avant tout le reste : cv.api lit cv.API à chaque appel
if "--api" in sys.argv:
    i = sys.argv.index("--api")
    os.environ["BUS_API_URL"] = sys.argv[i + 1]
    del sys.argv[i:i + 2]
cv.API = os.environ.get("BUS_API_URL", "http://localhost:8000")
cv.CACHE_DIR = os.path.join(HERE, "cache", "cartes_bus")
cv.INDEX_REL = ("src", "lib", "cartesBus.json")
cv.OUT_REL = ("public", "cartes-bus")
cv.LEGEND_DIRECT = "Bus direct"
cv.OPERATORS.update({
    "FLIXBUS": ("#73d700", "FlixBus"),
    "PACO": ("#38bdf8", "PACO"),
    "ALSA": ("#f87171", "ALSA"),
})
cv.MODES = {
    "correspondance": ("", "BUS AU DÉPART DE", lambda n1, n2: f"{n1} destinations en direct, {n2} avec une correspondance"),
    "direct": ("-bus-directs", "BUS DIRECTS AU DÉPART DE", lambda n1, n2: f"{n1} destinations sans changer de bus"),
    "3h": ("-moins-de-3h", "EN BUS À MOINS DE 3 HEURES DE", lambda n1, n2: f"{n1 + n2} destinations en bus en 3 heures au plus"),
}
# images : seulement la carte principale (--images pour en demander d'autres)
if not any(a == "--images" for a in sys.argv):
    sys.argv += ["--images", "correspondance"]


def load_site_data(front):
    """Liaisons en bus du site, au format de seoPagesData.json (date et liaisons)."""
    path = os.path.join(front, "src", "lib", "seoPagesBus.json")
    with open(path, encoding="utf-8") as f:
        pages = json.load(f).get("pages", [])
    if not pages:
        sys.exit(f"❌ aucune liaison en bus dans {path} : lancer d'abord, dans le front, "
                 "BUS_API_URL=http://localhost:8000 pnpm seo-pages")
    return {"date": pages[0]["date"], "liaisons": pages}


def all_bus(j):
    return all(l["type"] != "train" or l.get("train_type") in BUS_TYPES for l in j["legs"])


def reachable(city, ctx):
    """Villes du site reliées à `city` en bus, direct ou avec une correspondance : {nom: journée à relever}.
    /explorer ne sait pas se limiter aux cars : une recherche par ville (rapide sur l'API locale)."""
    out = {}
    for dest in ctx["cities"]:
        if dest == city:
            continue
        for d in ctx["days"]:
            if any(j["transfers"] <= 1 for j in pair_journeys(city, dest, d, ctx)):
                out[dest] = d
                break
    return out


def pair_journeys(city, dest, day, ctx):
    """Trajets en bus de la journée entre deux villes du site (une page de /search depuis 5 h, mode=bus)."""
    key = (city, dest, day)
    if key not in ctx["pairs"]:
        a, b = ctx["cities"][city], ctx["cities"][dest]
        res = cv.api("/search", **{"from": a["id"], "to": b["id"], "date": day, "time": "05:00", "limit": 50,
                                   "mode": "bus"})
        ctx["pairs"][key] = [cv.compact(j) for j in res.get("journeys", [])
                             if j["departure"][:10] == day and not j.get("long_wait") and all_bus(j)]
    return ctx["pairs"][key]


class BusRouter:
    """Parcours d'arrêt en arrêt sur les routes de FlixBus (traces/sortie/FLIXBUS/gares/<id>.json, la gare au plus
    petit id porte le tracé, dans le sens de cet id vers l'autre), sinon un trait droit."""

    def __init__(self):
        self.files = {}
        self.approx = 0

    def station(self, gid):
        if gid not in self.files:
            path = os.path.join(BUS_TRACES, f"{gid}.json")
            try:
                with open(path, encoding="utf-8") as f:
                    self.files[gid] = json.load(f)
            except (OSError, ValueError):
                self.files[gid] = {}
        return self.files[gid]

    def hop(self, a, b):
        ida, idb = (s[0].removeprefix("station:") for s in (a, b))
        first, second = sorted((ida, idb))
        variants = self.station(first).get(second) or {}
        v = variants.get("unique") or next(iter(variants.values()), None)
        if not v:
            self.approx += 1
            return [(a[2], a[3]), (b[2], b[3])]
        pts = decode_polyline(v["pts"])
        if ida > idb:
            pts = pts[::-1]
        return [(a[2], a[3])] + [tuple(p) for p in pts] + [(b[2], b[3])]

    def path(self, stops):
        pts = []
        for a, b in zip(stops, stops[1:]):
            pts += self.hop(a, b)
        return cv.simplify(np.array(pts), 400) if len(pts) > 2 else np.array(pts)


cv.load_site_data = load_site_data
cv.extra_cities = lambda front, known, log: {}
cv.make_router = BusRouter
cv.reachable = reachable
cv.pair_journeys = pair_journeys

if __name__ == "__main__":
    if not os.path.isdir(BUS_TRACES):
        print(f"⚠️ {BUS_TRACES} absent (python traces/build_traces_bus.py) : traits droits d'arrêt en arrêt")
    print(f"API des bus : {cv.API}")
    try:   # API arrêtée : on le dit tout de suite, au lieu d'un avertissement par recherche
        import urllib.request
        with urllib.request.urlopen(f"{cv.API}/health", timeout=30) as r:
            ops = {o["id"] for o in json.load(r).get("operators", [])}
    except OSError as err:
        sys.exit(f"❌ API {cv.API} injoignable ({err}) : la lancer d'abord, depuis Backend :\n"
                 "   python run_local.py --europe-network gtfs/network_local.bin")
    if not ops & {"FLIXBUS", "PACO"}:
        sys.exit(f"❌ ni FlixBus ni PACO dans l'API {cv.API} : réseau construit avec --inclure FLIXBUS ?")
    cv.main()
