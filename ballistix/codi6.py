#!/usr/bin/env python3
"""
ballistix/codi6.py — contrôleur ARGB Gelid CODI6 (Arduino UNO CH340).

Le boîtier CODI6 est un Arduino UNO (ATmega328P + CH340, VID:PID
``1a86:7523``) dont le firmware (``firmware/codi6/``) rend LUI-MÊME les
effets. Le daemon n'envoie donc que des **paramètres** — mode, couleurs,
vitesse, luminosité, longueur de bande — jamais de pixels : le lien série
reste calme et le boîtier continue d'animer quand le daemon est arrêté.

Modèle (miroir de ``ballistix/kraken.py``)
------------------------------------------
  * le MCU ne fait **aucun readback fiable** de son état : la référence
    persistée est la section ``codi6`` de ``config.json``, l'état « courant »
    vit en mémoire ici (``_settings``) ;
  * on ne prétend JAMAIS qu'une commande a réussi sans acquittement :
    ``connected`` signifie « une commande a été acquittée récemment » ;
  * un seul point d'entrée pour le matériel : :func:`_send` (écrit une
    ligne, lit jusqu'à ``OK``/``ERR``). Les tests le remplacent par un
    faux transport — aucun autre code de ce fichier ne touche le port ;
  * tout est tolérant à l'absence de ``pyserial`` et à l'absence de
    matériel : aucune fonction ne lève, et rien ne bloque au démarrage
    (contrainte CI : ``/api/status`` doit répondre en ≤ 15 s sans device).

Protocole série (115200 8N1, ASCII, 95 caractères max, une ligne par
commande) : voir ``firmware/codi6/README.md``.
"""

import copy
import glob
import hashlib
import json
import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_logger = logging.getLogger(__name__)

# ── Dépendance optionnelle : pyserial ───────────────────────────────
# Sans pyserial le module reste importable : toutes les fonctions
# répondent « disponible: false » au lieu de lever.
try:  # pragma: no cover - dépend de l'environnement
    import serial
    from serial.tools import list_ports
except ImportError:  # pragma: no cover
    serial = None
    list_ports = None

# ── Constantes matérielles / protocole ──────────────────────────────
CODI6_VID = 0x1A86            # WCH CH340 (Arduino UNO « clone »)
CODI6_PID = 0x7523
BAUDRATE = 115200             # 8N1, imposé par le firmware
READY_TIMEOUT = 5.0           # attente PING/PONG à la connexion (s)
ACK_TIMEOUT = 0.3             # attente de l'acquittement d'une commande (s)
PING_RETRY_DELAY = 0.3        # délai entre deux PING (s)
MAX_CHANNELS = 6              # canaux pilotables (1..4 câblés + 5,6 libres)
MAX_TOTAL_LEDS = 192          # QUOTA de LED partagé (leds[MAX_TOTAL_LEDS])
MAX_LEDS_PER_CHANNEL = 90     # MAX_LEDS_PER_CHANNEL : borne d'UN canal
MAX_LINE = 95                 # longueur maximale d'une commande
ACK_FRESH_SECONDS = 30.0      # « acquittée récemment » (fenêtre de fraîcheur)
READ_POLL = 0.005             # pas de scrutation du port (s)
FLASH_TIMEOUT = 120.0         # borne d'un avrdude
FLASH_RECONNECT_TIMEOUT = 10.0  # attente du PING/PONG après un flash (s)
AVRDUDE_PROGRAMMER = "arduino"  # bootloader optiboot du UNO/CH340 (-c arduino)
AVRDUDE_MCU = "m328p"
AVRDUDE_BAUDRATE = 115200     # même cadence que le protocole applicatif

BY_ID_GLOB = "/dev/serial/by-id/usb-1a86*"   # repli quand udev nomme le port
FIRMWARE_DIR_NAME = "codi6"
FIRMWARE_INFO_NAME = "codi6.info.json"
FIRMWARE_HEX_CANDIDATES = (
    "build/codi6.ino.hex",
    "codi6.ino.hex",
)

# ── État du lien (protégé par _lock) ────────────────────────────────
# RLock : _send() est appelé depuis des fonctions qui tiennent déjà le
# verrou (connexion, application d'un état).
_lock = threading.RLock()
_port = None                  # objet port ouvert (None = fermé)
_port_name: Optional[str] = None
_last_ack_at: float = 0.0     # horodatage monotone du dernier OK
_firmware_version: Optional[str] = None

# ── État mémoire (protégé par _state_lock) ──────────────────────────
_state_lock = threading.RLock()
_settings: Optional[dict] = None

# ── Flash : un seul avrdude à la fois (verrou non bloquant) ─────────
_flash_lock = threading.Lock()


# ═══════════════════════════════════════════════════════════════════
# Disponibilité / détection
# ═══════════════════════════════════════════════════════════════════

def codi6_available() -> bool:
    """``True`` si ``pyserial`` est importable (jamais d'exception)."""
    return serial is not None and list_ports is not None


