#!/usr/bin/env python3
"""
ballistix/aura.py — contrôleur ASUS Aura de la carte mère (HID ``0b05:18f3``).

La carte mère ASUS (TUF Gaming X570-PLUS ici) expose un contrôleur RGB
branché en USB HID : ``0b05:18f3``, génération « Gen1 X570/Z490 ». Ce
module le pilote **en stdlib pure** (``os.open``/``os.write``/``os.read``
+ ``select`` sur ``/dev/hidrawN``) : NI binaire Rust, NI ``hidapi``, aucune
nouvelle dépendance.

Protocole (voir docs archivées : zerorgb ``asus-aura-usb.md`` §2-4,
openchroma ``asus-aura.md``, OpenRGB ``AsusAuraUSBController``)
--------------------------------------------------------------
  * report id **``0xEC``** à l'octet 0, trame de **65 octets** (id + 64 de
    payload), dans les deux sens ;
  * ``EC 82`` → réponse ``EC 02`` + 16 octets ASCII (firmware) ;
  * ``EC B0`` → réponse ``EC 30`` + table de configuration ;
    ``reply[6]`` = nombre de canaux ARGB, ``reply[31]`` = nombre de LED du
    canal « mainboard » (soudées **+** headers 12 V), ``reply[33]`` =
    nombre de headers RGB 12 V (chacun compté comme UNE LED dans le total
    de ``reply[31]``) ;
  * ``EC 35`` mode d'effet d'un canal ; ``EC 36`` couleurs (masque 16 bits
    + R,G,B par « slot ») ; ``EC 3F 55`` commit NVRAM ; ``EC 40`` mode
    direct (**NON utilisé** : on reste en mode effet, une seule trame par
    réglage, aucune boucle ni coût CPU) ;
  * le contrôleur expose **2 interfaces HID** et une seule accepte les
    écritures : on l'élit par la sonde ``EC B0`` (réponse ``EC 30``),
    jamais par le seul couple VID:PID.

Modèle (miroir de ``ballistix/codi6.py`` et ``ballistix/kraken.py``)
--------------------------------------------------------------------
  * **Aucun readback d'état** : le contrôleur ne renvoie pas son mode ni
    ses couleurs courantes. La RÉFÉRENCE est la section ``aura`` de
    ``config.json``, l'état « courant » vit en mémoire ici (``_settings``).
    On ne prétend JAMAIS qu'un réglage est appliqué : « écrit » signifie
    « trames écrites sur ``/dev/hidrawN`` sans erreur » — le contrôleur
    n'acquitte rien (``acknowledged: false``) ;
  * **limite structurante** : en mode « effet », les LED soudées de la
    carte ET les headers RGB 12 V sont UN SEUL canal (canal 0). Seul un
    header ARGB Gen2 est un canal distinct. Impossible de les éteindre
    séparément ;
  * **sémantique des modes** : un mode dynamique (respiration / cycle /
    arc-en-ciel) s'applique à TOUS les canaux ; seul ``static`` est
    ciblable canal par canal, et ``off`` éteint tout ;
  * persistance : une coupure d'alimentation peut faire revenir le
    « rainbow » d'usine → la référence est ré-appliquée au démarrage
    (gratuit, une trame) ; le commit NVRAM (``EC 3F``) est **explicite**
    seulement (usure de la flash du contrôleur) ;
  * tout est tolérant à l'absence de matériel : aucune fonction ne lève,
    et rien ne bloque au démarrage (contrainte CI : ``/api/status`` doit
    répondre en ≤ 15 s sans ``/dev/hidraw``).

Points d'injection (pour les tests) : ``HIDRAW_SYSFS`` / ``DEV_ROOT``
(énumération sysfs) et ``_hidraw_request`` (SEUL point d'E/S matériel :
ouvre, écrit une trame, lit une réponse, ferme).
"""

import copy
import logging
import os
import select
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

_logger = logging.getLogger(__name__)

# ── Constantes matérielles / protocole ──────────────────────────────
AURA_VID = 0x0B05             # ASUSTeK Computer Inc.
AURA_PID = 0x18F3             # contrôleur Aura « Gen1 X570/Z490 »
REPORT_ID = 0xEC              # report id HID (octet 0, écriture ET lecture)
PACKET_LEN = 65               # id + 64 octets de payload

OP_FIRMWARE = 0x82            # requête firmware (lecture seule)
OP_CONFIG = 0xB0              # requête table de configuration (lecture seule)
OP_EFFECT = 0x35              # mode d'effet d'un canal
OP_COLOR = 0x36               # couleurs (masque 16 bits + RGB par slot)
OP_COMMIT = 0x3F              # commit NVRAM (option explicite seulement)
OP_DIRECT = 0x40              # mode direct — NON utilisé (aucun flux par LED)

REPLY_FIRMWARE = 0x02         # réponse à EC 82
REPLY_CONFIG = 0x30           # réponse à EC B0

# Offsets dans la RÉPONSE ``EC 30`` (le report id est à l'offset 0).
CONFIG_ARGB_CHANNELS = 6      # nombre de canaux ARGB (table[0x02])
CONFIG_MAINBOARD_LEDS = 31    # LED du canal carte (soudées + headers 12 V)
CONFIG_RGB12V_HEADERS = 33    # nombre de headers RGB 12 V
CONFIG_MIN_LEN = 34           # il faut au moins lire l'offset 33
MAX_ARGB_CHANNELS = 8         # au-delà : réponse malformée (règle OpenRGB)
# Le masque de la trame EC 36 est sur 16 bits (offsets 2-3) : les indices de
# « slot » utilisables sont donc 0..15, même si 20 triplets RVB tiennent
# dans la trame (60 octets de données couleur).
MAX_COLOR_SLOTS = 16
COLOR_DATA_OFFSET = 5         # 5 + 3*k = R,G,B du slot k
COMMIT_MAGIC = 0x55           # EC 3F 55

