#!/usr/bin/env python3
"""
Assemble les tracés de tous les opérateurs (traces/sortie/<OP>/gares/) pour le front.

Une même gare peut avoir un fichier chez plusieurs opérateurs (Paris Nord : SNCF et Eurostar) : les
fichiers sont fusionnés, pas écrasés.

    python traces/publier.py              copie dans le front local (trainnomad-react/public/traces/)
    python traces/publier.py --release    prépare aussi traces/release/ pour la Release traces-latest :
                                            traces.tar.gz   tous les tracés fusionnés, téléchargé par le
                                                            front à chaque build (scripts/fetch-traces.mjs)
                                            <OP>.zip        le dossier sortie/<OP>, repris par le workflow
                                                            « Tracés » pour ne calculer que les nouveautés
    python traces/publier.py --release --sans-front        (workflow : pas de front à côté)
"""
import argparse
import csv
import glob
import io
import json
import os
import sys
import tarfile
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
SORTIE_DIR = os.path.join(ROOT, "sortie")
RELEASE_DIR = os.path.join(ROOT, "release")
FRONT_DIR = os.path.normpath(os.path.join(ROOT, "..", "..", "..", "trainnomad-react"))


def operators() -> list:
    if not os.path.isdir(SORTIE_DIR):
        return []
    return sorted(op for op in os.listdir(SORTIE_DIR) if os.path.isdir(os.path.join(SORTIE_DIR, op, "gares")))


def site_ids() -> dict:
    """{id de la gare dans le référentiel: id utilisé par le moteur et le site}, pour les gares où ils diffèrent.
    Le moteur nomme une gare par son UIC (Warszawa Zachodnia : TN5103350 dans gares.csv, UIC 5100067) : sans cette
    traduction le site cherchait TN5100067.json, absent, et traçait Varsovie - Cracovie en trait droit."""
    with open(os.path.join(ROOT, "..", "referentiel", "gares.csv"), encoding="utf-8-sig", newline="") as f:
        return {g["id"]: "TN" + g["uic"] for g in csv.DictReader(f, delimiter=";")
                if g["uic"] and g["id"] != "TN" + g["uic"]}


def reverse_polyline(encoded: str) -> str:
    """Même tracé (« encoded polyline ») parcouru dans l'autre sens."""
    values, value, shift = [], 0, 0
    for ch in encoded:
        byte = ord(ch) - 63
        value |= (byte & 0x1F) << shift
        shift += 5
        if byte < 0x20:
            values.append(~(value >> 1) if value & 1 else value >> 1)
            value = shift = 0
    lat = lon = 0
    points = []
    for dlat, dlon in zip(values[::2], values[1::2]):
        lat, lon = lat + dlat, lon + dlon
        points.append((lat, lon))
    out, last = [], (0, 0)
    for p in reversed(points):
        for new, old in zip(p, last):
            v = (new - old) << 1
            v = ~v if new < old else v
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1F)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        last = p
    return "".join(out)


def for_site(merged: dict) -> dict:
    """Tracés rangés sous les identifiants du site, chacun chez la gare d'identifiant inférieur (a < b)."""
    ids = site_ids()
    out = {}
    for a, station in merged.items():
        for b, variants in station.items():
            na, nb = ids.get(a, a), ids.get(b, b)
            if (a < b) != (na < nb):
                na, nb = nb, na
                variants = {k: {**v, "pts": reverse_polyline(v["pts"])} for k, v in variants.items()}
            out.setdefault(na, {}).setdefault(nb, {}).update(variants)
    return out


def merge() -> dict:
    """{gare: {gare d'arrivée: {variante: tracé}}}, tous opérateurs confondus."""
    merged = {}
    for op in operators():
        files = glob.glob(os.path.join(SORTIE_DIR, op, "gares", "*.json"))
        for path in files:
            gid = os.path.splitext(os.path.basename(path))[0]
            with open(path, encoding="utf-8") as f:
                station = merged.setdefault(gid, {})
                for dest, variants in json.load(f).items():
                    station.setdefault(dest, {}).update(variants)
        print(f"   {op} : {len(files)} fichiers")
    return for_site(merged)


def dump(station: dict) -> bytes:
    return json.dumps(station, separators=(",", ":")).encode("utf-8")


def write_front(merged: dict, front: str):
    out_dir = os.path.join(front, "public", "traces")
    os.makedirs(out_dir, exist_ok=True)
    for old in glob.glob(os.path.join(out_dir, "*.json")):
        os.remove(old)
    size = 0
    for gid, station in merged.items():
        data = dump(station)
        with open(os.path.join(out_dir, f"{gid}.json"), "wb") as f:
            f.write(data)
        size += len(data)
    print(f"✅ {len(merged)} fichiers, {size / 1e6:.1f} Mo -> {out_dir}")


def write_release(merged: dict):
    os.makedirs(RELEASE_DIR, exist_ok=True)
    for old in glob.glob(os.path.join(RELEASE_DIR, "*")):
        os.remove(old)
    # tracés fusionnés : les fichiers à la racine de l'archive
    path = os.path.join(RELEASE_DIR, "traces.tar.gz")
    with tarfile.open(path, "w:gz") as tar:
        for gid in sorted(merged):
            data = dump(merged[gid])
            info = tarfile.TarInfo(f"{gid}.json")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    print(f"✅ {path} ({os.path.getsize(path) / 1e6:.1f} Mo)")
    # état de chaque opérateur
    for op in operators():
        path = os.path.join(RELEASE_DIR, f"{op}.zip")
        base = os.path.join(SORTIE_DIR, op)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for folder, _, files in os.walk(base):
                for name in files:
                    full = os.path.join(folder, name)
                    z.write(full, os.path.relpath(full, base).replace(os.sep, "/"))
        print(f"   {path} ({os.path.getsize(path) / 1e6:.1f} Mo)")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--front", default=FRONT_DIR, help="dossier du front (trainnomad-react)")
    parser.add_argument("--release", action="store_true", help="prépare traces/release/ (Release traces-latest)")
    parser.add_argument("--sans-front", action="store_true", help="ne copie pas dans le front")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    merged = merge()
    if not merged:
        sys.exit(f"❌ aucun tracé dans {SORTIE_DIR}")
    if not args.sans_front:
        if not os.path.isdir(os.path.join(args.front, "public")):
            sys.exit(f"❌ dossier introuvable : {os.path.join(args.front, 'public')} (ou --sans-front)")
        write_front(merged, args.front)
    if args.release:
        write_release(merged)


if __name__ == "__main__":
    main()
