"""
Fusion des opérateurs en une seule base des gares TrainNomad.

Entrées : referentiel/operateurs/<OP>/gares.csv, villes.csv, codes.csv (un dossier par opérateur,
produits par build_gares_<op>.py). Sorties (dossier referentiel/) :

  gares.csv    une ligne par gare physique, toutes compagnies confondues
               + operateurs (SNCF|SNCB...), ville_nom (lecture), nom_force (saisie manuelle, conservée)
  villes.csv   une ligne par ville ; ville_parent (saisie manuelle, conservée) : rattache une commune
               à sa grande ville (Saint-Gilles -> Bruxelles)
  codes.csv    tous les identifiants de chaque gare, toutes compagnies
  rapports/fusion.csv  gares fournies par plusieurs opérateurs dont les données divergent

Une même gare vue par deux opérateurs (Bruxelles-Midi : SNCF et SNCB) a le même id (TN + UIC) :
ses lignes sont fusionnées ; les données viennent de l'opérateur du pays de la gare (SNCB pour
Bruxelles-Midi, SNCF pour Lille), les catégories de trains et les codes de tous les opérateurs.
Une gare sans UIC chez un opérateur (id TNOSM...) rejoint la gare de même objet OSM. Une gare qui a
deux UIC (Londres St Pancras : 7015400 chez Eurostar, 7015550 au Royaume-Uni) est une seule gare, sous
l'id de l'opérateur du pays, les deux UIC dans codes.csv : les lignes sont réunies quand elles ont le
même objet OSM, ou quand l'objet OSM de l'une porte l'UIC de l'autre à moins de 1 km.

Usage :
    python referentiel/fusion.py
"""
import glob
import logging
import math
import os
import re
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from commun import (BASE_DIR, GARES_COLUMNS, OPERATEURS_DIR, UIC_MAX_KM, VILLES_COLUMNS, fold, km,  # noqa: E402
                    merge_cities, slug)

GARES_CSV = os.path.join(BASE_DIR, "gares.csv")
VILLES_CSV = os.path.join(BASE_DIR, "villes.csv")
CODES_CSV = os.path.join(BASE_DIR, "codes.csv")
RAPPORT_CSV = os.path.join(BASE_DIR, "rapports", "fusion.csv")

# pays de chaque opérateur : ses données font foi pour les gares de son pays
OPERATOR_COUNTRY = {"SNCF": "FR", "SNCB": "BE", "DB": "DE", "DB_REGIO": "DE", "SWISS": "CH", "RENFE": "ES",
                    "CP": "PT", "TRENITALIA": "IT", "ITALO": "IT", "NATIONAL_RAIL": "GB", "CFL": "LU", "NS": "NL",
                    "OBB": "AT", "VR": "FI", "CFR": "RO"}
MANUAL_GARES = ["nom_force"]
MANUAL_VILLES = ["ville_parent"]


def read(path):
    return pd.read_csv(path, sep=";", dtype=str, keep_default_na=False)


def previous_manual(path, cols):
    """Colonnes saisies à la main dans la base précédente : {id: {col: valeur}}."""
    if not os.path.exists(path):
        return {}
    df = read(path)
    cols = [c for c in cols if c in df.columns]
    return {r["id"]: {c: r[c] for c in cols} for r in df.to_dict("records") if any(r[c] for c in cols)}


def union(values):
    out = []
    for v in values:
        for x in (v or "").split("|"):
            if x and x not in out:
                out.append(x)
    return "|".join(out)