# Trame d'init « gen1 » : offsets 0..4 = EC 52 53 00 01, sans réponse.
# Provenance : le driver de référence (OpenRGB) l'envoie une fois après
# l'identification sur la classe « mainboard ». Sa signification n'est pas
# établie (cf. zerorgb §3.4 « [UNCERTAIN] ») et elle est documentée comme
# inoffensive. Elle n'est JAMAIS envoyée par la sonde en lecture seule.
GEN1_INIT = (0x52, 0x53, 0x00, 0x01)
SEND_GEN1_INIT = True         # coupable en test / si un effet indésirable

# Préfixe de firmware de la génération « AR32 » : la numérotation des
# canaux d'effet y est différente (cf. zerorgb §3.3 point 5).
GEN1_FW_PREFIX = "AULA3-AR32"

# ── Réglages de transport ───────────────────────────────────────────
RESPONSE_TIMEOUT = 0.4        # attente d'une réponse EC 30 / EC 02 (s)
DETECT_CACHE_SECONDS = 5.0    # durée de validité du résultat de sonde (s)
IDENTIFY_SECONDS = 8.0        # durée du test d'identification d'une zone (s)
IDENTIFY_COLOR = [255, 0, 0]  # rouge

HIDRAW_SYSFS = Path("/sys/class/hidraw")   # racine sysfs des nœuds hidraw
DEV_ROOT = Path("/dev")                    # racine des nœuds /dev/hidrawN

# ── Modes (miroir de ballistix/config.py:AURA_MODES) ────────────────
# Opcodes EC 35 : 0x00 off, 0x01 static, 0x02 breathing, 0x03 flashing,
# 0x04 spectrum cycle, 0x05 rainbow, 0xFF direct.
AURA_MODES = ("off", "static", "breathing", "cycle", "rainbow")
DYNAMIC_MODES = ("breathing", "cycle", "rainbow")
MODE_IDS = {
    "off": 0x00,
    "static": 0x01,
    "breathing": 0x02,
    "flashing": 0x03,   # opcode documenté, non exposé dans l'UI
    "cycle": 0x04,
    "rainbow": 0x05,
}
MODE_ID_DIRECT = 0xFF

# ── État du lien (protégé par _lock) ────────────────────────────────
# RLock : _run_frames() tient le verrou pendant qu'il appelle
# _hidraw_request(), qui peut à son tour passer par la sonde.
_lock = threading.RLock()
_detect_cache: Optional[dict] = None
_detect_cache_at: float = 0.0
_init_done: set = set()       # nœuds ayant déjà reçu la trame d'init gen1
_last_push: Optional[dict] = None

# ── État mémoire (protégé par _state_lock) ──────────────────────────
_state_lock = threading.RLock()
_settings: Optional[dict] = None

# ── Test d'identification : une seule minuterie à la fois ───────────
_identify_lock = threading.Lock()
_identify_timer: Optional[threading.Timer] = None


# ═══════════════════════════════════════════════════════════════════
# Disponibilité / énumération / détection
# ═══════════════════════════════════════════════════════════════════

def aura_available() -> bool:
    """``True`` si le système expose au moins un nœud ``/dev/hidraw*``.

    Jamais d'exception, aucun accès au matériel (simple lecture de
    répertoire) : c'est la réponse à « ce module peut-il parler à un
    contrôleur ici ? ».
    """
    try:
        return any(DEV_ROOT.glob("hidraw*"))
    except OSError:  # pragma: no cover - /dev illisible
        return False


def _parse_uevent(path: Path) -> Dict[str, str]:
    """Lit un fichier ``uevent`` sysfs en ``{clé: valeur}`` (jamais d'exception)."""
    content = ""
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    info: Dict[str, str] = {}
    for line in content.splitlines():
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        info[key.strip()] = value.strip()
    return info


def _interface_from_phys(phys: str) -> str:
    """``usb-0000:05:00.3-4/input2`` → ``input2`` (nom d'interface HID)."""
    if not phys:
        return ""
    tail = phys.rsplit("/", 1)[-1]
    return tail if tail.startswith("input") else ""


def aura_candidates() -> List[dict]:
    """Nœuds ``/dev/hidrawN`` dont le ``HID_ID`` sysfs matche ``0b05:18f3``.

    Lecture seule (fichiers ``/sys/class/hidraw/hidrawN/device/uevent``).
    Retourne une liste de dicts ``{"node", "sysfs", "hid_id", "name",
    "phys", "uniq", "interface"}`` — vide si rien ne correspond ou si
    sysfs est absent (aucun matériel, container sans ``/sys``).
    """
    entries: List[dict] = []
    try:
        names = sorted(entry.name for entry in HIDRAW_SYSFS.iterdir())
    except OSError:
        return entries
    for name in names:
        if not name.startswith("hidraw"):
            continue
        uevent_path = HIDRAW_SYSFS / name / "device" / "uevent"
        info = _parse_uevent(uevent_path)
        hid_id = info.get("HID_ID", "")
        parts = hid_id.split(":")
        if len(parts) != 3:
            continue
        try:
            vendor = int(parts[1], 16)
            product = int(parts[2], 16)
        except ValueError:
            continue
        if vendor != AURA_VID or product != AURA_PID:
            continue
        phys = info.get("HID_PHYS", "")
        entries.append({
            "node": str(DEV_ROOT / name),
            "sysfs": str(uevent_path),
            "hid_id": hid_id,
            "name": info.get("HID_NAME", ""),
            "phys": phys,
            "uniq": info.get("HID_UNIQ", ""),
            "interface": _interface_from_phys(phys),
        })
    return entries


def _configured_hidraw() -> Optional[str]:
    """Nœud imposé par ``aura.device.hidraw`` (état mémoire, sinon config).

    L'état mémoire est consulté en premier : une surcharge non encore
    enregistrée doit s'appliquer tout de suite (sinon un Enregistrer
    serait nécessaire pour que le nœud imposé soit utilisé).
    """
    def _node_of(section: Any) -> Optional[str]:
        device = section.get("device") if isinstance(section, dict) else None
        node = device.get("hidraw") if isinstance(device, dict) else None
        return node if isinstance(node, str) and node.startswith("/dev/") else None

    with _state_lock:
        current = _node_of(_settings) if _settings is not None else None
    if current:
        return current
    try:
        from . import config as config_mod
        return _node_of(config_mod.load().get("aura") or {})
    except Exception as exc:  # config illisible : on n'insiste pas
        _logger.debug("aura : config illisible (%s)", exc)
        return None


