#!/usr/bin/env python3
"""
aura_probe.py — SONDE EN LECTURE SEULE du contrôleur ASUS Aura de la carte mère.

À lancer DANS le container qui exécute BxRGB (celui qui voit ``/dev/hidraw*``
et ``/sys/class/hidraw``), où le contrôleur ``0b05:18f3`` est visible :

    docker exec bxrgb python3 /app/tools/aura_probe.py
    # ou, depuis la racine du dépôt sur une machine qui voit le matériel :
    sudo python3 tools/aura_probe.py

Dépendances : stdlib Python 3.8+ uniquement (rien à installer).

⚠ AUCUNE ÉCRITURE DE CONFIGURATION : ce script n'écrit JAMAIS sur le
contrôleur. Il n'émet que les DEUX requêtes d'identification prévues par le
protocole (``EC 82`` firmware et ``EC B0`` table de configuration, trames de
65 octets, report id ``0xEC``) et lit leurs réponses. Aucun opcode d'état
(mode, couleur, commit NVRAM, mode direct) n'apparaît dans ce fichier : la
carte mère n'est donc pas modifiée, même si quelque chose se passe mal.

Ce que la sonde affiche :
  * tous les nœuds ``/dev/hidrawN`` vus dans ``/sys/class/hidraw`` (nom,
    ``HID_ID``, ``HID_NAME``, interface), et ceux qui matchent ``0b05:18f3`` ;
  * pour CHAQUE candidat : le résultat de la sonde ``EC B0`` (réponse
    ``EC 30`` attendue), le firmware lu par ``EC 82``, la table brute en hex ;
  * la topologie décodée : ``reply[6]`` = canaux ARGB, ``reply[31]`` = LED
    du canal carte (soudées + headers 12 V), ``reply[33]`` = headers 12 V ⇒
    « N canal(s) ARGB · N LED soudées · N header(s) 12 V » ;
  * le nœud ÉLU : le contrôleur expose DEUX interfaces HID et UNE SEULE
    accepte les écritures — c'est celui qui répond ``EC 30``.

Options : ``--json`` (rapport machine), ``--timeout`` (secondes, 0.4 par
défaut), ``--sysfs`` / ``--dev`` (racines de test).

Codes de sortie : 0 = un contrôleur a répondu, 1 = échec (avec la cause).
"""

import argparse
import json
import os
import select
import sys
import time
from pathlib import Path

# ── Constantes du protocole (miroir de ballistix/aura.py) ────────────
AURA_VID = 0x0B05
AURA_PID = 0x18F3
REPORT_ID = 0xEC
PACKET_LEN = 65

OP_FIRMWARE = 0x82      # EC 82 → EC 02 + 16 octets ASCII
OP_CONFIG = 0xB0        # EC B0 → EC 30 + table de configuration

REPLY_FIRMWARE = 0x02
REPLY_CONFIG = 0x30
CONFIG_ARGB_CHANNELS = 6      # reply[6]
CONFIG_MAINBOARD_LEDS = 31    # reply[31]
CONFIG_RGB12V_HEADERS = 33    # reply[33]
CONFIG_MIN_LEN = 34
MAX_ARGB_CHANNELS = 8

GEN1_FW_PREFIX = "AULA3-AR32"


# ═══════════════════════════════════════════════════════════════════
# Énumération sysfs (lecture seule)
# ═══════════════════════════════════════════════════════════════════

def _parse_uevent(path):
    """Lit un ``uevent`` sysfs en ``{clé: valeur}`` (jamais d'exception)."""
    try:
        content = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    info = {}
    for line in content.splitlines():
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        info[key.strip()] = value.strip()
    return info