def split_far_ids(gares, codes) -> int:
    """Même id chez deux opérateurs pour deux gares éloignées : un UIC erroné (DB_REGIO a donné à Lambach
    Markt l'UIC de Langen am Arlberg, à 300 km, que la DB a aussi). Au-delà de UIC_MAX_KM, ce ne sont pas
    les mêmes gares : la ligne confirmée par son UIC ou un code OSM (puis celle de l'opérateur du pays) garde
    l'id, l'autre prend l'id de son objet OSM (sinon TN<op>-<clé>) et ses codes la suivent, sans cet UIC.
    gares et codes (colonne operateur) sont modifiés en place ; rend le nombre de lignes séparées."""
    taken = set(gares["id"])
    n = 0
    for gid, g in gares[gares.groupby("id")["operateur"].transform("nunique") > 1].groupby("id"):
        if g["operateur"].nunique() < 2:
            continue
        rows = sorted(g.itertuples(), key=lambda r: (r.statut not in ("uic", "code"),
                                                     OPERATOR_COUNTRY.get(r.operateur) != r.pays))
        keep = rows[0]
        for r in rows[1:]:
            if r.operateur == keep.operateur or \
                    km(float(keep.lat), float(keep.lon), float(r.lat), float(r.lon)) <= UIC_MAX_KM:
                continue
            new = f"TNOSM{r.osm_id}" if r.osm_id else ""
            if not new or new in taken:
                new = f"TN{r.operateur}-{slug(r.cle)}"
            logging.warning(f"   ⚠️ {gid} : {r.nom_fr} ({r.operateur}) n'est pas {keep.nom_fr} ({keep.operateur}), "
                            f"devient {new}")
            taken.add(new)
            gares.loc[r.Index, ["id", "uic", "uic8"]] = [new, "", ""]
            mine = (codes["operateur"] == r.operateur) & (codes["gare_id"] == gid)
            wrong = mine & codes["source"].isin(["UIC", "UIC8"]) & codes["code"].isin([r.uic, keep.uic])
            codes.loc[mine, "gare_id"] = new
            codes.drop(index=codes.index[wrong], inplace=True)
            n += 1
    return n


PORT_CITY_NAMED_KM = 25.0   # port rattaché à la ville d'une gare dont le nom ouvre le sien (« Cork (Ringaskiddy) »)
PORT_CITY_NEAR_KM = 2.0     # sinon à la ville de la gare la plus proche, à distance de marche : au-delà, le port
                            # d'une île passerait sur la côte d'en face (Yarmouth -> Lymington, Rothesay -> Wemyss Bay)


def attach_ports(merged: list, villes_d: dict) -> int:
    """Un port (ferry seulement) prend la ville d'une gare voisine : dans la recherche, il est rangé avec les
    trains de sa ville (Cherbourg (port) avec la gare de Cherbourg, Rosslare Harbour avec Rosslare Europort) et
    la correspondance port - gare passe par la ville. Ville préférée : celle d'une gare à moins de
    PORT_CITY_NAMED_KM dont le nom ouvre celui du port (Cork pour « Cork (Ringaskiddy) », plutôt que Cobh,
    plus proche) ; sinon celle de la gare la plus proche à moins de PORT_CITY_NEAR_KM ; sinon inchangée."""
    rail = [g for g in merged if g["type"] == "gare" and g["ville_id"] and g["lat"] and g["lon"]]
    moved = 0
    for p in merged:
        if p["type"] != "port" or not p["lat"] or not p["lon"]:
            continue
        lat, lon = float(p["lat"]), float(p["lon"])
        near = sorted((km(lat, lon, float(g["lat"]), float(g["lon"])), g["ville_id"]) for g in rail
                      if abs(float(g["lat"]) - lat) < 0.3 and abs(float(g["lon"]) - lon) < 0.5)
        name = slug(p["nom_fr"])  # "cork-ringaskiddy" : mots séparés, contrairement à fold
        named = [(d, v) for d, v in near if d <= PORT_CITY_NAMED_KM
                 and (city := slug(villes_d.get(v, {}).get("nom_fr", ""))) and (name == city or name.startswith(city + "-"))]
        best = named[0] if named else next(((d, v) for d, v in near if d <= PORT_CITY_NEAR_KM), None)
        if best and best[1] != p["ville_id"]:
            p["ville_id"] = best[1]
            moved += 1
    return moved


BUS_CITY_NAMED_KM = 30.0    # arrêt de bus rattaché à la ville d'une gare dont le nom ouvre le sien