# ═══════════════════════════════════════════════════════════════════
# Encodage / décodage des trames (pur, testable sans matériel)
# ═══════════════════════════════════════════════════════════════════

def _query_frame(opcode: int) -> bytes:
    """Trame de requête : ``EC <opcode>`` + 63 octets nuls."""
    payload = bytearray(PACKET_LEN)
    payload[0] = REPORT_ID
    payload[1] = opcode & 0xFF
    return bytes(payload)


def aura_firmware_frame() -> bytes:
    """Trame de requête firmware (``EC 82``) — lecture seule."""
    return _query_frame(OP_FIRMWARE)


def aura_config_frame() -> bytes:
    """Trame de requête de la table de configuration (``EC B0``) — lecture seule."""
    return _query_frame(OP_CONFIG)


def aura_effect_frame(channel: int, mode_id: int, shutdown: int = 0) -> bytes:
    """Trame ``EC 35`` : mode d'effet du canal d'effet ``channel``.

    Offsets : 0 = 0xEC, 1 = 0x35, 2 = canal d'effet, 3 = 0x00,
    4 = drapeau « effet de mise hors tension », 5 = id du mode.
    """
    payload = bytearray(PACKET_LEN)
    payload[0] = REPORT_ID
    payload[1] = OP_EFFECT
    payload[2] = max(0, min(255, int(channel))) & 0xFF
    payload[3] = 0x00
    payload[4] = 0x01 if shutdown else 0x00
    payload[5] = max(0, min(255, int(mode_id))) & 0xFF
    return bytes(payload)


def aura_color_frame(colors: Dict[int, Any], shutdown: int = 0) -> bytes:
    """Trame ``EC 36`` : couleurs de plusieurs « slots » en une seule trame.

    ``colors`` associe un index de slot (0..15) à un triplet RVB. Le masque
    16 bits des slots renseignés va aux offsets 2 (octet haut) et 3 (octet
    bas) ; le RVB du slot ``k`` va aux offsets ``5 + 3*k``. Les slots hors
    ``0..MAX_COLOR_SLOTS-1`` sont ignorés (jamais de débordement de trame).
    """
    from . import config as config_mod

    payload = bytearray(PACKET_LEN)
    payload[0] = REPORT_ID
    payload[1] = OP_COLOR
    payload[4] = 0x01 if shutdown else 0x00
    mask = 0
    for slot in sorted(colors or {}):
        try:
            index = int(slot)
        except (TypeError, ValueError):
            continue
        if not 0 <= index < MAX_COLOR_SLOTS:
            continue
        red, green, blue = config_mod.sanitize_color(colors[slot])
        base = COLOR_DATA_OFFSET + 3 * index
        payload[base] = red
        payload[base + 1] = green
        payload[base + 2] = blue
        mask |= 1 << index
    payload[2] = (mask >> 8) & 0xFF
    payload[3] = mask & 0xFF
    return bytes(payload)


def aura_commit_frame() -> bytes:
    """Trame de commit NVRAM : ``EC 3F 55`` (écriture flash du contrôleur)."""
    payload = bytearray(PACKET_LEN)
    payload[0] = REPORT_ID
    payload[1] = OP_COMMIT
    payload[2] = COMMIT_MAGIC
    return bytes(payload)


def aura_init_frame() -> bytes:
    """Trame d'init « gen1 » : ``EC 52 53 00 01`` (provenance OpenRGB, §3.4)."""
    payload = bytearray(PACKET_LEN)
    payload[0] = REPORT_ID
    payload[1], payload[2], payload[3], payload[4] = GEN1_INIT
    return bytes(payload)


def aura_decode_firmware(reply: bytes) -> Optional[str]:
    """Décode ``EC 02`` + 16 octets ASCII → chaîne firmware (ou None)."""
    if not reply or len(reply) < 3:
        return None
    if reply[1] != REPLY_FIRMWARE:
        return None
    raw = bytes(reply[2:18])
    text = raw.split(b"\x00", 1)[0].decode("ascii", "replace").strip()
    return text or None


def aura_decode_config(reply: bytes) -> dict:
    """Décode la réponse ``EC 30`` → topologie lue sur la carte.

    Champs renvoyés (jamais d'exception) :
      ``ok``, ``reply_id``, ``table`` (liste d'octets à partir de l'offset
      4), ``table_hex`` (hexadécimal brut, pour vérification),
      ``argb_channels``, ``mainboard_leds`` (total du canal carte, headers
      12 V compris), ``onboard_leds`` (LED **soudées** = total − headers),
      ``rgb12v_headers``, ``topology`` (dict normalisé ou None), ``error``.

    Garde-fous (règles OpenRGB) :
      * response trop courte → ``error`` ;
      * réponse ≠ ``EC 30`` → ``error`` ;
      * plus de ``MAX_ARGB_CHANNELS`` (8) canaux ARGB → réponse malformée ;
      * ``headers > mainboard_leds`` → headers ignorés (mis à 0).
    """
    from . import config as config_mod

    result: Dict[str, Any] = {
        "ok": False, "reply_id": None, "table": [], "table_hex": "",
        "argb_channels": None, "mainboard_leds": None, "onboard_leds": None,
        "rgb12v_headers": None, "topology": None, "error": None,
    }
    if not reply or len(reply) < CONFIG_MIN_LEN:
        result["error"] = "réponse absente ou trop courte"
        return result
    result["reply_id"] = reply[1]
    if reply[1] != REPLY_CONFIG:
        result["error"] = (f"réponse inattendue (0x{reply[1]:02X}, "
                           f"attendu 0x{REPLY_CONFIG:02X})")
        return result

    # 60 octets de table : réponse offsets 4..63 (l'octet 64 n'en fait pas
    # partie — voir zerorgb §3.2).
    table = list(reply[4:64])
    result["table"] = table
    result["table_hex"] = bytes(table).hex()

    argb = int(reply[CONFIG_ARGB_CHANNELS])
    mainboard = int(reply[CONFIG_MAINBOARD_LEDS])
    headers = int(reply[CONFIG_RGB12V_HEADERS])
    if argb > MAX_ARGB_CHANNELS:
        result["error"] = (f"réponse malformée : {argb} canaux ARGB "
                           f"(> {MAX_ARGB_CHANNELS})")
        return result
    if headers > mainboard:
        headers = 0                    # règle OpenRGB : headers incohérents
    onboard = max(0, mainboard - headers)

    result.update({
        "ok": True,
        "argb_channels": argb,
        "mainboard_leds": mainboard,
        "onboard_leds": onboard,
        "rgb12v_headers": headers,
        "topology": config_mod.normalize_aura_topology({
            "argb_channels": argb,
            "onboard_leds": onboard,
            "rgb12v_headers": headers,
            "mainboard_leds": mainboard,
        }),
    })
    return result