def _as_int(value: Any) -> Optional[int]:
    """Convertit ``vid``/``pid`` (int ou hexadécimal textuel) en entier."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value), 0)
    except (TypeError, ValueError):
        return None


def _configured_port() -> Optional[str]:
    """Port imposé par ``config.json`` (section ``codi6.port``), sinon None."""
    try:
        from . import config as config_mod
        section = config_mod.load().get("codi6") or {}
    except Exception as exc:  # config illisible : on n'insiste pas
        _logger.debug("codi6 : config illisible (%s)", exc)
        return None
    port = section.get("port")
    return port if isinstance(port, str) and port.startswith("/dev/") else None


def _by_id_ports() -> List[str]:
    """Ports trouvés via ``/dev/serial/by-id/usb-1a86*`` (noms udev stables)."""
    try:
        return sorted(glob.glob(BY_ID_GLOB))
    except Exception:  # pragma: no cover - glob ne lève pas en pratique
        return []


def codi6_detect(preferred_port: Optional[str] = None) -> dict:
    """Cherche le CODI6 sur le bus USB (aucune écriture, jamais d'exception).

    Ordre de résolution du port :
      1. ``codi6.port`` de ``config.json`` (ou ``preferred_port``) ;
      2. énumération ``pyserial`` filtrée sur VID:PID ``1a86:7523`` ;
      3. repli glob ``/dev/serial/by-id/usb-1a86*``.

    Returns:
        ``{"available", "detected", "port", "port_source", "devices", "error"}``
        — ``port_source`` ∈ {None, "config", "auto", "by-id"}.
    """
    result: Dict[str, Any] = {
        "available": codi6_available(),
        "detected": False,
        "port": None,
        "port_source": None,
        "devices": [],
        "error": None,
    }
    if not result["available"]:
        result["error"] = ("pyserial n'est pas installé "
                           "(pip install 'pyserial>=3.5')")
        return result

    devices: List[dict] = []
    enumeration_error: Optional[str] = None
    try:
        ports = list_ports.comports() or []
    except Exception as exc:
        ports = []
        enumeration_error = f"énumération des ports impossible : {exc}"
    for entry in ports:
        try:
            vid = _as_int(getattr(entry, "vid", None))
            pid = _as_int(getattr(entry, "pid", None))
        except Exception:  # pragma: no cover - objet exotic
            continue
        if vid == CODI6_VID and pid == CODI6_PID:
            devices.append({
                "device": str(getattr(entry, "device", "") or ""),
                "description": str(getattr(entry, "description", "") or ""),
                "manufacturer": str(getattr(entry, "manufacturer", "") or ""),
                "serial_number": str(getattr(entry, "serial_number", "") or ""),
                "vid": f"{CODI6_VID:04x}",
                "pid": f"{CODI6_PID:04x}",
            })
    devices = [d for d in devices if d["device"]]
    result["devices"] = devices

    forced = preferred_port if preferred_port is not None else _configured_port()
    if forced:
        result["port"] = forced
        result["port_source"] = "config"
    elif devices:
        result["port"] = devices[0]["device"]
        result["port_source"] = "auto"
    else:
        by_id = _by_id_ports()
        if by_id:
            result["port"] = by_id[0]
            result["port_source"] = "by-id"

    result["detected"] = bool(devices) or result["port_source"] == "by-id"
    if not result["detected"]:
        result["error"] = (enumeration_error
                           or "Aucun CODI6 détecté (VID:PID 1a86:7523)")
    elif enumeration_error:
        result["error"] = enumeration_error
    return result


# ═══════════════════════════════════════════════════════════════════
# Transport — POINT D'INJECTION UNIQUE
# ═══════════════════════════════════════════════════════════════════

def _open_port(name: str):
    """Ouvre le port série (exclusif, non bloquant en lecture).

    Point d'injection des tests : remplacer cette fonction évite tout accès
    matériel. ``exclusive=True`` empêche deux ouvertures concurrentes
    (l'IDE Arduino, un ``avrdude`` pendant un flash, un second daemon).
    """
    return serial.Serial(
        port=name,
        baudrate=BAUDRATE,
        timeout=0,               # lecture non bloquante (on scrute in_waiting)
        write_timeout=ACK_TIMEOUT,
        exclusive=True,
    )


def _drain(port) -> None:
    """Vide le tampon d'entrée (résidus de ``BOOT``, réponse en retard)."""
    try:
        pending = port.in_waiting
    except Exception:
        return
    if pending:
        try:
            port.read(pending)
        except Exception:
            pass


def _read_reply(port) -> str:
    """Lit la première ligne non vide disponible avant ``ACK_TIMEOUT``."""
    deadline = time.monotonic() + ACK_TIMEOUT
    buffer = b""
    while time.monotonic() < deadline:
        try:
            waiting = port.in_waiting or 0
        except Exception:
            waiting = 0
        if waiting:
            try:
                buffer += port.read(waiting)
            except Exception:
                return ""
            if b"\n" in buffer:
                break
        else:
            time.sleep(READ_POLL)
    for raw in buffer.decode("ascii", "replace").splitlines():
        line = raw.strip()
        if line:
            return line
    return ""


def _classify(reply: str) -> dict:
    """Classe une réponse du firmware en ``{"ok", "ack", "error"}``.

    ``OK …`` (et les réponses aux commandes d'interrogation ``PONG``,
    ``VERSION``, ``STATE``, ``BOOT``) valent acquittement ; ``ERR …`` et une
    absence de réponse sont des échecs — on n'invente jamais un ok.
    """
    if not reply:
        return {"ok": False, "ack": "", "error": "aucune réponse (timeout ACK)"}
    if reply.startswith("OK"):
        return {"ok": True, "ack": reply, "error": None}
    if reply.startswith("ERR"):
        return {"ok": False, "ack": reply, "error": reply}
    if reply.startswith(("PONG", "VERSION", "STATE", "BOOT")):
        return {"ok": True, "ack": reply, "error": None}
    return {"ok": False, "ack": reply, "error": f"réponse inattendue : {reply!r}"}


def _send(cmd: str) -> dict:
    """Envoie UNE commande et lit son acquittement.

    **Point d'injection unique** de tout le matériel CODI6 : écrire une
    ligne, lire jusqu'à ``OK``/``ERR``. Les tests remplacent cette fonction
    par un faux transport.

    Returns:
        ``{"ok": bool, "ack": str, "error": str|None}`` — jamais d'exception.
    """
    global _last_ack_at

    command = str(cmd).strip()
    if not command or len(command) > MAX_LINE:
        return {"ok": False, "ack": "",
                "error": f"commande vide ou > {MAX_LINE} caractères"}

    with _lock:
        port = _port
        if port is None:
            return {"ok": False, "ack": "", "error": "port série non ouvert"}
        _drain(port)
        try:
            port.write((command + "\n").encode("ascii", "replace"))
        except Exception as exc:
            return {"ok": False, "ack": "",
                    "error": f"écriture impossible : {exc}"}
        reply = _read_reply(port)
        result = _classify(reply)
        if result["ok"]:
            _last_ack_at = time.monotonic()
        return result


# ═══════════════════════════════════════════════════════════════════
# État mémoire
# ═══════════════════════════════════════════════════════════════════

def _default_settings() -> dict:
    """Section ``codi6`` par défaut (celle de ``config.DEFAULT_CONFIG``)."""
    from . import config as config_mod
    return config_mod.normalize_codi6(
        config_mod.DEFAULT_CONFIG.get("codi6"))


def _ensure_settings() -> dict:
    """État mémoire courant (initialisé au premier appel). Doit être
    appelé sous ``_state_lock``."""
    global _settings
    if _settings is None:
        _settings = _default_settings()
    return _settings


def codi6_get_settings() -> dict:
    """Copie de l'état mémoire (section ``codi6`` complète, 6 canaux)."""
    with _state_lock:
        return copy.deepcopy(_ensure_settings())


def _merge_channels(base: List[dict], patch: Any) -> List[dict]:
    """Fusionne des canaux partiels dans une liste de canaux complets.

    Un canal est identifié par ``id`` ; les clés absentes d'un patch sont
    conservées, et ``effect`` est fusionné clé par clé (le front peut
    n'envoyer que ``{"id": 2, "effect": {"mode": "chase"}}``).
    """
    by_id: Dict[int, dict] = {
        ch["id"]: copy.deepcopy(ch)
        for ch in base if isinstance(ch, dict) and "id" in ch
    }
    if not isinstance(patch, list):
        return [by_id[key] for key in sorted(by_id)]
    for entry in patch:
        if not isinstance(entry, dict):
            continue
        try:
            ch_id = int(entry.get("id"))
        except (TypeError, ValueError):
            continue
        target = by_id.setdefault(ch_id, {"id": ch_id})
        for key, value in entry.items():
            if key == "id":
                continue
            if key == "effect" and isinstance(value, dict):
                merged = dict(target.get("effect") or {})
                merged.update(value)
                target["effect"] = merged
            else:
                target[key] = value
    return [by_id[key] for key in sorted(by_id)]


def codi6_update_settings(channels: Any = None, device: Any = None,
                          section: Any = None, push: bool = True) -> dict:
    """Met à jour l'état mémoire (clés partielles acceptées) puis pousse.

    Args:
        channels: liste partielle de canaux (fusion par ``id``).
        device: réglages ``device`` (``fps``…), fusion partielle.
        section: section ``codi6`` complète ou partielle (enabled/port/
            baudrate/device/channels), fusionnée dans l'état courant.
        push: pousser les différences vers le MCU (``True`` par défaut).

    Returns:
        ``{"settings": dict, "push": dict|None}`` — l'état normalisé et le
        compte-rendu de la poussée (``None`` si ``push=False``).
    """
    from . import config as config_mod

    with _state_lock:
        previous = copy.deepcopy(_ensure_settings())
        current = copy.deepcopy(previous)
        if isinstance(section, dict):
            for key in ("enabled", "port", "baudrate"):
                if key in section:
                    current[key] = section[key]
            if isinstance(section.get("device"), dict):
                merged_device = dict(current.get("device") or {})
                merged_device.update(section["device"])
                current["device"] = merged_device
            if "channels" in section:
                current["channels"] = _merge_channels(
                    current.get("channels") or [], section["channels"])
        if isinstance(device, dict):
            merged_device = dict(current.get("device") or {})
            merged_device.update(device)
            current["device"] = merged_device
        if channels is not None:
            current["channels"] = _merge_channels(
                current.get("channels") or [], channels)
        normalized = config_mod.normalize_codi6(current)
        global _settings
        _settings = normalized

    # Le diff est calculé contre l'état d'AVANT la fusion : on n'envoie que
    # ce qui a réellement changé.
    push_result = (_dispatch(_state_commands(previous, normalized))
                   if push else None)
    return {"settings": copy.deepcopy(normalized), "push": push_result}


# ═══════════════════════════════════════════════════════════════════
# Encodage des commandes
# ═══════════════════════════════════════════════════════════════════

def _color_triplet(color: Any) -> str:
    """``[r, g, b]`` → ``"r,g,b"`` (borné 0..255, jamais d'exception)."""
    from . import config as config_mod
    red, green, blue = config_mod.sanitize_color(color)
    return f"{red},{green},{blue}"


def _channel_commands(ch_id: int, old: dict, new: dict) -> List[str]:
    """Lignes à envoyer pour passer du canal ``old`` au canal ``new``."""
    commands: List[str] = []
    if old.get("leds") != new.get("leds"):
        commands.append(f"CH {ch_id} LEDS {int(new.get('leds', 0))}")

    old_effect = old.get("effect") or {}
    new_effect = new.get("effect") or {}
    if old_effect.get("mode") != new_effect.get("mode"):
        commands.append(f"CH {ch_id} MODE {new_effect.get('mode')}")
    if old_effect.get("color") != new_effect.get("color"):
        commands.append(f"CH {ch_id} COLOR {_color_triplet(new_effect.get('color'))}")
    if old_effect.get("color2") != new_effect.get("color2"):
        commands.append(f"CH {ch_id} COLOR2 {_color_triplet(new_effect.get('color2'))}")
    if old_effect.get("speed") != new_effect.get("speed"):
        commands.append(f"CH {ch_id} SPEED {int(new_effect.get('speed', 0))}")
    if old_effect.get("brightness") != new_effect.get("brightness"):
        commands.append(
            f"CH {ch_id} BRIGHT {int(new_effect.get('brightness', 0))}")
    if old_effect.get("direction") != new_effect.get("direction"):
        commands.append(f"CH {ch_id} DIR {new_effect.get('direction')}")
    return commands


def _state_commands(old: dict, new: dict, force: bool = False) -> List[str]:
    """Lignes à envoyer pour passer de la section ``old`` à la section ``new``.

    Seuls les canaux 1..``MAX_CHANNELS`` (6) existent côté firmware.
    En mode ``force`` (connexion : l'état du MCU est inconnu), les canaux
    éteints ET sans LED déclarée sont ignorés — inutile d'écrire 40 lignes
    pour des connecteurs libres qui ne pilotent rien.
    """
    commands: List[str] = []

    old_fps = (old.get("device") or {}).get("fps")
    new_fps = (new.get("device") or {}).get("fps")
    if force or old_fps != new_fps:
        commands.append(f"GLOBAL FPS {int(new_fps or 25)}")

    old_channels = {ch.get("id"): ch for ch in (old.get("channels") or [])}
    for new_channel in (new.get("channels") or []):
        ch_id = new_channel.get("id")
        if not isinstance(ch_id, int) or not 1 <= ch_id <= MAX_CHANNELS:
            continue
        if force:
            effect = new_channel.get("effect") or {}
            if int(new_channel.get("leds", 0) or 0) <= 0 \
                    and effect.get("mode", "off") == "off":
                continue          # canal libre : rien à piloter
            commands.extend(_channel_commands(ch_id, {}, new_channel))
        else:
            previous = old_channels.get(ch_id) or {}
            commands.extend(_channel_commands(ch_id, previous, new_channel))
    return commands


def codi6_layout(section: Any = None) -> dict:
    """Tranches effectives (quota partagé) d'une section ``codi6``.

    Retourne ``{"offsets": {id: offset}, "leds": {id: n},
    "total_leds": int, "quota": int, "remaining": int}``.
    L'offset d'un canal est la somme des ``leds`` des canaux précédents.
    """
    from . import config as config_mod

    section = section if isinstance(section, dict) else codi6_get_settings()
    channels = section.get("channels") or []
    quota = int((section.get("device") or {}).get("max_total_leds")
                or MAX_TOTAL_LEDS)
    offsets = config_mod.compute_offsets(
        [ch.get("leds", 0) for ch in channels], quota)
    total = sum(int(ch.get("leds", 0) or 0) for ch in channels)
    return {
        "offsets": {ch.get("id"): offset
                    for ch, offset in zip(channels, offsets)},
        "leds": {ch.get("id"): int(ch.get("leds", 0) or 0)
                 for ch in channels},
        "total_leds": total,
        "quota": quota,
        "remaining": max(0, quota - total),
    }


def _run_commands(commands: List[str]) -> dict:
    """Envoie une liste de commandes, s'arrête à la première erreur.

    S'arrêter au premier échec est volontaire : la suite serait de toute
    façon rejetée (port fermé, device muet) et marteler le port ne fait
    qu'empirer les collisions avec le rendu du MCU.
    """
    sent: List[str] = []
    errors: List[str] = []
    ok = True
    for command in commands:
        result = _send(command)
        sent.append(command)
        if not result.get("ok"):
            ok = False
            errors.append(f"{command} → {result.get('error') or 'échec'}")
            break
    return {"ok": ok, "sent": sent, "errors": errors}


def codi6_push_channel(ch_id: int, cfg: dict) -> dict:
    """Pousse UN canal — **uniquement** les lignes qui diffèrent.

    Moins de trafic = moins de risque de collision avec le rendu du MCU
    (FastLED coupe les interruptions ~30 µs par LED). Le diff porte sur
    toute la section : une longueur qui change décale les tranches des
    canaux suivants, et le quota total peut en tronquer d'autres. L'état
    mémoire n'est aligné que si toutes les lignes ont été acquittées.

    Args:
        ch_id: numéro de canal 1..``MAX_CHANNELS`` (6).
        cfg: configuration partielle du canal (seules les clés fournies
            sont prises en compte ; ``effect`` est fusionné).

    Returns:
        ``{"ok", "sent": [...], "errors": [...], "skipped": bool}``.
    """
    from . import config as config_mod

    try:
        channel_id = int(ch_id)
    except (TypeError, ValueError):
        return {"ok": False, "sent": [], "errors": ["numéro de canal invalide"],
                "skipped": True}
    if not 1 <= channel_id <= MAX_CHANNELS:
        return {"ok": False, "sent": [],
                "errors": [f"canal {channel_id} hors 1..{MAX_CHANNELS}"],
                "skipped": True}

    patch = dict(cfg) if isinstance(cfg, dict) else {}
    patch["id"] = channel_id

    with _state_lock:
        current = copy.deepcopy(_ensure_settings())
    merged = _merge_channels(current.get("channels") or [], [patch])
    normalized = config_mod.normalize_codi6(
        dict(current, channels=merged))
    # Le diff porte sur TOUTE la section : changer la longueur d'un canal
    # décale les tranches des suivants, et le quota total peut en tronquer
    # d'autres — ces lignes-là doivent partir aussi.
    commands = _state_commands(current, normalized)

    result = _run_commands(commands)
    if result["ok"]:
        with _state_lock:
            _ensure_settings()["channels"] = copy.deepcopy(
                normalized["channels"])
    return {"ok": result["ok"], "sent": result["sent"],
            "errors": result["errors"], "skipped": False}


def _dispatch(commands: List[str], non_blocking: bool = False) -> dict:
    """Envoie (ou planifie) une liste de commandes déjà calculée."""
    if not commands:
        return {"ok": True, "sent": [], "errors": [], "queued": 0,
                "async": False, "unchanged": True}
    if non_blocking:
        threading.Thread(target=_run_commands, args=(commands,), daemon=True,
                         name="codi6-apply").start()
        return {"ok": True, "sent": [], "errors": [], "queued": len(commands),
                "async": True, "unchanged": False}
    result = _run_commands(commands)
    result.update({"queued": len(commands), "async": False,
                   "unchanged": False})
    return result


def codi6_apply_state(section: Any, non_blocking: bool = False,
                      force: bool = False) -> dict:
    """Applique une section ``codi6`` complète au MCU (diff seulement).

    Args:
        section: section ``codi6`` (normalisée par ``normalize_codi6``).
        non_blocking: ``True`` → l'envoi part dans un thread daemon et la
            fonction rend la main immédiatement (utilisé par la reprise
            au démarrage et par ``/api/restore``).
        force: ``True`` → réémet tout (connexion : l'état du MCU est inconnu).

    Returns:
        ``{"ok", "sent": [...], "errors": [...], "queued": int, "async": bool}``
    """
    from . import config as config_mod

    target = config_mod.normalize_codi6(section)
    with _state_lock:
        global _settings
        previous = copy.deepcopy(_ensure_settings())
        _settings = target

    commands = _state_commands(previous, target, force=force)
    return _dispatch(commands, non_blocking)


def codi6_save_eeprom() -> dict:
    """Demande au MCU d'écrire son état courant en EEPROM (``SAVE``)."""
    result = _send("SAVE")
    return {"ok": result["ok"], "ack": result["ack"],
            "error": result["error"]}


# ═══════════════════════════════════════════════════════════════════
# Connexion / déconnexion
# ═══════════════════════════════════════════════════════════════════

def _is_connected_locked() -> bool:
    """``connected`` = port ouvert ET commande acquittée récemment.

    Aucun readback fiable n'existe côté MCU : sans acquittement récent,
    on ne prétend pas être connecté. Doit être appelé sous ``_lock``.
    """
    if _port is None or _last_ack_at <= 0.0:
        return False
    return (time.monotonic() - _last_ack_at) <= ACK_FRESH_SECONDS


def codi6_connect(timeout: float = READY_TIMEOUT,
                  preferred_port: Optional[str] = None) -> dict:
    """Ouvre le port et amorce le lien (idempotent).

    Séquence : détection → ouverture exclusive → ``PING``/``PONG`` (toutes
    les 300 ms jusqu'à ``timeout``) → ``VERSION`` → poussée complète de
    l'état mémoire.

    Returns:
        ``{"ok", "connected", "port", "firmware", "error"}`` — jamais
        d'exception ; ``ok=False`` si pyserial ou le device manque.
    """
    global _port, _port_name, _firmware_version

    if not codi6_available():
        return {"ok": False, "connected": False, "port": None,
                "firmware": None,
                "error": "pyserial n'est pas installé (pip install 'pyserial>=3.5')"}

    with _lock:
        if _port is not None:
            return {"ok": True, "connected": _is_connected_locked(),
                    "port": _port_name, "firmware": _firmware_version,
                    "error": None}

    detect = codi6_detect(preferred_port=preferred_port)
    port_name = detect.get("port")
    if not port_name:
        return {"ok": False, "connected": False, "port": None,
                "firmware": None,
                "error": detect.get("error") or "Aucun CODI6 détecté"}

    with _lock:
        if _port is not None:      # course entre deux appels
            return {"ok": True, "connected": _is_connected_locked(),
                    "port": _port_name, "firmware": _firmware_version,
                    "error": None}
        try:
            _port = _open_port(port_name)
        except Exception as exc:
            _port = None
            _port_name = None
            return {"ok": False, "connected": False, "port": port_name,
                    "firmware": None,
                    "error": f"ouverture de {port_name} impossible : {exc}"}
        _port_name = port_name
        _firmware_version = None

    # ── PING / PONG : le CH340 se réveille parfois lentement ──────
    deadline = time.monotonic() + max(0.1, float(timeout))
    ready = False
    while time.monotonic() < deadline:
        if _send("PING").get("ok"):
            ready = True
            break
        time.sleep(PING_RETRY_DELAY)
    if not ready:
        codi6_close()
        return {"ok": False, "connected": False, "port": port_name,
                "firmware": None,
                "error": "aucune réponse au PING (port occupé ou MCU muet ?)"}

    version = _send("VERSION")
    if version.get("ok"):
        parts = version["ack"].split()
        _firmware_version = parts[-1] if parts else None

    # ── Poussée initiale : l'état du MCU est inconnu, on réémet tout ──
    apply_result = codi6_apply_state(codi6_get_settings(), force=True)

    with _lock:
        connected = _is_connected_locked()
    return {"ok": True, "connected": connected, "port": _port_name,
            "firmware": _firmware_version,
            "error": None if apply_result.get("ok") else
                     (apply_result.get("errors") or [None])[0]}


def codi6_close() -> dict:
    """Ferme le port série (idempotent) et oublie l'état du lien."""
    global _port, _port_name, _last_ack_at, _firmware_version

    with _lock:
        port = _port
        _port = None
        _port_name = None
        _last_ack_at = 0.0
        _firmware_version = None
    if port is not None:
        try:
            port.close()
        except Exception as exc:  # pragma: no cover - close() ne lève pas
            _logger.debug("codi6 : fermeture du port : %s", exc)
    return {"ok": True, "connected": False}


def codi6_status(probe: bool = False) -> dict:
    """Statut du CODI6 pour l'API (jamais d'exception).

    Args:
        probe: si le port est ouvert et que le dernier acquittement est
            périmé, envoie un ``PING`` pour rafraîchir ``connected``.

    Returns:
        ``{"available", "detected", "port", "connected", "firmware",
        "channels", "error"}``.
    """
    detect = codi6_detect()
    with _lock:
        open_name = _port_name
        connected = _is_connected_locked()
        port_open = _port is not None
        firmware = _firmware_version
    if probe and port_open and not connected:
        if _send("PING").get("ok"):
            with _lock:
                connected = _is_connected_locked()
    with _state_lock:
        channels = copy.deepcopy(_ensure_settings().get("channels") or [])
    return {
        "available": detect["available"],
        "detected": detect["detected"],
        "port": open_name or detect["port"],
        "connected": connected,
        "firmware": firmware,
        "channels": channels,
        "error": detect["error"],
    }


# ═══════════════════════════════════════════════════════════════════
# Firmware : informations et flash
# ═══════════════════════════════════════════════════════════════════

def _firmware_dir() -> Path:
    """Dossier ``firmware/codi6`` à la racine du projet."""
    return Path(__file__).resolve().parent.parent / "firmware" / FIRMWARE_DIR_NAME


def codi6_firmware_info() -> dict:
    """Métadonnées du firmware (``firmware/codi6/codi6.info.json``).

    Le fichier est produit par la compilation (version, sha256, taille RAM
    et flash, date). Tant que le firmware n'a pas été compilé, ses champs
    de binaire restent ``None`` — on ne fabrique pas un sha256 de façade.

    Returns:
        ``{"version", "sha256", "built_at", "built", "ram_bytes",
        "flash_bytes", "path", "hex_present", "avrdude", "error"}``.
    """
    directory = _firmware_dir()
    info_path = directory / FIRMWARE_INFO_NAME
    result: Dict[str, Any] = {
        "version": None,
        "sha256": None,
        "built_at": None,
        "built": False,
        "ram_bytes": None,
        "flash_bytes": None,
        "source_sha256": None,
        "max_channels": None,
        "max_total_leds": None,
        "max_leds_per_channel": None,
        "memory_model": None,
        "protocol_version": None,
        "board_pins": None,
        "path": str(info_path),
        "hex_present": False,
        "hex_path": None,
        "avrdude": shutil.which("avrdude"),
        "error": None,
    }
    try:
        data = json.loads(info_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        result["error"] = f"{FIRMWARE_INFO_NAME} introuvable ({info_path})"
        data = {}
    except (OSError, ValueError) as exc:
        result["error"] = f"{FIRMWARE_INFO_NAME} illisible : {exc}"
        data = {}
    if isinstance(data, dict):
        for key in result:
            if key in ("path", "avrdude", "hex_present", "hex_path", "error"):
                continue
            if key in data:
                result[key] = data[key]
    for candidate in FIRMWARE_HEX_CANDIDATES:
        hex_path = directory / candidate
        if hex_path.is_file():
            result["hex_present"] = True
            result["hex_path"] = str(hex_path)
            break
    return result


def _flash_target_hex(hex_path: Optional[str] = None
                      ) -> Tuple[Optional[str], Optional[str]]:
    """Résout le ``.hex`` à flasher — **toujours** dans ``firmware/codi6/``.

    Un chemin hors de ce dossier est refusé : on ne flashe JAMAIS un binaire
    fourni par l'appelant (aucun téléversement de fichier utilisateur). Par
    défaut c'est le ``.hex`` de l'image (``FIRMWARE_HEX_CANDIDATES``).

    Returns:
        ``(chemin, erreur)`` — exactement l'un des deux est ``None``.
    """
    directory = _firmware_dir().resolve()
    if hex_path:
        try:
            candidate = Path(hex_path).resolve()
        except (OSError, ValueError) as exc:
            return None, f"chemin de binaire invalide : {exc}"
        if candidate != directory and directory not in candidate.parents:
            return None, ("binaire refusé : seul le .hex embarqué dans "
                          f"{directory} peut être flashé")
    else:
        for name in FIRMWARE_HEX_CANDIDATES:
            candidate = directory / name
            if candidate.is_file():
                break
        else:
            return None, ("aucun binaire compilé dans firmware/codi6/ "
                          "(codi6.ino.hex)")
    if not candidate.is_file():
        return None, f"binaire introuvable : {candidate}"
    if candidate.suffix.lower() != ".hex":
        return None, f"binaire refusé (extension attendue .hex) : {candidate}"
    return str(candidate), None


def _sha256_file(path: str) -> Optional[str]:
    """SHA-256 hexadécimal d'un fichier (``None`` si illisible)."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
    except OSError as exc:  # pragma: no cover - dépend du disque
        _logger.debug("codi6 : sha256 de %s : %s", path, exc)
        return None
    return digest.hexdigest()


def avrdude_command(port: str, hex_path: str,
                    avrdude: Optional[str] = None) -> List[str]:
    """Commande ``avrdude`` complète (liste d'arguments, jamais un shell).

    ``-c arduino`` = programmeur STK500 générique piloté par le DTR : c'est
    ce que fait l'IDE Arduino pour un UNO/CH340 à bootloader optiboot
    (``arduino_auto``/``wiring`` ne conviennent pas ici, voir
    ``firmware/codi6/README.md``).
    """
    return [
        avrdude or "avrdude",
        "-c", AVRDUDE_PROGRAMMER,
        "-p", AVRDUDE_MCU,
        "-P", str(port),
        "-b", str(AVRDUDE_BAUDRATE),
        "-U", f"flash:w:{hex_path}:i",
    ]


def _avrdude_error(returncode: Optional[int], stderr: str,
                   stdout: str) -> str:
    """Message d'échec lisible : dernière ligne utile de la sortie avrdude."""
    text = "\n".join(part for part in (stderr, stdout) if part).strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    detail = lines[-1] if lines else "aucune sortie"
    if len(detail) > 240:
        detail = detail[:237] + "..."
    return f"avrdude a échoué (code {returncode}) : {detail}"


def _reconnect_after_flash(port_name: str) -> dict:
    """Rouvre le port et ré-applique l'état mémoire après un flash.

    Le MCU vient de redémarrer : son état est inconnu. ``codi6_connect``
    fait PING/PONG (avec réessais : le CH340 ré-énumère) puis une poussée
    **forcée** de l'état mémoire — exactement ce qu'il faut après un reset
    DTR. Jamais d'exception.
    """
    if not codi6_available():
        return {"ok": False, "connected": False, "port": None,
                "firmware": None,
                "error": "pyserial n'est pas installé (pip install 'pyserial>=3.5')"}
    timeout = max(READY_TIMEOUT, FLASH_RECONNECT_TIMEOUT)
    try:
        return codi6_connect(timeout=timeout, preferred_port=port_name)
    except Exception as exc:  # pragma: no cover - codi6_connect ne lève pas
        return {"ok": False, "connected": False, "port": port_name,
                "firmware": None,
                "error": f"réouverture impossible : {exc}"}


def codi6_flash(port: Optional[str] = None, timeout: float = FLASH_TIMEOUT,
                hex_path: Optional[str] = None) -> dict:
    """Flashe le firmware **embarqué** (``firmware/codi6/*.hex``) via avrdude.

    Séquence :

      1. validations honnêtes — ``avrdude`` dans le PATH, ``.hex`` présent
         dans ``firmware/codi6/`` (jamais un binaire fourni par l'appelant),
         port série résolu (argument → port ouvert → détection) ;
      2. **fermeture** du port détenu par le daemon (le port est exclusif et
         avrdude a besoin du DTR pour entrer dans le bootloader) ;
      3. ``avrdude -c arduino -p m328p -P <port> -b 115200 -U
         flash:w:<hex>:i`` (``subprocess.run``, liste d'arguments, timeout) ;
      4. **réouverture** du port + ré-application forcée de l'état mémoire
         (le MCU redémarre : son état est inconnu, comme après un reset DTR).

    Args:
        port: port série à utiliser (défaut : port ouvert puis détection).
        timeout: borne d'exécution d'avrdude (s).
        hex_path: **interne** — doit désigner un fichier de
            ``firmware/codi6/`` ; tout autre chemin est refusé.

    Returns:
        ``{"ok", "flashed", "implemented", "busy", "port", "hex",
        "sha256", "avrdude", "command", "returncode", "duration_s",
        "stdout", "stderr", "error", "reconnect", "firmware"}`` — jamais
        d'exception.
    """
    info = codi6_firmware_info()
    avrdude = info.get("avrdude")
    target_hex, hex_error = _flash_target_hex(hex_path)
    port_name = port or _port_name or codi6_detect().get("port")
    result: Dict[str, Any] = {
        "ok": False,
        "flashed": False,
        "implemented": True,
        "busy": False,
        "port": port_name,
        "hex": target_hex,
        "sha256": None,
        "avrdude": avrdude,
        "command": None,
        "returncode": None,
        "duration_s": None,
        "stdout": "",
        "stderr": "",
        "error": None,
        "reconnect": None,
        "firmware": info,
    }

    reasons: List[str] = []
    if not avrdude:
        reasons.append("avrdude introuvable dans le PATH")
    if hex_error:
        reasons.append(str(hex_error))
    if not port_name:
        reasons.append("aucun port série CODI6 (détection vide)")
    elif not isinstance(port_name, str) or not port_name.startswith("/dev/"):
        reasons.append(f"port série invalide : {port_name!r}")
    if reasons:
        result["error"] = " ; ".join(reasons)
        return result

    if not _flash_lock.acquire(blocking=False):
        result["busy"] = True
        result["error"] = "un flash est déjà en cours"
        return result
    try:
        result["sha256"] = _sha256_file(target_hex)
        # 1) Libérer le port : avrdude l'ouvre en exclusif et joue le DTR.
        codi6_close()

        # 2) avrdude (liste d'arguments : aucun shell, aucun quoting).
        command = avrdude_command(port_name, target_hex, avrdude)
        result["command"] = command
        started = time.monotonic()
        flashed = False
        try:
            proc = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=max(1.0, float(timeout)),
                check=False,
            )
            result["returncode"] = proc.returncode
            result["stdout"] = (proc.stdout or "")[-4000:]
            result["stderr"] = (proc.stderr or "")[-4000:]
            flashed = proc.returncode == 0
            if not flashed:
                result["error"] = _avrdude_error(
                    proc.returncode, proc.stderr or "", proc.stdout or "")
        except FileNotFoundError:
            result["error"] = f"avrdude introuvable ({avrdude})"
        except subprocess.TimeoutExpired:
            result["error"] = (f"avrdude n'a pas terminé en "
                               f"{float(timeout):.0f} s (flash interrompu)")
        except OSError as exc:
            result["error"] = f"avrdude non exécutable : {exc}"
        result["duration_s"] = round(time.monotonic() - started, 2)
        result["flashed"] = flashed

        # 3) Rouvrir le port et ré-appliquer l'état courant, que le flash
        #    ait réussi (le MCU redémarre) ou non (on ne laisse pas le
        #    boîtier sans lien).
        reconnect = _reconnect_after_flash(port_name)
        result["reconnect"] = reconnect
        if not reconnect.get("ok"):
            reconnect_error = str(reconnect.get("error") or "échec")
            if result["error"]:
                result["error"] += f" ; port non rouvert : {reconnect_error}"
            elif flashed:
                result["error"] = ("firmware flashé mais port non rouvert : "
                                   + reconnect_error)
            else:  # pragma: no cover - déjà couvert par le premier cas
                result["error"] = f"port non rouvert : {reconnect_error}"
        result["ok"] = bool(flashed and reconnect.get("ok"))
        if result["ok"]:
            result["error"] = None
        return result
    finally:
        _flash_lock.release()


# ═══════════════════════════════════════════════════════════════════
# Exposition publique
# ═══════════════════════════════════════════════════════════════════

__all__ = [
    "CODI6_VID",
    "CODI6_PID",
    "BAUDRATE",
    "READY_TIMEOUT",
    "ACK_TIMEOUT",
    "MAX_CHANNELS",
    "MAX_TOTAL_LEDS",
    "MAX_LEDS_PER_CHANNEL",
    "MAX_LINE",
    "ACK_FRESH_SECONDS",
    "codi6_available",
    "codi6_detect",
    "codi6_connect",
    "codi6_close",
    "codi6_status",
    "codi6_get_settings",
    "codi6_update_settings",
    "codi6_push_channel",
    "codi6_apply_state",
    "codi6_save_eeprom",
    "codi6_layout",
    "codi6_firmware_info",
    "codi6_flash",
    "avrdude_command",
    "AVRDUDE_PROGRAMMER",
    "AVRDUDE_MCU",
    "AVRDUDE_BAUDRATE",
    "FLASH_TIMEOUT",
]