def attach_bus_stops(merged: list, villes_d: dict) -> tuple[int, int]:
    """Un arrêt de bus (type « arret_car », FlixBus) dont le nom commence par une ville prend cette ville, si
    une gare de cette ville est à moins de BUS_CITY_NAMED_KM : « Paris (Pont de Levallois) » est rangé avec
    Paris et non avec Levallois-Perret, « Lyon Saint-Exupéry Airport » avec Lyon. La ville est cherchée sous
    son nom français et anglais (les noms Flix sont en anglais), le plus long d'abord ; le nom anglais de la
    ville est ensuite remplacé par le français dans nom_fr (« Venice (Tronchetto) » -> « Venise (Tronchetto) »).
    Sans ville dans le nom (« Disneyland Paris - Chessy »), l'arrêt garde la commune trouvée par géocodage.
    Renvoie (arrêts changés de ville, noms traduits)."""
    rail = [g for g in merged if g["type"] == "gare" and g["ville_id"] and g["lat"] and g["lon"]]
    # gares rangées par case d'un demi-degré : seules les 9 cases autour de l'arrêt peuvent être assez proches
    grid: dict[tuple, list] = {}
    for i, g in enumerate(rail):
        grid.setdefault((math.floor(float(g["lat"]) * 2), math.floor(float(g["lon"]) * 2)), []).append(i)
    moved = renamed = 0
    for b in merged:
        if b["type"] != "arret_car" or not b["lat"] or not b["lon"]:
            continue
        lat, lon = float(b["lat"]), float(b["lon"])
        name = slug(b["nom_fr"])
        best = None  # (longueur du nom de ville, -distance, ville, nom de ville trouvé)
        seen = set()
        cy, cx = math.floor(lat * 2), math.floor(lon * 2)
        for i in sorted(i for y in (cy - 1, cy, cy + 1) for x in (cx - 1, cx, cx + 1) for i in grid.get((y, x), ())):
            g = rail[i]
            if abs(float(g["lat"]) - lat) > 0.3 or abs(float(g["lon"]) - lon) > 0.45 or g["ville_id"] in seen:
                continue
            seen.add(g["ville_id"])
            d = km(lat, lon, float(g["lat"]), float(g["lon"]))
            if d > BUS_CITY_NAMED_KM:
                continue
            v = villes_d.get(g["ville_id"], {})
            for label in (v.get("nom_fr", ""), v.get("nom_en", "")):
                city = slug(label)
                if city and (name == city or name.startswith(city + "-")):
                    cand = (len(city), -d, g["ville_id"], label)
                    best = max(best, cand) if best else cand
        if not best:
            continue
        _, _, vid, label = best
        if vid != b["ville_id"]:
            b["ville_id"] = vid
            moved += 1
        fr = villes_d.get(vid, {}).get("nom_fr", "")
        if fr and label != fr and b["nom_fr"].lower().startswith(label.lower()):
            b["nom_fr"] = fr + b["nom_fr"][len(label):]
            renamed += 1
    return moved, renamed


# noms administratifs donnés par Wikidata à des villes : « municipalité de Ljubljana », « Commune de Saaremaa »,
# « City Municipality of Koper », « Radeče Municipality », « Celje (Municipalité urbaine) »
ADMIN_NAME = re.compile(
    r"^(?:commune|district municipal|municipalit[ée](?: urbaine)?|(?:(?:city|urban|rural) )?municipality)\s+(?:de\s*|d['’]|of\s+)(?=\S)"
    r"|\s+(?:(?:city|urban|rural) )?municipality$|\s*\(municipalit[ée][^)]*\)$", re.I)


def clean_city_names(villes_d: dict) -> int:
    """« municipalité de Ljubljana » -> « Ljubljana » : sinon « Ljubljana » désigne la gare du même nom et non
    la ville, et les arrêts de car de la ville ne sont pas cherchés. Le nom est laissé tel quel si une autre
    ville du pays le porte déjà (« Commune de Tartu », autour de la ville de Tartu)."""
    taken = {}
    for v in villes_d.values():
        for c in ("nom_fr", "nom_en"):
            taken.setdefault((v["pays"], fold(v[c])), set()).add(v["id"])
    n = 0
    for v in villes_d.values():
        for c in ("nom_fr", "nom_en"):
            short = ADMIN_NAME.sub("", v[c]).strip()
            if short and short != v[c] and not taken.get((v["pays"], fold(short)), set()) - {v["id"]}:
                n += c == "nom_fr"
                v[c] = short
                taken.setdefault((v["pays"], fold(short)), set()).add(v["id"])
    return n


def rows_by(df: pd.DataFrame, keys) -> list[tuple]:
    """Comme df.groupby(keys), mais en listes de lignes : 40 000 groupes en une seconde au lieu de minutes."""
    groups: dict = {}
    for k, r in zip(keys, df.to_dict("records")):
        groups.setdefault(k, []).append(r)
    return sorted(groups.items(), key=lambda kv: kv[0])