# ═══════════════════════════════════════════════════════════════════
# Transport — POINT D'INJECTION UNIQUE
# ═══════════════════════════════════════════════════════════════════

def _open_fd(path: str) -> int:
    """Ouvre le nœud hidraw en lecture/écriture non bloquante.

    Point d'injection des tests : le remplacer (par une socket, un pipe)
    évite tout accès au matériel.
    """
    return os.open(path, os.O_RDWR | os.O_NONBLOCK)


def _drain_fd(fd: int) -> None:
    """Vide les rapports en attente (réponse en retard d'une requête)."""
    while True:
        try:
            ready, _, _ = select.select([fd], [], [], 0)
        except (OSError, ValueError):
            return
        if not ready:
            return
        try:
            chunk = os.read(fd, PACKET_LEN)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            return
        if not chunk:
            return


def _hidraw_request(path: str, frame: bytes, expect_reply: bool = False,
                    timeout: float = RESPONSE_TIMEOUT) -> dict:
    """Écrit UNE trame de 65 octets sur ``path`` et lit la réponse éventuelle.

    **Point d'injection unique** de tout le matériel Aura : les tests le
    remplacent par un faux transport. Le contrôleur n'acquitte pas les
    trames d'effet (``expect_reply=False``) : ``ok`` signifie seulement
    « la trame a été écrite sans erreur ».

    Returns:
        ``{"ok": bool, "reply": bytes, "error": str|None}`` — jamais d'exception.
    """
    if len(frame) != PACKET_LEN:
        return {"ok": False, "reply": b"",
                "error": f"trame de {len(frame)} octets (attendu {PACKET_LEN})"}
    fd = None
    try:
        try:
            fd = _open_fd(path)
        except PermissionError as exc:
            return {"ok": False, "reply": b"",
                    "error": f"permission refusée sur {path} : {exc}"}
        except FileNotFoundError:
            return {"ok": False, "reply": b"", "error": f"{path} introuvable"}
        except OSError as exc:
            return {"ok": False, "reply": b"",
                    "error": f"ouverture de {path} impossible : {exc}"}

        _drain_fd(fd)
        try:
            written = os.write(fd, bytes(frame))
        except OSError as exc:
            return {"ok": False, "reply": b"",
                    "error": f"écriture refusée sur {path} : {exc}"}
        if written != PACKET_LEN:
            return {"ok": False, "reply": b"",
                    "error": (f"écriture partielle sur {path} : "
                              f"{written}/{PACKET_LEN} octets")}

        if not expect_reply:
            return {"ok": True, "reply": b"", "error": None}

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
                        "error": f"lecture impossible sur {path} : {exc}"}
            if not chunk:
                break
            reply += chunk
            if len(reply) >= PACKET_LEN:
                break
        if not reply:
            return {"ok": False, "reply": b"",
                    "error": f"aucune réponse de {path} (timeout "
                             f"{timeout * 1000:.0f} ms)"}
        return {"ok": True, "reply": reply[:PACKET_LEN], "error": None}
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:  # pragma: no cover - close() ne lève pas
                pass


# ═══════════════════════════════════════════════════════════════════
# Sonde d'un nœud / élection / détection
# ═══════════════════════════════════════════════════════════════════

def aura_probe_node(path: str) -> dict:
    """Sonde UN nœud : ``EC B0`` (topologie) puis ``EC 82`` (firmware).

    Lecture seule (aucun opcode d'état). C'est la réponse ``EC 30`` à
    ``EC B0`` qui désigne LE nœud qui accepte les écritures : les deux
    interfaces HID du contrôleur ne répondent pas pareil.
    """
    result: Dict[str, Any] = {
        "node": path, "responded": False, "is_aura": False,
        "firmware": None, "config": None, "table_hex": "",
        "argb_channels": None, "mainboard_leds": None,
        "onboard_leds": None, "rgb12v_headers": None, "topology": None,
        "error": None,
    }
    response = _hidraw_request(path, aura_config_frame(), expect_reply=True)
    if not response["ok"]:
        result["error"] = response["error"]
        return result
    result["responded"] = True
    decoded = aura_decode_config(response["reply"])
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
        "topology": decoded["topology"],
    })
    firmware = _hidraw_request(path, aura_firmware_frame(), expect_reply=True)
    if firmware["ok"]:
        result["firmware"] = aura_decode_firmware(firmware["reply"])
    return result