def enumerate_nodes(sysfs_root, dev_root):
    """Liste tous les nœuds hidraw avec leurs métadonnées sysfs."""
    entries = []
    root = Path(sysfs_root)
    try:
        names = sorted(p.name for p in root.iterdir())
    except OSError as exc:
        return entries, "sysfs illisible (%s) : %s" % (root, exc)
    for name in names:
        if not name.startswith("hidraw"):
            continue
        uevent = root / name / "device" / "uevent"
        info = _parse_uevent(uevent)
        hid_id = info.get("HID_ID", "")
        parts = hid_id.split(":")
        vendor = product = None
        if len(parts) == 3:
            try:
                vendor = int(parts[1], 16)
                product = int(parts[2], 16)
            except ValueError:
                vendor = product = None
        phys = info.get("HID_PHYS", "")
        interface = phys.rsplit("/", 1)[-1] if "/" in phys else ""
        entries.append({
            "name": name,
            "node": str(Path(dev_root) / name),
            "sysfs": str(uevent),
            "hid_id": hid_id,
            "vendor": vendor,
            "product": product,
            "is_aura": vendor == AURA_VID and product == AURA_PID,
            "hid_name": info.get("HID_NAME", ""),
            "phys": phys,
            "interface": interface if interface.startswith("input") else "",
        })
    return entries, None


# ═══════════════════════════════════════════════════════════════════
# Requêtes (les DEUX seules trames que ce script émet)
# ═══════════════════════════════════════════════════════════════════

def query_frame(opcode):
    """Trame de requête : ``EC <opcode>`` + 63 octets nuls."""
    payload = bytearray(PACKET_LEN)
    payload[0] = REPORT_ID
    payload[1] = opcode & 0xFF
    return bytes(payload)


def _drain(fd):
    """Vide les rapports en attente (réponse en retard d'une requête)."""
    while True:
        try:
            ready, _, _ = select.select([fd], [], [], 0)
        except (OSError, ValueError):
            return
        if not ready:
            return
        try:
            if not os.read(fd, PACKET_LEN):
                return
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            return


def request(node, frame, timeout):
    """Écrit UNE trame de requête et lit la réponse.

    Returns: ``{"ok": bool, "reply": bytes, "error": str|None}``.
    """
    fd = None
    try:
        try:
            fd = os.open(node, os.O_RDWR | os.O_NONBLOCK)
        except PermissionError as exc:
            return {"ok": False, "reply": b"",
                    "error": "permission refusée (%s) — lancer en root" % exc}
        except FileNotFoundError:
            return {"ok": False, "reply": b"", "error": "nœud introuvable"}
        except OSError as exc:
            return {"ok": False, "reply": b"",
                    "error": "ouverture impossible : %s" % exc}
        _drain(fd)
        try:
            written = os.write(fd, frame)
        except OSError as exc:
            return {"ok": False, "reply": b"",
                    "error": "écriture refusée : %s" % exc}
        if written != PACKET_LEN:
            return {"ok": False, "reply": b"",
                    "error": "écriture partielle (%s/%s octets)"
                             % (written, PACKET_LEN)}
        deadline = time.monotonic() + max(0.01, float(timeout))
        reply = b""
        while time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                ready, _, _ = select.select([fd], [], [], remaining)
            except (OSError, ValueError):
                break
            if not ready:
                break
            try:
                chunk = os.read(fd, PACKET_LEN)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError as exc:
                return {"ok": False, "reply": b"",
                        "error": "lecture impossible : %s" % exc}
            if not chunk:
                break
            reply += chunk
            if len(reply) >= PACKET_LEN:
                break
        if not reply:
            return {"ok": False, "reply": b"",
                    "error": "aucune réponse en %d ms" % int(timeout * 1000)}
        return {"ok": True, "reply": reply[:PACKET_LEN], "error": None}
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def decode_firmware(reply):
    """``EC 02`` + 16 octets ASCII → chaîne firmware (ou None)."""
    if not reply or len(reply) < 3 or reply[1] != REPLY_FIRMWARE:
        return None
    text = bytes(reply[2:18]).split(b"\x00", 1)[0].decode("ascii", "replace")
    return text.strip() or None


