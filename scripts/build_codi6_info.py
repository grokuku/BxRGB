#!/usr/bin/env python3
"""Génère ``firmware/codi6/codi6.info.json`` à partir d'une compilation réelle.

Appelé par l'étage Docker ``codi6-firmware`` (Dockerfile) juste après
``arduino-cli compile``. Le fichier versionné dans le dépôt porte
``"built": false`` (aucun binaire) ; celui de l'image décrit le binaire
réellement embarqué (``built: true``, sha256, tailles, date).

Garde-fou BLOQUANT — la leçon de krakenctl s'applique : le code retour du
compilateur ne prouve rien à lui seul. On **relit la sortie** :

  * ``Global variables use N bytes`` → RAM globale (échec si > 1 600 o, soit
    78 % des 2 048 o de l'ATmega328P) ;
  * ``Sketch uses M bytes`` → flash (échec si > 89 % de 32 256 o = 28 707 o).

Une ligne absente = échec (sortie non reconnue : on n'invente pas un chiffre).

Usage :
    python3 scripts/build_codi6_info.py \
        --log build.log \
        --hex firmware/codi6/build/codi6.ino.hex \
        --base firmware/codi6/codi6.info.json \
        --out firmware/codi6/codi6.info.json

Sortie : 0 si le fichier a été écrit, 1 sinon (message sur stderr).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import re
import sys
from pathlib import Path

# Taille de référence de l'ATmega328P (UNO) — miroir de firmware/codi6/README.md
RAM_LIMIT_BYTES = 2048
FLASH_LIMIT_BYTES = 32256
RAM_MAX_BYTES = 1600        # 78 % de 2 048 o
FLASH_MAX_PCT = 89          # 89 % de 32 256 o = 28 707 o

_RAM_RE = re.compile(r"Global variables use\s+(\d+)\s+bytes")
_FLASH_RE = re.compile(r"Sketch uses\s+(\d+)\s+bytes")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_compile_log(text: str):
    """Extrait ``(ram_bytes, flash_bytes)`` de la sortie d'arduino-cli.

    Returns:
        ``(ram, flash, error)`` — ``error`` est un message si l'une des deux
        mesures manque (dernière occurrence retenue : le compilateur répète
        parfois le bilan).
    """
    ram = _RAM_RE.findall(text)
    flash = _FLASH_RE.findall(text)
    missing = []
    if not ram:
        missing.append("« Global variables use N bytes » (RAM globale)")
    if not flash:
        missing.append("« Sketch uses N bytes » (taille flash)")
    if missing:
        return None, None, ("sortie de compilation non reconnue : "
                            + ", ".join(missing))
    return int(ram[-1]), int(flash[-1]), None


def build_info(base: dict, log_text: str, hex_path: Path, source_path: Path,
               ram_max: int = RAM_MAX_BYTES, flash_max_pct: int = FLASH_MAX_PCT):
    """Construit le dictionnaire ``codi6.info.json`` de l'image.

    Returns:
        ``(info, error)`` — ``info`` est ``None`` si un garde-fou tombe.
    """
    ram, flash, error = parse_compile_log(log_text)
    if error:
        return None, error
    flash_max = FLASH_LIMIT_BYTES * flash_max_pct // 100
    problems = []
    if ram > ram_max:
        problems.append(
            f"RAM globale {ram} o > {ram_max} o "
            f"({ram_max * 100 // RAM_LIMIT_BYTES} % de {RAM_LIMIT_BYTES} o)")
    if flash > flash_max:
        problems.append(
            f"flash {flash} o > {flash_max} o "
            f"({flash_max_pct} % de {FLASH_LIMIT_BYTES} o)")
    if not hex_path.is_file():
        problems.append(f"binaire absent : {hex_path}")
    elif hex_path.stat().st_size == 0:
        problems.append(f"binaire vide : {hex_path}")
    if problems:
        return None, "garde-fou firmware CODI6 : " + " ; ".join(problems)

    info = {key: value for key, value in (base or {}).items()
            if key != "note"}
    info.update({
        "built": True,
        "sha256": _sha256(hex_path),
        "built_at": datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
        "ram_bytes": ram,
        "flash_bytes": flash,
        "source_sha256": _sha256(source_path) if source_path.is_file() else None,
        "estimates": {
            "ram_bytes": ram,
            "ram_limit": RAM_LIMIT_BYTES,
            "ram_budget_pct": round(ram * 100 / RAM_LIMIT_BYTES, 1),
            "flash_bytes": flash,
            "flash_limit": FLASH_LIMIT_BYTES,
            "flash_budget_pct": round(flash * 100 / FLASH_LIMIT_BYTES, 1),
        },
    })
    return info, None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--log", required=True,
                        help="sortie combinée d'arduino-cli compile")
    parser.add_argument("--hex", required=True, help="chemin du .hex produit")
    parser.add_argument("--base", required=True,
                        help="codi6.info.json du dépôt (métadonnées versionnées)")
    parser.add_argument("--out", required=True, help="fichier JSON à écrire")
    parser.add_argument("--source", default="firmware/codi6/codi6.ino",
                        help="sketch source (sha256_source)")
    parser.add_argument("--ram-max", type=int, default=RAM_MAX_BYTES)
    parser.add_argument("--flash-max-pct", type=int, default=FLASH_MAX_PCT)
    args = parser.parse_args(argv)

    try:
        log_text = Path(args.log).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"❌ sortie de compilation illisible : {exc}", file=sys.stderr)
        return 1
    try:
        base = json.loads(Path(args.base).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"❌ {args.base} illisible : {exc}", file=sys.stderr)
        return 1

    info, error = build_info(base, log_text, Path(args.hex),
                             Path(args.source), args.ram_max,
                             args.flash_max_pct)
    if error:
        print(f"❌ {error}", file=sys.stderr)
        return 1

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n",
                   encoding="utf-8")
    print(f"✅ {out} : {info['flash_bytes']} o de flash, "
          f"{info['ram_bytes']} o de RAM, sha256 {info['sha256'][:12]}…")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