def _detect_locked(force: bool = False) -> dict:
    """Détection complète (énumération + sonde EC B0), mise en cache."""
    global _detect_cache, _detect_cache_at

    now = time.monotonic()
    if (not force and _detect_cache is not None
            and (now - _detect_cache_at) < DETECT_CACHE_SECONDS):
        return _detect_cache

    candidates = aura_candidates()
    override = _configured_hidraw()
    result: Dict[str, Any] = {
        "available": aura_available(),
        "candidates": candidates,
        "probed": [],
        "elected": None,
        "source": None,
        "firmware": None,
        "topology": None,
        "detected": False,
        "error": None,
    }

    nodes: List[str] = []
    if override:
        nodes.append(override)
    for entry in candidates:
        if entry["node"] not in nodes:
            nodes.append(entry["node"])

    for node in nodes:
        probe = aura_probe_node(node)
        result["probed"].append(probe)
        if probe["is_aura"] and result["elected"] is None:
            result["elected"] = node
            result["source"] = "probe"
            result["firmware"] = probe["firmware"]
            result["topology"] = probe["topology"]

    if override and result["elected"] is None:
        # Override explicite : on s'y tient, même si la sonde n'a rien donné
        # (le contrôleur peut être occupé par le service Aura de Windows).
        result["elected"] = override
        result["source"] = "config"
        result["error"] = ("nœud imposé par la config "
                           f"({override}) mais aucune réponse EC 30")
    elif override and result["elected"] == override:
        result["source"] = "config"

    result["detected"] = bool(result["elected"])
    if not result["detected"] and not result["error"]:
        if not result["available"] and not candidates:
            result["error"] = ("aucun nœud /dev/hidraw sur ce système "
                               "(contrôleur Aura absent de ce container ?)")
        elif not candidates:
            result["error"] = ("aucun contrôleur Aura "
                               f"(VID:PID {AURA_VID:04x}:{AURA_PID:04x}) "
                               "dans /sys/class/hidraw")
        else:
            first = result["probed"][0]["error"] if result["probed"] else None
            result["error"] = ("aucune réponse EC 30 sur les nœuds candidats"
                               + (f" ({first})" if first else ""))

    _detect_cache = result
    _detect_cache_at = time.monotonic()

    # La topologie lue est adoptée par l'état mémoire (elle sera figée par
    # un « Enregistrer ») — jamais inventée si la sonde n'a rien donné.
    if result["topology"] or result["firmware"]:
        _adopt_probe_result(result["topology"], result["firmware"])
    return result


def aura_detect(force: bool = False) -> dict:
    """Détecte le contrôleur Aura et élit le bon nœud ``/dev/hidrawN``.

    L'élection se fait par la **sonde ``EC B0``** (réponse ``EC 30``) : le
    contrôleur expose 2 interfaces HID et une seule accepte les écritures,
    le couple VID:PID ne suffit donc pas. Jamais d'exception, résultat mis
    en cache ``DETECT_CACHE_SECONDS`` secondes.
    """
    with _lock:
        return copy.deepcopy(_detect_locked(force=force))


def aura_invalidate_cache() -> None:
    """Oublie le résultat de détection (utilisé par la sonde/les tests)."""
    global _detect_cache, _detect_cache_at
    with _lock:
        _detect_cache = None
        _detect_cache_at = 0.0


def _elected_node(force: bool = False) -> Optional[str]:
    """Nœud hidraw à utiliser (override de config, sinon nœud élu)."""
    override = _configured_hidraw()
    if override:
        return override
    return aura_detect(force=force).get("elected")


def aura_probe() -> dict:
    """Rapport complet de sonde (miroir de ``tools/aura_probe.py``).

    Lecture seule : énumération sysfs, sonde ``EC B0`` + ``EC 82`` de
    chaque candidat, topologie décodée, nœud élu, table brute en hex.
    """
    detect = aura_detect(force=True)
    return {
        "available": detect["available"],
        "candidates": detect["candidates"],
        "probed": detect["probed"],
        "elected": detect["elected"],
        "source": detect["source"],
        "firmware": detect["firmware"],
        "topology": detect["topology"],
        "detected": detect["detected"],
        "error": detect["error"],
    }


# ═══════════════════════════════════════════════════════════════════
# État mémoire
# ═══════════════════════════════════════════════════════════════════

def _default_settings() -> dict:
    """Section ``aura`` par défaut (celle de ``config.DEFAULT_CONFIG``)."""
    from . import config as config_mod
    return config_mod.normalize_aura(config_mod.DEFAULT_CONFIG.get("aura"))


def _ensure_settings() -> dict:
    """État mémoire courant (initialisé au premier appel). Sous ``_state_lock``."""
    global _settings
    if _settings is None:
        _settings = _default_settings()
    return _settings


def aura_get_settings() -> dict:
    """Copie de l'état mémoire (section ``aura`` complète). Aucun I/O."""
    with _state_lock:
        return copy.deepcopy(_ensure_settings())


def _adopt_probe_result(topology: Optional[dict],
                        firmware: Optional[str]) -> None:
    """Aligne l'état mémoire sur ce que la sonde vient de lire."""
    if not topology and not firmware:
        return
    with _state_lock:
        settings = _ensure_settings()
        if topology:
            settings["topology"] = copy.deepcopy(topology)
        if firmware:
            settings["firmware"] = firmware
        # La topologie lue peut créer des zones (headers ARGB) : on
        # recomplète la liste sans écraser les réglages de l'utilisateur.
        from . import config as config_mod
        settings.update(config_mod.normalize_aura(settings))


def _merge_zones(base: List[dict], patch: Any) -> List[dict]:
    """Fusionne des zones partielles dans une liste de zones complètes (par ``id``)."""
    by_id: Dict[int, dict] = {
        int(zone["id"]): copy.deepcopy(zone)
        for zone in base if isinstance(zone, dict) and "id" in zone
    }
    if not isinstance(patch, list):
        return [by_id[key] for key in sorted(by_id)]
    for entry in patch:
        if not isinstance(entry, dict):
            continue
        try:
            zone_id = int(entry.get("id"))
        except (TypeError, ValueError):
            continue
        target = by_id.setdefault(zone_id, {"id": zone_id})
        for key, value in entry.items():
            if key == "id":
                continue
            target[key] = value
    return [by_id[key] for key in sorted(by_id)]