def decode_config(reply):
    """Réponse ``EC 30`` → topologie + table brute (jamais d'exception)."""
    result = {"ok": False, "reply_id": None, "table_hex": "", "table": [],
              "argb_channels": None, "mainboard_leds": None,
              "onboard_leds": None, "rgb12v_headers": None, "error": None}
    if not reply or len(reply) < CONFIG_MIN_LEN:
        result["error"] = ("réponse trop courte (%s octets, %s requis)"
                           % (len(reply) if reply else 0, CONFIG_MIN_LEN))
        return result
    result["reply_id"] = reply[1]
    if reply[1] != REPLY_CONFIG:
        result["error"] = ("réponse 0x%02X (attendu 0x%02X)"
                           % (reply[1], REPLY_CONFIG))
        return result
    table = list(reply[4:64])
    result["table"] = table
    result["table_hex"] = bytes(table).hex()
    argb = int(reply[CONFIG_ARGB_CHANNELS])
    mainboard = int(reply[CONFIG_MAINBOARD_LEDS])
    headers = int(reply[CONFIG_RGB12V_HEADERS])
    if argb > MAX_ARGB_CHANNELS:
        result["error"] = ("réponse malformée : %d canaux ARGB (> %d)"
                           % (argb, MAX_ARGB_CHANNELS))
        return result
    if headers > mainboard:
        headers = 0
    result.update({
        "ok": True,
        "argb_channels": argb,
        "mainboard_leds": mainboard,
        "onboard_leds": max(0, mainboard - headers),
        "rgb12v_headers": headers,
    })
    return result


def probe_node(node, timeout):
    """Sonde UN nœud : EC B0 (topologie) puis EC 82 (firmware). Lecture seule."""
    result = {"node": node, "responded": False, "is_aura": False,
              "firmware": None, "config": None, "table_hex": "",
              "argb_channels": None, "mainboard_leds": None,
              "onboard_leds": None, "rgb12v_headers": None, "error": None}
    response = request(node, query_frame(OP_CONFIG), timeout)
    if not response["ok"]:
        result["error"] = response["error"]
        return result
    result["responded"] = True
    decoded = decode_config(response["reply"])
    result["config"] = decoded
    result["table_hex"] = decoded["table_hex"]
    if not decoded["ok"]:
        result["error"] = decoded["error"]
        return result
    result.update({
        "is_aura": True,
        "argb_channels": decoded["argb_channels"],
        "mainboard_leds": decoded["mainboard_leds"],
        "onboard_leds": decoded["onboard_leds"],
        "rgb12v_headers": decoded["rgb12v_headers"],
    })
    # Le firmware est FACULTATIF : un échec de EC 82 n'invalide pas la sonde.
    firmware = request(node, query_frame(OP_FIRMWARE), timeout)
    if firmware["ok"]:
        result["firmware"] = decode_firmware(firmware["reply"])
    return result


# ═══════════════════════════════════════════════════════════════════
# Rapport
# ═══════════════════════════════════════════════════════════════════

def _hex_table(table):
    """Table brute en hexadécimal, par paquets de 16 octets."""
    raw = bytes(table)
    lines = []
    for offset in range(0, len(raw), 16):
        chunk = raw[offset:offset + 16]
        lines.append("    %04x  %s" % (offset, " ".join("%02x" % b for b in chunk)))
    return "\n".join(lines)


def build_report(sysfs_root, dev_root, timeout):
    """Construit le rapport complet de la sonde (aucune écriture d'état)."""
    nodes, sysfs_error = enumerate_nodes(sysfs_root, dev_root)
    candidates = [entry for entry in nodes if entry["is_aura"]]
    probed = [probe_node(entry["node"], timeout) for entry in candidates]
    elected = next((item["node"] for item in probed if item["is_aura"]), None)
    chosen = next((item for item in probed if item["node"] == elected), None)

    error = None
    if sysfs_error:
        error = sysfs_error
    elif not nodes:
        error = ("aucun nœud /dev/hidraw visible (contrôleur absent du "
                 "container, ou /sys/class/hidraw non monté)")
    elif not candidates:
        error = ("aucun contrôleur 0b05:18f3 parmi %d nœud(s) hidraw "
                 "— voir la liste ci-dessus" % len(nodes))
    elif not elected:
        error = ("les nœuds candidats n'ont pas répondu EC 30 "
                 "(droits, contrôleur occupé, ou protocole différent)")

    return {
        "read_only": True,
        "sysfs": str(sysfs_root),
        "dev": str(dev_root),
        "timeout_ms": int(timeout * 1000),
        "nodes": nodes,
        "candidates": [entry["node"] for entry in candidates],
        "probed": probed,
        "elected": elected,
        "firmware": chosen["firmware"] if chosen else None,
        "topology": ({
            "argb_channels": chosen["argb_channels"],
            "onboard_leds": chosen["onboard_leds"],
            "rgb12v_headers": chosen["rgb12v_headers"],
            "mainboard_leds": chosen["mainboard_leds"],
        } if chosen else None),
        "table_hex": chosen["table_hex"] if chosen else "",
        "error": error,
    }