def main():
    ops = sorted(os.path.basename(os.path.dirname(p)) for p in glob.glob(os.path.join(OPERATEURS_DIR, "*", "gares.csv")))
    if not ops:
        sys.exit("❌ aucun opérateur dans referentiel/operateurs/ : lancer d'abord build_gares_<op>.py")
    logging.info(f"🔗 Fusion des opérateurs : {', '.join(ops)}")
    gares = pd.concat([read(os.path.join(OPERATEURS_DIR, o, "gares.csv")).assign(operateur=o) for o in ops],
                      ignore_index=True)
    villes = pd.concat([read(os.path.join(OPERATEURS_DIR, o, "villes.csv")) for o in ops], ignore_index=True)
    codes = pd.concat([read(os.path.join(OPERATEURS_DIR, o, "codes.csv")).assign(operateur=o) for o in ops],
                      ignore_index=True)
    split = split_far_ids(gares, codes)
    codes = codes.drop(columns="operateur")

    # une gare = un id. Lignes à réunir : même objet OSM, ou second UIC (code "UIC" venu de l'objet OSM)
    # qui est l'id d'une autre gare à moins de 1 km
    group = {i: i for i in gares["id"]}

    def root(i):
        while group[i] != i:
            i = group[i]
        return i

    for _, g in gares[gares["osm_id"] != ""].groupby("osm_id"):
        for i in g["id"]:
            group[root(i)] = root(g["id"].iloc[0])
    pos = gares.drop_duplicates("id").set_index("id")
    for c in codes[codes["source"] == "UIC"].itertuples():
        other = "TN" + c.code
        if other != c.gare_id and other in pos.index and c.gare_id in pos.index:
            a, b = pos.loc[c.gare_id], pos.loc[other]
            if km(float(a["lat"]), float(a["lon"]), float(b["lat"]), float(b["lon"])) <= 1.0:
                group[root(other)] = root(c.gare_id)
    # gare jamais trouvée dans OSM (statut "gtfs") posée à moins de 150 m d'une gare trouvée : la même gare
    # sous un autre code (Basel Bad Bf : 8014431 côté allemand, 8500090 côté suisse ; Bâle Saint-Jean :
    # 8718793 à la SNCF, 8500016 en Suisse), si elle porte le même nom ou vient d'un autre opérateur
    ops = gares.groupby("id")["operateur"].agg(set)
    found_ids = set(gares.loc[gares["statut"] != "gtfs", "id"])
    grid = {}
    for r in pos[(pos["type"] == "gare") & pos.index.isin(found_ids)].itertuples():
        grid.setdefault((round(float(r.lat) * 100), round(float(r.lon) * 100)), []).append(r)
    for r in pos[(pos["type"] == "gare") & ~pos.index.isin(found_ids)].itertuples():
        la, lo = float(r.lat), float(r.lon)
        near = [(km(la, lo, float(x.lat), float(x.lon)), x.Index)
                for da in (-1, 0, 1) for do in (-1, 0, 1)
                for x in grid.get((round(la * 100) + da, round(lo * 100) + do), [])
                if fold(x.nom_fr) == fold(r.nom_fr) or fold(x.nom_gtfs) == fold(r.nom_gtfs)
                or not (ops[x.Index] & ops[r.Index])]
        near = [n for n in near if n[0] <= 0.15]
        if near:
            group[root(r.Index)] = root(min(near)[1])
    # id gardé : celui d'une ligne trouvée dans OSM, de l'opérateur du pays de la gare s'il a un UIC,
    # sinon la première ligne qui a un UIC
    remap = {}
    for _, recs in rows_by(gares, gares["id"].map(root)):
        if len({r["id"] for r in recs}) < 2:
            continue
        rows = sorted(recs, key=lambda r: r["statut"] == "gtfs")
        target = next((r for r in rows if r["uic"] and OPERATOR_COUNTRY.get(r["operateur"]) == r["pays"]), None) \
            or next((r for r in rows if r["uic"]), rows[0])
        remap.update({r["id"]: target["id"] for r in rows if r["id"] != target["id"]})
    gares["id_origine"] = gares["id"]
    gares["id"] = gares["id"].replace(remap)
    codes["gare_id"] = codes["gare_id"].replace(remap)

    merged, conflicts = [], []
    for gid, recs in rows_by(gares, gares["id"]):
        # la ligne dont l'id a été gardé d'abord, puis les lignes trouvées dans OSM
        rows = sorted(recs, key=lambda r: (r["id_origine"] != gid, r["statut"] == "gtfs"))
        # données de l'opérateur du pays de la gare, sinon de la ligne trouvée par UIC, sinon la première
        main = next((r for r in rows if OPERATOR_COUNTRY.get(r["operateur"]) == r["pays"]), None) \
            or next((r for r in rows if r["statut"] == "uic"), rows[0])
        out = {c: main.get(c, "") for c in GARES_COLUMNS}
        out["type"] = "gare" if any(r["type"] == "gare" for r in rows) else main["type"]
        out["trains"] = union(r["trains"] for r in rows)
        out["cars"] = union(r["cars"] for r in rows)
        out["operateurs"] = union(r["operateur"] for r in rows)
        for c in ("uic", "uic8", "osm_id", "wikidata", "ifopt", "code_db"):
            out[c] = out[c] or next((r[c] for r in rows if r[c]), "")
        merged.append(out)
        if len(rows) > 1:
            for r in rows:
                if r is main:
                    continue
                d = km(float(main["lat"]), float(main["lon"]), float(r["lat"]), float(r["lon"]))
                if r["ville_id"] != main["ville_id"] or d > 1.0:
                    conflicts.append({"id": gid, "nom": main["nom_fr"], "operateur_retenu": main["operateur"],
                                      "ville_retenue": main["ville_id"], "autre_operateur": r["operateur"],
                                      "autre_nom": r["nom_fr"], "autre_ville": r["ville_id"], "km": round(d, 3)})

    villes_d = {}
    for v in villes.to_dict("records"):
        if v["id"] not in villes_d or (v["lat"] and not villes_d[v["id"]]["lat"]):
            villes_d[v["id"]] = v
    merge_cities(merged, villes_d)
    logging.info(f"   {clean_city_names(villes_d)} noms de ville administratifs simplifiés")
    logging.info(f"   {attach_ports(merged, villes_d)} ports rattachés à la ville de leur gare")
    moved, renamed = attach_bus_stops(merged, villes_d)
    logging.info(f"   {moved} arrêts de bus rattachés à la ville de leur nom, {renamed} noms de ville traduits")

    # colonnes saisies à la main : conservées d'une fusion à l'autre
    manual_g = previous_manual(GARES_CSV, MANUAL_GARES)
    manual_v = previous_manual(VILLES_CSV, MANUAL_VILLES)
    for g in merged:
        g["nom_force"] = manual_g.get(g["id"], {}).get("nom_force", "")
        g["ville_nom"] = villes_d.get(g["ville_id"], {}).get("nom_fr", "")
    for v in villes_d.values():
        v["ville_parent"] = manual_v.get(v["id"], {}).get("ville_parent", "")

    cols = ["id", "type", "nom_fr", "nom_en", "nom_local", "nom_force", "uic", "uic8", "lat", "lon", "pays",
            "fuseau", "ville_id", "ville_nom", "operateurs", "trains", "cars", "statut", "osm_id", "wikidata",
            "ifopt", "code_db"]
    pd.DataFrame(merged)[cols].to_csv(GARES_CSV, sep=";", index=False, encoding="utf-8")
    pd.DataFrame(list(villes_d.values()))[VILLES_COLUMNS + ["ville_parent"]].sort_values("id").to_csv(
        VILLES_CSV, sep=";", index=False, encoding="utf-8")
    codes.drop_duplicates().sort_values(["gare_id", "source", "code"]).to_csv(CODES_CSV, sep=";", index=False,
                                                                              encoding="utf-8")
    os.makedirs(os.path.dirname(RAPPORT_CSV), exist_ok=True)
    pd.DataFrame(conflicts, columns=["id", "nom", "operateur_retenu", "ville_retenue", "autre_operateur",
                                     "autre_nom", "autre_ville", "km"]).to_csv(RAPPORT_CSV, sep=";", index=False,
                                                                                encoding="utf-8")
    multi = sum(1 for g in merged if "|" in g["operateurs"])
    logging.info(f"   {len(merged)} gares ({multi} communes à plusieurs opérateurs), {len(villes_d)} villes, "
                 f"{len(codes.drop_duplicates())} codes, {len(conflicts)} divergences à relire, "
                 f"{split} gares séparées (même id, gares éloignées)")
    print(f"\n✅ {GARES_CSV}\n   {VILLES_CSV}\n   {CODES_CSV}\n📋 {RAPPORT_CSV}")


if __name__ == "__main__":
    main()