def aura_update_settings(section: Any = None, zones: Any = None,
                         push: bool = True) -> dict:
    """Met à jour l'état mémoire (clés partielles acceptées) puis applique.

    Args:
        section: section ``aura`` complète ou partielle.
        zones: liste partielle de zones (fusion par ``id``).
        push: pousser les trames vers le contrôleur (``True`` par défaut).

    Returns:
        ``{"settings": dict, "push": dict|None}``.
    """
    from . import config as config_mod

    with _state_lock:
        previous = copy.deepcopy(_ensure_settings())
        current = copy.deepcopy(previous)
        if isinstance(section, dict):
            for key in ("enabled", "board", "firmware", "mode", "color",
                        "speed", "brightness", "topology", "commit_nvram"):
                if key in section:
                    current[key] = section[key]
            if isinstance(section.get("device"), dict):
                merged = dict(current.get("device") or {})
                merged.update(section["device"])
                current["device"] = merged
            if "zones" in section:
                current["zones"] = _merge_zones(
                    current.get("zones") or [], section["zones"])
        if zones is not None:
            current["zones"] = _merge_zones(
                current.get("zones") or [], zones)
        normalized = config_mod.normalize_aura(current)
        global _settings
        _settings = normalized

    push_result = (_dispatch(_diff_frames(previous, normalized))
                   if push else None)
    return {"settings": copy.deepcopy(normalized), "push": push_result}


# ═══════════════════════════════════════════════════════════════════
# Découpage en canaux (zones côté contrôleur) + trames d'état
# ═══════════════════════════════════════════════════════════════════

def _wire_zones(section: Any) -> List[dict]:
    """Découpage effectif des canaux du contrôleur pour une section ``aura``.

    Chaque entrée : ``{"zone_id", "key", "kind", "label", "on", "color",
    "slots", "slot_start", "effect_channel"}``.

    Règles (zerorgb §3.3) :
      * zone « carte » (``kind: board``, id 0) = LED soudées **+** headers
        12 V → ``slots = onboard_leds + rgb12v_headers``, ``slot_start = 0`` ;
      * un header ARGB = un slot (``slots = 1``), à la suite de la carte ;
      * canal d'effet : ``AULA3-AR32…`` → ARGB i = canal i, carte = nombre
        de canaux ARGB ; sinon carte = canal 0, ARGB i = canal i+1 (et i si
        la carte est absente).

    Sans topologie sondée, l'encodage est **dégradé** (1 slot par canal) et
    documenté comme tel : aucun chiffre n'est inventé.
    """
    zones = [z for z in (section or {}).get("zones") or []
             if isinstance(z, dict)]
    by_id = {int(z["id"]): z for z in zones if "id" in z}
    topology = (section or {}).get("topology") or {}
    firmware = (section or {}).get("firmware") or ""
    ar32 = str(firmware).startswith(GEN1_FW_PREFIX)

    if isinstance(topology, dict) and topology.get("argb_channels") is not None:
        argb_channels = int(topology.get("argb_channels") or 0)
        fixed_slots = (int(topology.get("onboard_leds") or 0)
                       + int(topology.get("rgb12v_headers") or 0))
    else:
        # Topologie non sondée : 1 slot par canal, sans invention de compte.
        argb_channels = sum(1 for z in zones if z.get("kind") == "argb")
        fixed_slots = 1 if any(z.get("kind") == "board" for z in zones) else 0

    entries: List[dict] = []
    slot = 0
    if fixed_slots > 0:
        zone = by_id.get(0, {"id": 0, "kind": "board", "key": "mb-board",
                             "label": "LED soudées (+ headers RGB 12V)",
                             "on": True, "color": [255, 0, 0]})
        entries.append({
            "zone_id": 0,
            "key": zone.get("key") or "mb-board",
            "kind": "board",
            "label": zone.get("label") or "LED soudées (+ headers RGB 12V)",
            "on": bool(zone.get("on", True)),
            "color": zone.get("color") or [255, 0, 0],
            "slots": max(0, fixed_slots),
            "slot_start": 0,
            "effect_channel": argb_channels if ar32 else 0,
        })
        slot = fixed_slots
    for index in range(argb_channels):
        zone_id = index + 1
        zone = by_id.get(zone_id, {
            "id": zone_id, "kind": "argb", "key": f"mb-argb{zone_id}",
            "label": f"Header ARGB {zone_id}", "on": False,
            "color": [0, 0, 0], "leds": 0})
        if ar32:
            channel = index
        else:
            channel = index + 1 if fixed_slots > 0 else index
        entries.append({
            "zone_id": zone_id,
            "key": zone.get("key") or f"mb-argb{zone_id}",
            "kind": "argb",
            "label": zone.get("label") or f"Header ARGB {zone_id}",
            "on": bool(zone.get("on", False)),
            "color": zone.get("color") or [0, 0, 0],
            "slots": 1,
            "slot_start": slot,
            "effect_channel": channel,
        })
        slot += 1
    return entries


def aura_zones(section: Any = None) -> List[dict]:
    """Zones effectives (avec leur adresse matérielle) pour l'API/le front.

    Ajoute à chaque zone le canal d'effet et l'adresse ``0b05:18f3 · canal N``,
    ainsi que la limite honnête du canal 0 (les headers 12 V y sont inclus).
    """
    section = section if isinstance(section, dict) else aura_get_settings()
    topology = section.get("topology") or {}
    headers = int(topology.get("rgb12v_headers") or 0) if topology else None
    onboard = int(topology.get("onboard_leds") or 0) if topology else None
    result = []
    for entry in _wire_zones(section):
        item = copy.deepcopy(entry)
        item["address"] = (f"Aura {AURA_VID:04x}:{AURA_PID:04x} · "
                           f"canal {entry['effect_channel']}")
        item["includes_12v_headers"] = (
            headers if entry["kind"] == "board" and headers else 0)
        item["onboard_leds"] = onboard if entry["kind"] == "board" else None
        result.append(item)
    return result


def _color_slots(wire: List[dict], zones_filter, color_of) -> Dict[int, Any]:
    """Slots (dans la limite du masque) d'un ensemble de zones."""
    slots: Dict[int, Any] = {}
    for zone in wire:
        if not zones_filter(zone):
            continue
        for index in range(zone["slot_start"],
                           zone["slot_start"] + zone["slots"]):
            if 0 <= index < MAX_COLOR_SLOTS:
                slots[index] = color_of(zone)
    return slots