def render(report):
    """Rapport lisible (français)."""
    out = []
    out.append("══ SONDE ASUS AURA (LECTURE SEULE) ══")
    out.append("Aucune écriture de configuration : seules les requêtes "
               "EC 82 / EC B0 sont émises.")
    out.append("sysfs : %s   dev : %s   timeout : %d ms"
               % (report["sysfs"], report["dev"], report["timeout_ms"]))
    out.append("")
    out.append("1) Nœuds hidraw vus (%d)" % len(report["nodes"]))
    if not report["nodes"]:
        out.append("   (aucun)")
    for entry in report["nodes"]:
        tag = "  ← CANDIDAT 0b05:18f3" if entry["is_aura"] else ""
        out.append("   • %s  %s  %s%s%s"
                   % (entry["name"], entry["hid_id"] or "HID_ID=?",
                      entry["hid_name"] or "(sans nom)",
                      ("  [" + entry["interface"] + "]")
                      if entry["interface"] else "",
                      tag))
        if entry["phys"]:
            out.append("       phys : %s" % entry["phys"])
    out.append("")
    out.append("2) Sonde des candidats (%d)" % len(report["candidates"]))
    if not report["candidates"]:
        out.append("   (aucun candidat)")
    for item in report["probed"]:
        if item["responded"] and item["is_aura"]:
            out.append("   • %s : EC B0 → EC 30 ✓" % item["node"])
        elif item["responded"]:
            out.append("   • %s : a répondu mais pas EC 30 (%s)"
                       % (item["node"], item["error"]))
        else:
            out.append("   • %s : ✗ %s" % (item["node"], item["error"]))
        if item["is_aura"]:
            out.append("       firmware (EC 82) : %s"
                       % (item["firmware"] or "non lu / réponse inexploitable"))
            out.append("       table brute (reply[4..63]) : %s"
                       % item["table_hex"])
    out.append("")
    out.append("3) Nœud ÉLU (celui qui accepte les écritures)")
    if report["elected"]:
        out.append("   %s — seul nœud à répondre EC 30" % report["elected"])
    else:
        out.append("   aucun")
    out.append("")
    out.append("4) Topologie décodée")
    topo = report["topology"]
    if topo:
        out.append("   %d canal(aux) ARGB · %d LED soudées · "
                   "%d header(s) RGB 12V   (total canal carte : %d)"
                   % (topo["argb_channels"], topo["onboard_leds"],
                      topo["rgb12v_headers"], topo["mainboard_leds"]))
        out.append("   offsets : reply[6]=%d  reply[31]=%d  reply[33]=%d"
                   % (topo["argb_channels"], topo["mainboard_leds"],
                      topo["rgb12v_headers"]))
        fw = report["firmware"] or ""
        if fw.startswith(GEN1_FW_PREFIX):
            out.append("   numérotation d'effet : firmware %s… → ARGB i = "
                       "canal i, carte = canal %d"
                       % (GEN1_FW_PREFIX, topo["argb_channels"]))
        else:
            out.append("   numérotation d'effet : carte = canal 0, "
                       "ARGB i = canal i+1")
    else:
        out.append("   (indisponible)")
    if report["table_hex"]:
        out.append("")
        out.append("5) Table brute (reply offsets 4..63) pour vérification")
        out.append(_hex_table(bytearray.fromhex(report["table_hex"])))
    if report["error"]:
        out.append("")
        out.append("⚠ %s" % report["error"])
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Sonde en LECTURE SEULE du contrôleur ASUS Aura "
                    "(HID 0b05:18f3) de la carte mère.")
    parser.add_argument("--sysfs", default="/sys/class/hidraw",
                        help="racine sysfs des nœuds hidraw")
    parser.add_argument("--dev", default="/dev",
                        help="racine des nœuds /dev/hidrawN")
    parser.add_argument("--timeout", type=float, default=0.4,
                        help="attente d'une réponse par requête (s)")
    parser.add_argument("--json", action="store_true",
                        help="rapport JSON (machine)")
    args = parser.parse_args(argv)

    report = build_report(args.sysfs, args.dev, args.timeout)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(render(report))
    return 0 if report["elected"] else 1


if __name__ == "__main__":
    sys.exit(main())