def _state_frames(section: Any, commit: bool = False) -> List[bytes]:
    """Trames (65 octets) à écrire pour obtenir l'état décrit par ``section``.

    * ``off`` → une trame ``EC 35`` (mode 0) par canal : tout s'éteint ;
    * ``static`` → ``EC 35`` (mode 1) par canal ACTIF, ``EC 35`` (mode 0)
      pour les canaux éteints, puis UNE trame ``EC 36`` qui porte la couleur
      de chaque slot (donc une couleur par zone) ;
    * mode dynamique (``breathing``/``cycle``/``rainbow``) → ``EC 35`` sur
      TOUS les canaux (impossible de cibler un canal, cf. étude) ; la
      couleur globale n'est envoyée qu'en respiration (les modes « sans
      couleur » l'ignorent) ;
    * ``commit=True`` → en plus, la paire « effet de mise hors tension »
      (drapeau 1) du canal carte puis la trame ``EC 3F 55`` (NVRAM).

    Aucune lecture : le contrôleur ne renvoie pas son état courant.
    """
    from . import config as config_mod

    src = section if isinstance(section, dict) else {}
    mode = src.get("mode") if src.get("mode") in AURA_MODES else "static"
    wire = [z for z in _wire_zones(src) if z["slots"] > 0]
    frames: List[bytes] = []

    if mode == "off":
        for zone in wire:
            frames.append(aura_effect_frame(zone["effect_channel"],
                                            MODE_IDS["off"]))
    elif mode == "static":
        slots: Dict[int, Any] = {}
        for zone in wire:
            if zone["on"]:
                frames.append(aura_effect_frame(zone["effect_channel"],
                                                MODE_IDS["static"]))
                slots.update(_color_slots(wire, lambda z, _id=zone["zone_id"]:
                                          z["zone_id"] == _id,
                                          color_of=lambda z: z["color"]))
            else:
                frames.append(aura_effect_frame(zone["effect_channel"],
                                                MODE_IDS["off"]))
        if slots:
            frames.append(aura_color_frame(slots))
    else:
        mode_id = MODE_IDS[mode]
        for zone in wire:
            frames.append(aura_effect_frame(zone["effect_channel"], mode_id))
        if mode == "breathing":
            # La couleur est GLOBALE (le mode n'est pas ciblable par canal).
            global_color = config_mod.sanitize_color(src.get("color"))
            slots = _color_slots(wire, lambda z: True,
                                 color_of=lambda z: global_color)
            if slots:
                frames.append(aura_color_frame(slots))

    if commit:
        board = next((z for z in wire if z["kind"] == "board"), None)
        if board is not None:
            frames.append(aura_effect_frame(board["effect_channel"],
                                            MODE_IDS[mode], shutdown=1))
            frames.append(aura_color_frame(
                _color_slots([board], lambda z: True,
                             color_of=lambda z: z["color"] if z["on"]
                             else config_mod.sanitize_color([0, 0, 0])),
                shutdown=1))
        frames.append(aura_commit_frame())
    return frames


def _diff_frames(previous: dict, target: dict) -> List[bytes]:
    """Trames à envoyer pour passer de ``previous`` à ``target``.

    Les trames sont recalculées en entier : si la liste est identique, rien
    n'est envoyé (``unchanged``) ; sinon on réémet l'ensemble (1 à 3 trames),
    ce qui est idempotent et évite de laisser un état partiel côté carte.
    """
    before = _state_frames(previous)
    after = _state_frames(target)
    return [] if before == after else after


def _identify_frames(section: Any, zone_id: int) -> List[bytes]:
    """Trames du test d'identification : la zone visée en rouge fixe."""
    from . import config as config_mod

    red = config_mod.sanitize_color(IDENTIFY_COLOR)
    wire = [z for z in _wire_zones(section) if z["slots"] > 0]
    for zone in wire:
        if zone["zone_id"] != zone_id:
            continue
        frames = [aura_effect_frame(zone["effect_channel"],
                                    MODE_IDS["static"])]
        slots = _color_slots([zone], lambda z: True, color_of=lambda z: red)
        if slots:
            frames.append(aura_color_frame(slots))
        return frames
    return []


# ═══════════════════════════════════════════════════════════════════
# Envoi des trames
# ═══════════════════════════════════════════════════════════════════

def _send_frames(frames: List[bytes], node: Optional[str] = None) -> dict:
    """Écrit les trames sur le nœud élu, sous verrou, en s'arrêtant à l'erreur.

    ``ok`` = « toutes les trames ont été écrites sans erreur ».
    ``acknowledged`` = ``False`` : le contrôleur ne renvoie aucun
    acquittement pour les trames d'effet — on n'invente jamais un « ok »
    d'application.
    """
    global _last_push

    result: Dict[str, Any] = {
        "ok": False, "written": 0, "sent": [], "errors": [],
        "acknowledged": False, "unchanged": False, "queued": 0,
        "async": False, "hidraw": None,
    }
    if not frames:
        result.update({"ok": True, "unchanged": True, "queued": 0})
        _last_push = copy.deepcopy(result)
        return result

    node = node or _elected_node()
    result["hidraw"] = node
    result["queued"] = len(frames)
    if not node:
        result["errors"].append(
            "aucun contrôleur Aura élu (sonde EC B0 sans réponse)")
        _last_push = copy.deepcopy(result)
        return result

    with _lock:
        if SEND_GEN1_INIT and node not in _init_done:
            init = _hidraw_request(node, aura_init_frame())
            if init["ok"]:
                _init_done.add(node)
            else:
                _logger.debug("aura : trame d'init gen1 refusée (%s)",
                              init["error"])
        for frame in frames:
            response = _hidraw_request(node, frame)
            result["sent"].append(f"{frame[1]:02X}")
            if not response["ok"]:
                result["errors"].append(
                    f"trame {frame[1]:02X} → {response['error']}")
                break
            result["written"] += 1
        result["ok"] = not result["errors"]
    _last_push = copy.deepcopy(result)
    return result


def _dispatch(frames: List[bytes], non_blocking: bool = False) -> dict:
    """Écrit (ou planifie) une liste de trames déjà calculée."""
    if not frames:
        return _send_frames([])
    if non_blocking:
        threading.Thread(target=_send_frames, args=(frames,), daemon=True,
                         name="aura-apply").start()
        return {"ok": True, "written": 0, "sent": [], "errors": [],
                "acknowledged": False, "unchanged": False,
                "queued": len(frames), "async": True, "hidraw": None}
    result = _send_frames(frames)
    result["async"] = False
    return result


def aura_apply_state(section: Any, non_blocking: bool = False,
                     force: bool = False, commit: bool = False) -> dict:
    """Applique une section ``aura`` complète au contrôleur (mode effet).

    Args:
        section: section ``aura`` (normalisée par ``normalize_aura``).
        non_blocking: ``True`` → l'écriture part dans un thread daemon
            (reprise au démarrage, ``/api/restore``).
        force: ``True`` → réémet même si l'état mémoire est déjà le même.
        commit: ``True`` → ajoute la paire « mise hors tension » + le commit
            NVRAM (``EC 3F``) — **jamais** par défaut (usure de la flash).

    Returns:
        ``{"ok", "written", "sent", "errors", "acknowledged", "queued",
        "async", "unchanged", "hidraw"}`` — ``ok`` veut dire « trames
        écrites sans erreur », jamais « appliquées par la carte ».
    """
    from . import config as config_mod

    target = config_mod.normalize_aura(section)
    with _state_lock:
        global _settings
        previous = copy.deepcopy(_ensure_settings())
        _settings = target

    if force or commit:
        frames = _state_frames(target, commit=commit)
    else:
        frames = _diff_frames(previous, target)
    return _dispatch(frames, non_blocking=non_blocking)


# ═══════════════════════════════════════════════════════════════════
# Test d'identification d'une zone (🧪)
# ═══════════════════════════════════════════════════════════════════

def _cancel_identify_timer() -> None:
    global _identify_timer
    with _identify_lock:
        timer = _identify_timer
        _identify_timer = None
    if timer is not None:
        try:
            timer.cancel()
        except Exception:  # pragma: no cover - cancel() ne lève pas
            pass


def _identify_restore() -> None:
    """Restaure la RÉFÉRENCE persistée après le test d'identification."""
    try:
        from . import config as config_mod
        reference = config_mod.load().get("aura") or {}
    except Exception as exc:  # pragma: no cover - config illisible
        _logger.warning("aura : référence illisible (%s)", exc)
        return
    try:
        aura_apply_state(reference)
    except Exception as exc:  # pragma: no cover - jamais attendu
        _logger.warning("aura : restauration après identification : %s", exc)


def aura_identify(zone_id: Any, seconds: Optional[float] = None) -> dict:
    """Test d'identification : UNE zone en rouge ``seconds`` puis retour.

    Écrit **immédiatement** la paire effet+couleur de la zone visée (mode
    statique, rouge) puis planifie la restauration de la référence
    persistée (``config.json`` section ``aura``) dans un minuteur daemon —
    la réponse HTTP ne dure pas 8 s.

    Returns:
        ``{"ok", "zone_id", "seconds", "written", "errors", "error"}``.
    """
    from . import config as config_mod

    try:
        target_id = int(zone_id)
    except (TypeError, ValueError):
        return {"ok": False, "zone_id": None, "seconds": 0.0, "written": 0,
                "errors": [], "error": "numéro de zone invalide"}
    delay = IDENTIFY_SECONDS if seconds is None else max(0.0, float(seconds))

    section = config_mod.normalize_aura(aura_get_settings())
    frames = _identify_frames(section, target_id)
    if not frames:
        return {"ok": False, "zone_id": target_id, "seconds": 0.0,
                "written": 0, "errors": [],
                "error": f"zone {target_id} inconnue du contrôleur"}

    _cancel_identify_timer()
    result = _send_frames(frames)
    if not result["ok"]:
        return {"ok": False, "zone_id": target_id, "seconds": 0.0,
                "written": result["written"], "errors": result["errors"],
                "error": (result["errors"] or ["écriture impossible"])[0]}

    global _identify_timer
    timer = threading.Timer(delay, _identify_restore)
    timer.daemon = True
    with _identify_lock:
        _identify_timer = timer
    timer.start()
    return {"ok": True, "zone_id": target_id, "seconds": delay,
            "written": result["written"], "errors": [], "error": None,
            "acknowledged": False}


# ═══════════════════════════════════════════════════════════════════
# Statut pour l'API
# ═══════════════════════════════════════════════════════════════════

def aura_status(probe: bool = False) -> dict:
    """Statut Aura pour l'API (jamais d'exception).

    Args:
        probe: force une nouvelle sonde ``EC B0`` (sinon cache 5 s).

    Returns:
        ``{"available", "detected", "hidraw", "hidraw_source", "firmware",
        "topology", "topology_source", "candidates", "zones", "board",
        "mode", "commit_nvram", "last_push", "error"}``.
    """
    detect = aura_detect(force=probe)
    settings = aura_get_settings()
    topology = detect.get("topology") or settings.get("topology")
    if detect.get("topology"):
        topology_source = "hidraw"
    elif settings.get("topology"):
        topology_source = "config"
    else:
        topology_source = None
    return {
        "available": detect["available"],
        "detected": detect["detected"],
        "hidraw": detect["elected"],
        "hidraw_source": detect["source"],
        "firmware": detect.get("firmware") or settings.get("firmware"),
        "topology": topology,
        "topology_source": topology_source,
        "candidates": [
            {"node": entry["node"], "name": entry.get("name", ""),
             "interface": entry.get("interface", ""),
             "hid_id": entry.get("hid_id", "")}
            for entry in detect["candidates"]
        ],
        "probed": [
            {"node": entry["node"], "is_aura": entry["is_aura"],
             "responded": entry["responded"], "error": entry["error"]}
            for entry in detect["probed"]
        ],
        "zones": aura_zones(settings),
        "board": settings.get("board"),
        "mode": settings.get("mode"),
        "commit_nvram": bool(settings.get("commit_nvram")),
        "limits": {
            "dynamic_modes_are_global": True,
            "no_readback": True,
        },
        "last_push": copy.deepcopy(_last_push),
        "error": detect["error"],
    }
