#!/usr/bin/env python3
"""Tests du backend CODI6 (vague 1) — matériel et pyserial simulés.

L'environnement de dev/CI n'a NI CODI6 NI ``pyserial`` NI ``/dev/ttyUSB*``.
Tout est donc injecté :

  * le transport série passe par UN seul point d'injection
    (``ballistix.codi6._send``) — un ``FakePort`` reproduit le firmware
    (``PONG 1``, ``OK …``, ``ERR …``, timeouts) ;
  * l'énumération USB passe par ``list_ports.comports`` (remplacé) ;
  * la config est isolée dans ``tmp_path`` (aucun fichier de l'utilisateur
    n'est touché).

On vérifie : détection (VID:PID, surcharge config, repli by-id, absence
d'énumération), normalisation de la section (6 canaux, bornes, `wired`
⇒ `leds`), encodage des commandes, diff (seules les lignes qui changent
sont envoyées), ACK/erreurs/timeouts, absence de pyserial (jamais
d'exception), absence de device (jamais d'exception), non-blocage au
démarrage (contrainte CI des 15 s), intégration Save/Cancel.

Lancement :
    python -m pytest tests/test_codi6.py -v
"""

import hashlib
import importlib.util
import json
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ballistix import codi6, config, kraken, server


# ═══════════════════════════════════════════════════════════════
# Doubles matériels
# ═══════════════════════════════════════════════════════════════

class FakePort:
    """Port série factice qui répond comme le firmware CODI6 2.0.0.

    Il tient un ÉTAT RÉEL (``self.state``, comme ``channels[]`` côté MCU) mis
    à jour par les commandes reçues, et répond à ``STATE`` avec cet état :
    c'est ce qui rend le readback testable pour de vrai (un canal resté
    « noir » côté MCU est un canal dont l'état diverge).

    ``replies`` force la réponse à une commande précise
    (``{"PING": "ERR BAD_VALUE"}``), ``silent`` simule un MCU muet et
    ``version`` la version annoncée (``1.0.0`` = modèle d'effets 1.x).
    """

    def __init__(self, replies=None, silent=False, version="2.0.0"):
        self.replies = dict(replies or {})
        self.silent = silent
        self.version = version
        self.written = []
        self.closed = False
        self.in_waiting = 0
        self._buffer = b""
        self.fps = 25
        # état réel du « MCU » (stateDefaults() du firmware)
        self.state = {
            ch: {"leds": 18 if ch <= 4 else 0, "anim": "off",
                 "palette": "uni", "colors": [[255, 80, 0], [255, 0, 0]],
                 "speed": 50, "brightness": 60, "direction": "fwd",
                 "depth": 30}
            for ch in range(1, 7)
        }

    # ── API pyserial minimale ────────────────────────────────────
    def write(self, data):
        line = data.decode("ascii", "replace").strip()
        self.written.append(line)
        if not self.silent:
            reply = self.replies.get(line, self._firmware(line))
            if reply is not None:
                self._buffer += (reply + "\n").encode("ascii")
                self.in_waiting = len(self._buffer)
        return len(data)

    def read(self, size=1):
        chunk = self._buffer[:size]
        self._buffer = self._buffer[size:]
        self.in_waiting = len(self._buffer)
        return chunk

    def close(self):
        self.closed = True

    # ── Firmware simulé ──────────────────────────────────────────
    def state_line(self):
        """Ligne ``STATE`` v2 construite depuis l'état réel simulé."""
        parts = []
        for ch in range(1, 7):
            s = self.state[ch]
            parts.append(
                "%d:%d,%s,%s,%d,%d,%d,%d,%d,%d,%d,%d,%s,%d" % (
                    ch, s["leds"], s["anim"], s["palette"],
                    s["colors"][0][0], s["colors"][0][1], s["colors"][0][2],
                    s["colors"][1][0], s["colors"][1][1], s["colors"][1][2],
                    s["speed"], s["brightness"], s["direction"], s["depth"]))
        return "STATE %s;FPS=%d" % (";".join(parts), self.fps)

    def _firmware(self, line):
        """Réponses du firmware (firmware/codi6/codi6.ino, version 2.0.0)."""
        upper = line.upper()
        if upper == "PING":
            return "PONG 1"
        if upper == "VERSION":
            return "VERSION %s" % self.version
        if upper == "STATE":
            return self.state_line()
        if upper in ("APPLY", "SAVE"):
            return f"OK {upper}"
        if upper.startswith("GLOBAL FPS "):
            try:
                self.fps = int(upper.split()[-1])
            except ValueError:
                return "ERR BAD_VALUE"
            return upper.replace("GLOBAL FPS", "OK GLOBAL FPS")
        if upper.startswith("CH "):
            parts = upper.split()
            if len(parts) == 4 and parts[2] in ("LEDS", "SPEED", "BRIGHT",
                                                "DEPTH", "ANIM", "PALETTE",
                                                "DIR"):
                self._apply(parts)
                return " ".join(["OK", "CH", parts[1], parts[2], parts[3]])
            if len(parts) == 4 and parts[2] in ("COLOR", "COLOR2",
                                                "MODE"):
                self._apply(parts)
                return " ".join(["OK", "CH", parts[1], parts[2]])
        return "ERR UNKNOWN_CMD"

    ANIMS = ("off", "static", "pulse", "incandescence", "scroll")
    PALETTES = ("uni", "deux", "degrade", "arcenciel", "feu")
    LEGACY = {"off": ("off", "uni"), "static": ("static", "uni"),
              "rainbow": ("scroll", "arcenciel"), "breathe": ("pulse", "uni"),
              "chase": ("scroll", "deux"), "fire": ("incandescence", "uni")}

    def _apply(self, parts):
        """Met à jour l'état simulé comme le firmware (best effort)."""
        ch = int(parts[1])
        field, value = parts[2], parts[3]
        target = self.state[ch]
        if field == "LEDS":
            target["leds"] = int(value)
        elif field == "SPEED":
            target["speed"] = int(value)
        elif field == "BRIGHT":
            target["brightness"] = int(value)
        elif field == "DEPTH":
            target["depth"] = int(value)
        elif field == "DIR":
            target["direction"] = value.lower()
        elif field == "ANIM":
            target["anim"] = value.lower()
        elif field == "PALETTE":
            target["palette"] = value.lower()
        elif field in ("COLOR", "COLOR2"):
            index = 0 if field == "COLOR" else 1
            target["colors"][index] = [int(p) for p in value.split(",")]
        elif field == "MODE":
            anim, palette = self.LEGACY.get(value.lower(), ("off", "uni"))
            target["anim"] = anim
            target["palette"] = palette


class FakePortInfo:
    """Entrée de ``serial.tools.list_ports.comports()``."""

    def __init__(self, device, vid=None, pid=None, description="",
                 manufacturer="", serial_number=""):
        self.device = device
        self.vid = vid
        self.pid = pid
        self.description = description
        self.manufacturer = manufacturer
        self.serial_number = serial_number


class FakeSerialModule:
    """Module ``serial`` factice (``codi6_available()`` devient vrai)."""

    def __init__(self, opened=None):
        self.opened = opened if opened is not None else []

    def Serial(self, port=None, **kwargs):   # noqa: N802 - API pyserial
        self.opened.append((port, kwargs))
        raise OSError(f"port fictif {port}")


def _fake_list_ports(entries):
    """Faux module ``serial.tools.list_ports``."""
    return types.SimpleNamespace(comports=lambda: list(entries))


@pytest.fixture(autouse=True)
def reset_codi6():
    """État module remis à zéro avant ET après chaque test."""
    def _reset():
        with codi6._lock:
            port = codi6._port
            codi6._port = None
            codi6._port_name = None
            codi6._last_ack_at = 0.0
            codi6._firmware_version = None
        if port is not None:
            try:
                port.close()
            except Exception:
                pass
        with codi6._state_lock:
            codi6._settings = None
    _reset()
    yield
    _reset()


@pytest.fixture()
def cfgdir(tmp_path, monkeypatch):
    """Config isolée dans ``tmp_path`` (settings ``codi6.port`` inclus)."""
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "cfg" / "config.json")
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path / "cfg" / "backups")
    return tmp_path / "cfg" / "config.json"


@pytest.fixture()
def with_pyserial(monkeypatch):
    """Rend ``codi6_available()`` vrai avec une énumération vide."""
    fake_serial = FakeSerialModule()
    monkeypatch.setattr(codi6, "serial", fake_serial)
    monkeypatch.setattr(codi6, "list_ports", _fake_list_ports([]))
    return fake_serial


@pytest.fixture()
def attached(monkeypatch):
    """Port ouvert factice + capture des commandes envoyées."""
    port = FakePort()
    monkeypatch.setattr(codi6, "_port", port)
    monkeypatch.setattr(codi6, "_port_name", "/dev/ttyUSB0")
    return port


# ═══════════════════════════════════════════════════════════════
# 1. Disponibilité / absence de pyserial
# ═══════════════════════════════════════════════════════════════

def test_pyserial_absent_never_raises(monkeypatch, cfgdir):
    """Sans pyserial : aucune exception, tout répond « indisponible »."""
    monkeypatch.setattr(codi6, "serial", None)
    monkeypatch.setattr(codi6, "list_ports", None)

    assert codi6.codi6_available() is False

    detect = codi6.codi6_detect()
    assert detect["available"] is False
    assert detect["detected"] is False
    assert detect["port"] is None
    assert "pyserial" in detect["error"]

    status = codi6.codi6_status()
    assert status["available"] is False
    assert status["connected"] is False

    assert codi6.codi6_connect()["ok"] is False
    assert codi6.codi6_close()["ok"] is True
    # Les réglages mémoire restent consultables (6 canaux).
    assert len(codi6.codi6_get_settings()["channels"]) == 6


def test_available_when_pyserial_present(with_pyserial):
    assert codi6.codi6_available() is True


# ═══════════════════════════════════════════════════════════════
# 2. Détection
# ═══════════════════════════════════════════════════════════════

def test_detect_finds_device_by_vid_pid(monkeypatch, cfgdir, with_pyserial):
    entries = [
        FakePortInfo("/dev/ttyS0", vid=0x8086, pid=0x0001, description="ttyS0"),
        FakePortInfo("/dev/ttyUSB0", vid=codi6.CODI6_VID, pid=codi6.CODI6_PID,
                     description="USB Serial", manufacturer="1a86"),
    ]
    monkeypatch.setattr(codi6, "list_ports", _fake_list_ports(entries))

    detect = codi6.codi6_detect()
    assert detect["available"] is True
    assert detect["detected"] is True
    assert detect["port"] == "/dev/ttyUSB0"
    assert detect["port_source"] == "auto"
    assert len(detect["devices"]) == 1
    assert detect["devices"][0]["vid"] == "1a86"
    assert detect["devices"][0]["pid"] == "7523"
    assert detect["error"] is None


def test_detect_ignores_other_vid_pid(monkeypatch, cfgdir, with_pyserial):
    entries = [FakePortInfo("/dev/ttyUSB1", vid=0x1234, pid=0x5678)]
    monkeypatch.setattr(codi6, "list_ports", _fake_list_ports(entries))
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])

    detect = codi6.codi6_detect()
    assert detect["detected"] is False
    assert detect["port"] is None
    assert detect["devices"] == []
    assert "Aucun CODI6" in detect["error"]


def test_detect_config_port_override(monkeypatch, cfgdir, with_pyserial):
    """``codi6.port`` en config gagne sur l'énumération."""
    entries = [FakePortInfo("/dev/ttyUSB0", vid=codi6.CODI6_VID,
                            pid=codi6.CODI6_PID)]
    monkeypatch.setattr(codi6, "list_ports", _fake_list_ports(entries))

    cfg = config.load()
    cfg["codi6"]["port"] = "/dev/ttyUSB7"
    config.save(cfg)

    detect = codi6.codi6_detect()
    assert detect["port"] == "/dev/ttyUSB7"
    assert detect["port_source"] == "config"
    assert detect["detected"] is True      # le device reste vu sur le bus
    assert detect["devices"][0]["device"] == "/dev/ttyUSB0"


def test_detect_config_port_without_bus_device_is_still_detected(
        monkeypatch, cfgdir, with_pyserial):
    """C6 : un port imposé par config.json COMPTE comme détecté.

    Avant : ``detected`` valait False quand l'énumération était vide alors
    que la config donnait un port — l'UI annonçait « aucun CODI6 détecté »
    alors qu'on savait quoi ouvrir.
    """
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])
    cfg = config.load()
    cfg["codi6"]["port"] = "/dev/ttyUSB7"
    config.save(cfg)

    detect = codi6.codi6_detect()
    assert detect["port"] == "/dev/ttyUSB7"
    assert detect["port_source"] == "config"
    assert detect["detected"] is True
    assert detect["devices"] == []
    assert detect["error"] is None


def test_detect_by_id_glob_fallback(monkeypatch, cfgdir, with_pyserial):
    """Énumération muette mais nom udev stable présent → repli by-id."""
    monkeypatch.setattr(codi6, "_by_id_ports",
                        lambda: ["/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0"])

    detect = codi6.codi6_detect()
    assert detect["detected"] is True
    assert detect["port_source"] == "by-id"
    assert detect["port"] == "/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0"
    assert detect["error"] is None


def test_detect_enumeration_error_is_reported(monkeypatch, cfgdir, with_pyserial):
    """Une énumération qui lève n'empêche pas la détection by-id."""
    def boom():
        raise OSError("udev indisponible")

    monkeypatch.setattr(codi6, "list_ports",
                        types.SimpleNamespace(comports=boom))
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])

    detect = codi6.codi6_detect()
    assert detect["detected"] is False
    assert "udev" in detect["error"]


def test_detect_no_device_no_exception(monkeypatch, cfgdir, with_pyserial):
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])
    detect = codi6.codi6_detect()
    assert detect == {
        "available": True, "detected": False, "port": None,
        "port_source": None, "devices": [],
        "error": "Aucun CODI6 détecté (VID:PID 1a86:7523)",
    }


# ═══════════════════════════════════════════════════════════════
# 3. Normalisation de la config
# ═══════════════════════════════════════════════════════════════

def test_normalize_defaults_six_channels():
    section = config.normalize_codi6(None)
    assert len(section["channels"]) == 6
    assert [ch["id"] for ch in section["channels"]] == [1, 2, 3, 4, 5, 6]
    assert [ch["pin"] for ch in section["channels"][:4]] == [6, 5, 3, 9]
    assert [ch["wired"] for ch in section["channels"]] == [
        True, True, True, True, False, False]
    assert [ch["leds"] for ch in section["channels"]] == [18, 18, 18, 18, 0, 0]
    # Modèle « palette × animation » : les 4 canaux câblés par défaut
    assert section["channels"][0]["effect"]["anim"] == "incandescence"
    assert section["channels"][0]["effect"]["palette"] == "uni"
    assert section["channels"][0]["effect"]["depth"] == 30
    assert section["channels"][0]["effect"]["colors"] == [[255, 80, 0],
                                                           [255, 0, 0]]
    assert "mode" not in section["channels"][0]["effect"]
    assert section["channels"][4]["effect"]["anim"] == "off"
    assert section["device"] == {"max_channels": 6,
                                 "max_total_leds": 192,
                                 "max_leds_per_channel": 90,
                                 "fps": 25}
    assert section["enabled"] is True
    assert section["port"] is None
    assert section["baudrate"] == 115200


def test_normalize_bounds():
    raw = {
        "port": "COM3",                   # pas /dev/... → None
        "baudrate": 9999999,
        "device": {"fps": 999, "max_channels": 99, "max_total_leds": 5000,
                   "max_leds_per_channel": 500},
        "channels": [
            {"id": 1, "leds": 999, "wired": True, "pin": 99,
             "effect": {"mode": "strobe", "color": [999, -5, 3],
                        "color2": "rouge", "speed": 300,
                        "brightness": -40, "direction": "diagonal"}},
            {"id": 2, "leds": 18, "wired": False, "pin": 7},
            {"id": 3, "leds": -1},
        ],
    }
    section = config.normalize_codi6(raw)
    assert section["port"] is None
    assert section["baudrate"] <= 1000000
    assert section["device"]["fps"] == 60
    assert section["device"]["max_channels"] == 6
    assert section["device"]["max_total_leds"] == 192
    assert section["device"]["max_leds_per_channel"] == 90

    ch1 = section["channels"][0]
    assert ch1["leds"] == 90                     # borne d'UN canal
    assert ch1["pin"] == 6                       # broche par défaut du canal 1
    assert ch1["effect"]["anim"] == "off"        # mode legacy inconnu
    assert ch1["effect"]["palette"] == "uni"
    assert ch1["effect"]["colors"][0] == [255, 0, 3]
    assert ch1["effect"]["colors"][1] == [0, 0, 0]  # forme invalide → noir
    assert ch1["effect"]["speed"] == 100
    assert ch1["effect"]["brightness"] == 0
    assert ch1["effect"]["direction"] == "fwd"
    assert ch1["effect"]["depth"] == 30

    ch2 = section["channels"][1]
    assert ch2["wired"] is False
    assert ch2["leds"] == 0                      # non câblé ⇒ 0 LED
    assert ch2["pin"] is None

    assert section["channels"][2]["leds"] == 0   # négatif → 0


# ── Quota de LED total partagé ────────────────────────────────

def test_quota_default_sum_below_quota(cfgdir):
    """4 × 18 = 72 LEDs sur un quota de 192 : aucune troncature."""
    section = config.normalize_codi6({})
    assert sum(ch["leds"] for ch in section["channels"]) == 72
    assert config.compute_offsets([18, 18, 18, 18, 0, 0]) == [0, 18, 36, 54, 72, 72]


def test_quota_truncates_when_sum_exceeds():
    """6 × 90 = 540 > 192 : on alloue canal par canal (min(déclaré, reste))."""
    raw = {"channels": [{"id": i, "wired": True, "leds": 90}
                        for i in range(1, 7)]}
    section = config.normalize_codi6(raw)
    assert [ch["leds"] for ch in section["channels"]] == [90, 90, 12, 0, 0, 0]
    assert sum(ch["leds"] for ch in section["channels"]) == 192
    # les offsets ne dépassent jamais le quota
    assert config.compute_offsets([ch["leds"] for ch in section["channels"]]) \
        == [0, 90, 180, 192, 192, 192]


def test_quota_respects_custom_total():
    raw = {"device": {"max_total_leds": 40},
           "channels": [{"id": 1, "wired": True, "leds": 18},
                        {"id": 2, "wired": True, "leds": 18},
                        {"id": 3, "wired": True, "leds": 18}]}
    section = config.normalize_codi6(raw)
    assert [ch["leds"] for ch in section["channels"]] == [18, 18, 4, 0, 0, 0]
    assert sum(ch["leds"] for ch in section["channels"]) == 40


def test_compute_offsets_is_a_pure_function():
    assert config.compute_offsets([]) == []
    assert config.compute_offsets([18]) == [0]
    assert config.compute_offsets([18, 0, 7]) == [0, 18, 18]
    # plafonnement au quota : on ne pointe jamais hors du tampon
    assert config.compute_offsets([90, 90, 12, 0], 192) == [0, 90, 180, 192]
    assert config.compute_offsets([500], 192) == [0]
    # entrées bizarres : jamais d'exception
    assert config.compute_offsets([None, "x", 18]) == [0, 0, 0]


def test_apply_led_quota_helper():
    assert config.apply_led_quota([18, 18, 18, 18, 0, 0], 192) == [18, 18, 18, 18, 0, 0]
    assert config.apply_led_quota([100, 100, 100], 192) == [100, 92, 0]
    assert config.apply_led_quota([18, 18, 18], 0) == [0, 0, 0]


def test_normalize_truncates_and_fills():
    raw = {"channels": [{"id": 9}, {"id": 2, "leds": 30}, "pas un canal"]}
    section = config.normalize_codi6(raw)
    assert [ch["id"] for ch in section["channels"]] == [1, 2, 3, 4, 5, 6]
    assert section["channels"][1]["leds"] == 30
    assert section["channels"][0]["leds"] == 18   # défaut du canal 1


def test_config_load_normalizes_codi6_section(cfgdir):
    """Un config.json avec une section codi6 corrompue reste exploitable."""
    cfgdir.parent.mkdir(parents=True, exist_ok=True)
    cfgdir.write_text(json.dumps({
        "version": 4,
        "codi6": {"channels": [{"id": 1, "leds": 12,
                                "effect": {"mode": "fire"}}],
                  "device": {"fps": "beaucoup"}},
    }))
    loaded = config.load()
    section = loaded["codi6"]
    assert len(section["channels"]) == 6
    assert section["channels"][0]["leds"] == 12
    assert section["device"]["fps"] == 25


def test_save_codi6_roundtrip(cfgdir):
    section = config.normalize_codi6({})
    section["channels"][3]["leds"] = 36
    section["channels"][0]["effect"]["anim"] = "scroll"
    section["channels"][0]["effect"]["palette"] = "deux"
    saved = config.save_codi6(section)
    assert saved["channels"][3]["leds"] == 36
    reloaded = config.load()["codi6"]
    assert reloaded["channels"][3]["leds"] == 36
    assert reloaded["channels"][0]["effect"]["anim"] == "scroll"
    assert reloaded["channels"][0]["effect"]["palette"] == "deux"


def test_legacy_mode_is_migrated_to_anim_times_palette():
    """Table de migration `mode` → (anim, palette) — miroir firmware/front."""
    table = config.CODI6_LEGACY_EFFECTS
    assert table["off"] == ("off", "uni")
    assert table["static"] == ("static", "uni")
    assert table["rainbow"] == ("scroll", "arcenciel")
    assert table["breathe"] == ("pulse", "uni")
    assert table["chase"] == ("scroll", "deux")
    assert table["fire"] == ("incandescence", "uni")
    for mode, (anim, palette) in table.items():
        migrated = config.normalize_codi6_effect({
            "mode": mode, "color": [1, 2, 3], "color2": [4, 5, 6],
            "speed": 20, "brightness": 40, "direction": "rev"})
        assert migrated["anim"] == anim
        assert migrated["palette"] == palette
        assert migrated["colors"] == [[1, 2, 3], [4, 5, 6]]
        assert "mode" not in migrated          # jamais ré-émis
        # IDEMPOTENT : repasser la sortie dans normalize ne change rien
        assert config.normalize_codi6_effect(migrated) == migrated


# ═══════════════════════════════════════════════════════════════
# 3bis. Libellés des connecteurs (renommage depuis l'interface)
# ═══════════════════════════════════════════════════════════════

def test_default_labels_are_neutral():
    """Les libellés par défaut ne présupposent AUCUN câblage réel."""
    section = config.normalize_codi6(None)
    assert [ch["label"] for ch in section["channels"]] == [
        "Connecteur 1", "Connecteur 2", "Connecteur 3",
        "Connecteur 4", "Connecteur 5", "Connecteur 6"]
    # Les broches, elles, restent figées par le firmware.
    assert [ch["pin"] for ch in section["channels"][:4]] == [6, 5, 3, 9]
    assert [ch["pin"] for ch in section["channels"][4:]] == [None, None]


def test_normalize_codi6_label_rules():
    """Espaces/newlines normalisés, borne 48, repli si vide ou non-chaîne."""
    assert config.normalize_codi6_label("  Façade  avant\n", "fb") == \
        "Façade avant"
    assert config.normalize_codi6_label("a\n\nb\tc", "fb") == "a b c"
    assert config.normalize_codi6_label("", "Connecteur 2") == "Connecteur 2"
    assert config.normalize_codi6_label("  \n\t ", "Connecteur 2") == \
        "Connecteur 2"
    assert config.normalize_codi6_label(None, "Connecteur 2") == "Connecteur 2"
    assert config.normalize_codi6_label(42, "Connecteur 2") == "Connecteur 2"
    assert config.normalize_codi6_label(["x"], "Connecteur 2") == \
        "Connecteur 2"
    bounded = config.normalize_codi6_label("x" * 200, "fb")
    assert config.CODI6_LABEL_MAX == 48
    assert bounded == "x" * 48
    assert len(bounded) == config.CODI6_LABEL_MAX


def test_normalize_codi6_accepts_and_bounds_label():
    section = config.normalize_codi6({"channels": [
        {"id": 2, "label": " Façade\nAvant "},
        {"id": 3, "label": "   "},             # vide ⇒ libellé par défaut
        {"id": 4, "label": "y" * 500},         # borné
        {"id": 5, "label": 12},                 # pas une chaîne ⇒ défaut
    ]})
    by_id = {ch["id"]: ch for ch in section["channels"]}
    assert by_id[2]["label"] == "Façade Avant"
    assert by_id[3]["label"] == "Connecteur 3"
    assert by_id[4]["label"] == "y" * config.CODI6_LABEL_MAX
    assert by_id[5]["label"] == "Connecteur 5"
    # IDEMPOTENT : repasser la sortie dans normalize ne change rien
    assert config.normalize_codi6(section)["channels"] == section["channels"]


def test_legacy_labels_are_kept_without_forced_migration():
    """Un config.json portant les anciens libellés les conserve tels quels."""
    section = config.normalize_codi6({"channels": [
        {"id": 1, "label": "Ventilo 1"},
        {"id": 4, "label": "Façade Lian Li Lancool II"},
    ]})
    assert section["channels"][0]["label"] == "Ventilo 1"
    assert section["channels"][3]["label"] == "Façade Lian Li Lancool II"
    # les canaux non mentionnés prennent le libellé NEUTRE par défaut
    assert section["channels"][1]["label"] == "Connecteur 2"


def test_renaming_a_channel_sends_nothing_to_the_mcu(attached):
    """``label`` est un libellé d'interface : AUCUN octet ne part au MCU."""
    result = codi6.codi6_update_settings(channels=[{"id": 2,
                                                   "label": "Façade"}])
    assert result["settings"]["channels"][1]["label"] == "Façade"
    assert attached.written == []
    assert result["push"]["sent"] == []
    assert result["push"]["nothing_to_push"] is True
    assert codi6.codi6_get_settings()["channels"][1]["label"] == "Façade"
    # Les autres canaux ne bougent pas (fusion par id).
    assert codi6.codi6_get_settings()["channels"][0]["label"] == \
        "Connecteur 1"


def test_route_channels_accepts_and_normalizes_label(cfgdir):
    with TestClient(server.app) as client:
        response = client.post("/api/codi6/channels", json={"channels": [
            {"id": 2, "label": "  Façade\nAvant  "},
            {"id": 3, "label": ""},
        ]})
    assert response.status_code == 200
    body = response.json()
    assert body["settings"]["channels"][1]["label"] == "Façade Avant"
    assert body["settings"]["channels"][2]["label"] == "Connecteur 3"
    assert body["push"]["nothing_to_push"] is True


def test_route_apply_renames_without_mcu_traffic(attached, cfgdir):
    with TestClient(server.app) as client:
        client.post("/api/codi6/apply",
                    json={"channels": [{"id": 1, "label": "Avant"}]})
        settings = client.get("/api/codi6/settings").json()
    assert settings["channels"][0]["label"] == "Avant"
    assert attached.written == []


# ═══════════════════════════════════════════════════════════════
# 4. Encodage des commandes / ACK / erreurs
# ═══════════════════════════════════════════════════════════════

def test_send_classifies_ok_and_err(attached):
    assert codi6._send("PING") == {"ok": True, "ack": "PONG 1", "error": None}
    reply = codi6._send("BLABLA")
    assert reply["ok"] is False
    assert reply["ack"] == "ERR UNKNOWN_CMD"
    assert reply["error"] == "ERR UNKNOWN_CMD"
    assert attached.written == ["PING", "BLABLA"]


def test_send_without_port(monkeypatch):
    """Port fermé → échec explicite, jamais d'exception."""
    result = codi6._send("PING")
    assert result["ok"] is False
    assert "non ouvert" in result["error"]


def test_send_rejects_overlong_line(attached):
    result = codi6._send("X" * (codi6.MAX_LINE + 1))
    assert result["ok"] is False
    assert attached.written == []


def test_send_timeout_on_silent_device(monkeypatch, cfgdir):
    """Un MCU muet donne un échec explicite (pas un faux ok)."""
    port = FakePort(silent=True)
    monkeypatch.setattr(codi6, "_port", port)
    monkeypatch.setattr(codi6, "_port_name", "/dev/ttyUSB0")
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)

    result = codi6._send("PING")
    assert result["ok"] is False
    assert "aucune réponse" in result["error"]
    assert codi6._last_ack_at == 0.0


def test_send_write_error_is_reported(monkeypatch, attached):
    def boom(_data):
        raise OSError("disque plein")

    monkeypatch.setattr(attached, "write", boom)
    result = codi6._send("PING")
    assert result["ok"] is False
    assert "écriture impossible" in result["error"]


def test_push_channel_encoding(monkeypatch, attached):
    """Protocole 2.0.0 : ANIM / PALETTE / DEPTH à la place de MODE."""
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    # état mémoire : canal 1 en « incandescence × uni » (défaut)
    result = codi6.codi6_push_channel(1, {
        "leds": 24,
        "effect": {"anim": "scroll", "palette": "degrade",
                   "colors": [[1, 2, 3], [4, 5, 6]],
                   "speed": 77, "brightness": 33, "direction": "bounce",
                   "depth": 45},
    })
    assert result["ok"] is True
    assert result["sent"] == [
        "CH 1 LEDS 24",
        "CH 1 ANIM scroll",
        "CH 1 PALETTE degrade",
        "CH 1 COLOR 1,2,3",
        "CH 1 COLOR2 4,5,6",
        "CH 1 SPEED 77",
        "CH 1 BRIGHT 33",
        "CH 1 DIR bounce",
        "CH 1 DEPTH 45",
    ]
    # Aucune commande MODE (alias legacy) sur un firmware 2.x
    assert not any(" MODE " in line for line in result["sent"])


def test_push_channel_legacy_firmware_uses_mode(monkeypatch, attached):
    """Firmware 1.x : un seul `CH n MODE <mode>` dérivé du couple."""
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    monkeypatch.setattr(codi6, "_firmware_version", "1.0.0")
    result = codi6.codi6_push_channel(1, {
        "leds": 24,
        "effect": {"anim": "scroll", "palette": "arcenciel",
                   "colors": [[1, 2, 3], [4, 5, 6]],
                   "speed": 77, "brightness": 33, "direction": "bounce",
                   "depth": 45},
    })
    assert result["ok"] is True
    assert result["sent"] == [
        "CH 1 LEDS 24",
        "CH 1 MODE rainbow",          # migration inverse
        "CH 1 COLOR 1,2,3",
        "CH 1 COLOR2 4,5,6",
        "CH 1 SPEED 77",
        "CH 1 BRIGHT 33",
        "CH 1 DIR fwd",               # `bounce` inconnu du 1.x
    ]
    assert not any("ANIM" in line or "PALETTE" in line or "DEPTH" in line
                   for line in result["sent"])


def test_push_channel_only_sends_differences(monkeypatch, attached):
    """Deuxième poussée identique → aucune ligne sur le fil."""
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    payload = {"effect": {"anim": "static", "colors": [[10, 20, 30],
                                                           [255, 0, 0]]}}
    first = codi6.codi6_push_channel(2, payload)
    assert first["sent"] == ["CH 2 ANIM static", "CH 2 COLOR 10,20,30"]
    sent_before = len(attached.written)

    second = codi6.codi6_push_channel(2, payload)
    assert second["ok"] is True
    assert second["sent"] == []
    assert len(attached.written) == sent_before

    # Un seul champ changé → une seule ligne.
    third = codi6.codi6_push_channel(2, {"effect": {"speed": 10}})
    assert third["sent"] == ["CH 2 SPEED 10"]


def test_run_commands_replays_a_garbled_line_once(monkeypatch):
    """Une ligne garbled par le lien est rejouée UNE fois avant l'échec.

    FastLED coupe les interruptions pendant tout le bit-bang d'une bande
    (~30 µs/LED) et l'ATmega328P n'a qu'un tampon RX de 2 octets : un octet
    reçu pendant un `show()` est perdu, la ligne arrive tronquée et le
    firmware répond ``ERR UNKNOWN_CMD`` à une commande valable (symptôme
    relevé sur le boîtier : ``CH 2 BRIGHT 41 → ERR UNKNOWN_CMD``).
    """
    calls = []

    def fake_send(command):
        calls.append(command)
        if len(calls) == 1:                     # 1re tentative : garbled
            return {"ok": False, "ack": "ERR UNKNOWN_CMD",
                    "error": "ERR UNKNOWN_CMD"}
        return {"ok": True, "ack": "OK CH 2 BRIGHT 41", "error": None}

    monkeypatch.setattr(codi6, "_send", fake_send)
    result = codi6._run_commands(["CH 2 BRIGHT 41"])
    assert result["ok"] is True
    assert result["errors"] == []
    assert result["retried"] == ["CH 2 BRIGHT 41"]
    assert calls == ["CH 2 BRIGHT 41", "CH 2 BRIGHT 41"]


def test_run_commands_reports_a_real_refusal_without_looping(monkeypatch):
    """Un refus RÉEL est déterministe : une seule reprise, puis l'erreur."""
    calls = []

    def fake_send(command):
        calls.append(command)
        return {"ok": False, "ack": "ERR BAD_VALUE", "error": "ERR BAD_VALUE"}

    monkeypatch.setattr(codi6, "_send", fake_send)
    result = codi6._run_commands(["CH 1 LEDS 90", "CH 1 ANIM scroll"])
    assert result["ok"] is False
    assert result["errors"] == ["CH 1 LEDS 90 → ERR BAD_VALUE"]
    # Deux envois pour la ligne refusée (original + reprise), pas plus,
    # et la suite de la liste n'est jamais partie.
    assert calls == ["CH 1 LEDS 90", "CH 1 LEDS 90"]
    assert result["sent"] == ["CH 1 LEDS 90", "CH 1 LEDS 90"]


def test_run_commands_does_not_replay_a_timeout(monkeypatch):
    """Un MCU muet / un port fermé n'est pas un garbling : pas de reprise."""
    calls = []

    def fake_send(command):
        calls.append(command)
        return {"ok": False, "ack": "",
                "error": "aucune réponse (timeout ACK)"}

    monkeypatch.setattr(codi6, "_send", fake_send)
    result = codi6._run_commands(["CH 2 BRIGHT 41"])
    assert result["ok"] is False
    assert result["retried"] == []
    assert calls == ["CH 2 BRIGHT 41"]


def test_push_channel_out_of_board_range(attached):
    """Canal 0 ou 7 : le firmware ne les connaît pas (1..6)."""
    result = codi6.codi6_push_channel(7, {"leds": 10})
    assert result["ok"] is False
    assert result["skipped"] is True
    assert attached.written == []

    assert codi6.codi6_push_channel(0, {})["skipped"] is True
    assert codi6.codi6_push_channel("x", {})["skipped"] is True


def test_push_channel_six_channels_supported(monkeypatch, attached):
    """Les connecteurs 5 et 6 existent aussi côté firmware (broches 10/11)."""
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    result = codi6.codi6_push_channel(5, {"wired": True, "leds": 12,
                                         "effect": {"anim": "static"}})
    assert result["ok"] is True
    assert result["sent"] == ["CH 5 LEDS 12", "CH 5 ANIM static"]

    result6 = codi6.codi6_push_channel(6, {"wired": True, "leds": 6})
    assert result6["sent"] == ["CH 6 LEDS 6"]


def test_push_channel_quota_cascade(monkeypatch, attached):
    """Quota dépassé : les canaux suivants sont tronqués ET poussés."""
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    first = codi6.codi6_push_channel(1, {"leds": 90})
    assert first["sent"] == ["CH 1 LEDS 90"]
    assert [c["leds"] for c in codi6.codi6_get_settings()["channels"]] \
        == [90, 18, 18, 18, 0, 0]

    second = codi6.codi6_push_channel(2, {"leds": 90})
    # 90 + 90 = 180 → le canal 3 ne garde que 12, le canal 4 tombe à 0
    assert second["sent"] == ["CH 2 LEDS 90", "CH 3 LEDS 12", "CH 4 LEDS 0"]
    assert [c["leds"] for c in codi6.codi6_get_settings()["channels"]] \
        == [90, 90, 12, 0, 0, 0]
    assert sum(c["leds"] for c in codi6.codi6_get_settings()["channels"]) \
        <= config.CODI6_MAX_TOTAL_LEDS


def test_layout_offsets_follow_declared_lengths():
    """Les tranches effectives suivent les longueurs déclarées."""
    section = config.normalize_codi6({"channels": [
        {"id": 1, "wired": True, "leds": 18},
        {"id": 2, "wired": True, "leds": 5},
        {"id": 3, "wired": True, "leds": 24},
        {"id": 4, "wired": True, "leds": 18},
    ]})
    layout = codi6.codi6_layout(section)
    assert layout["offsets"] == {1: 0, 2: 18, 3: 23, 4: 47, 5: 65, 6: 65}
    assert layout["total_leds"] == 65
    assert layout["quota"] == 192
    assert layout["remaining"] == 127


def test_push_channel_refuses_over_quota_length(monkeypatch, attached):
    """Une longueur folle est bornée par la borne d'UN canal (90)."""
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    result = codi6.codi6_push_channel(1, {"leds": 500})
    assert result["sent"] == ["CH 1 LEDS 90"]


def test_push_channel_keeps_memory_on_error(monkeypatch, attached):
    """Un ERR ne doit PAS aligner l'état mémoire sur la valeur refusée."""
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    attached.replies["CH 1 ANIM scroll"] = "ERR BAD_VALUE"
    before = codi6.codi6_get_settings()["channels"][0]["effect"]["anim"]

    result = codi6.codi6_push_channel(1, {"effect": {"anim": "scroll"}})
    assert result["ok"] is False
    assert codi6.codi6_get_settings()["channels"][0]["effect"]["anim"] == before


def test_apply_state_sends_fps_and_only_board_channels(monkeypatch, attached):
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    section = codi6.codi6_get_settings()
    section["device"]["fps"] = 40
    section["channels"][0]["effect"]["anim"] = "scroll"
    section["channels"][0]["effect"]["palette"] = "arcenciel"
    result = codi6.codi6_apply_state(section)

    assert result["ok"] is True
    assert result["sent"] == ["GLOBAL FPS 40", "CH 1 ANIM scroll",
                              "CH 1 PALETTE arcenciel"]
    # deuxième application : plus rien à envoyer
    assert codi6.codi6_apply_state(section)["unchanged"] is True


def test_apply_state_force_sends_everything(monkeypatch, attached):
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    result = codi6.codi6_apply_state(codi6.codi6_get_settings(), force=True)
    assert result["ok"] is True
    assert result["sent"][0] == "GLOBAL FPS 25"
    assert "CH 1 LEDS 18" in result["sent"]
    assert "CH 4 ANIM incandescence" in result["sent"]
    assert "CH 4 PALETTE uni" in result["sent"]
    assert "CH 4 DEPTH 30" in result["sent"]
    # les connecteurs libres (0 LED, mode off) ne produisent aucune ligne
    assert not any(line.startswith("CH 5") for line in result["sent"])
    assert not any(line.startswith("CH 6") for line in result["sent"])


def test_apply_state_nothing_to_push_is_distinct_from_a_push(
        monkeypatch, attached):
    """C4 : « rien à envoyer » porte un marqueur distinct.

    ``unchanged: True`` + ``ok: True`` sans plus de détail était
    indiscernable d'un vrai succès de poussée.
    """
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    section = codi6.codi6_get_settings()
    first = codi6.codi6_apply_state(section, force=True)
    assert first["ok"] is True
    assert first["nothing_to_push"] is False
    assert first["sent"][0] == "GLOBAL FPS 25"

    # Même état, sans force : le diff est vide.
    second = codi6.codi6_apply_state(section)
    assert second["unchanged"] is True
    assert second["nothing_to_push"] is True
    assert second["sent"] == []
    # aucun envoi en plus (hors le readback STATE de la 1re poussée)
    assert attached.written == first["sent"] + ["STATE"]



def test_apply_state_force_sends_wired_channels_even_when_off(
        monkeypatch, attached):
    """C4 : en ``force=True``, un canal CÂBLÉ éteint est réémis.

    Après un reset du MCU (EEPROM invalide) le boîtier est « tout off » :
    sauter les canaux éteints laissait le boîtier dans le noir alors qu'on
    prétendait avoir resynchronisé.
    """
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    section = codi6.codi6_get_settings()
    for channel in section["channels"]:
        channel["effect"]["anim"] = "off"
        if channel["id"] <= 4:
            channel["wired"] = True
    result = codi6.codi6_apply_state(section, force=True)
    assert result["ok"] is True
    assert result["nothing_to_push"] is False
    assert "CH 1 LEDS 18" in result["sent"]
    assert "CH 1 ANIM off" in result["sent"]
    assert "CH 4 ANIM off" in result["sent"]
    # les connecteurs libres (non câblés, 0 LED, off) restent muets
    assert not any(line.startswith("CH 5") for line in result["sent"])
    assert not any(line.startswith("CH 6") for line in result["sent"])


def test_dispatch_empty_reports_nothing_to_push():
    result = codi6._dispatch([])
    assert result["ok"] is True
    assert result["unchanged"] is True
    assert result["nothing_to_push"] is True
    assert result["sent"] == []


def test_apply_state_non_blocking_returns_immediately(monkeypatch, attached):
    """non_blocking : la main est rendue tout de suite, l'envoi suit."""
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    gate = threading.Event()
    original_send = codi6._send

    def slow_send(cmd):
        gate.wait(2.0)
        return original_send(cmd)

    monkeypatch.setattr(codi6, "_send", slow_send)
    section = codi6.codi6_get_settings()
    section["channels"][0]["effect"]["anim"] = "scroll"

    result = codi6.codi6_apply_state(section, non_blocking=True)
    assert result["async"] is True
    assert result["queued"] == 1
    gate.set()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not attached.written:
        time.sleep(0.01)
    assert attached.written[0] == "CH 1 ANIM scroll"


def test_save_eeprom_sends_save(attached):
    result = codi6.codi6_save_eeprom()
    assert result["ok"] is True
    assert result["ack"] == "OK SAVE"
    assert attached.written == ["SAVE"]


# ═══════════════════════════════════════════════════════════════
# 5. Connexion / statut
# ═══════════════════════════════════════════════════════════════

def test_connect_ping_pong_then_full_push(monkeypatch, cfgdir, with_pyserial):
    port = FakePort()
    monkeypatch.setattr(codi6, "_open_port", lambda name: port)
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])
    monkeypatch.setattr(
        codi6, "list_ports",
        _fake_list_ports([FakePortInfo("/dev/ttyUSB0", vid=codi6.CODI6_VID,
                                       pid=codi6.CODI6_PID)]))
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)

    result = codi6.codi6_connect()
    assert result["ok"] is True
    assert result["port"] == "/dev/ttyUSB0"
    assert result["firmware"] == "2.0.0"
    assert result["connected"] is True
    assert port.written[0] == "PING"
    assert "VERSION" in port.written
    assert "GLOBAL FPS 25" in port.written        # poussée complète
    assert "CH 1 ANIM incandescence" in port.written
    assert "CH 1 PALETTE uni" in port.written
    assert "CH 1 DEPTH 30" in port.written
    # Readback : l'état réel du MCU est relu et comparé (aucun écart ici)
    assert port.written[-1] == "STATE"
    assert result["verify"]["checked"] is True
    assert result["verify"]["mismatch"] == []

    # Idempotent : un second appel ne rouvre pas le port.
    calls = []
    monkeypatch.setattr(codi6, "_open_port", lambda name: calls.append(name))
    assert codi6.codi6_connect()["ok"] is True
    assert calls == []

    codi6.codi6_close()
    assert port.closed is True


def test_connect_open_port_with_stale_ack_reprobes_and_pushes(
        monkeypatch, cfgdir, with_pyserial):
    """C3 : port ouvert mais ACK périmé ⇒ PING/PONG + poussée forcée.

    Avant : ``codi6_connect`` rendait ``{"ok": True, "connected": False, …}``
    sans rien envoyer — le lien n'était jamais ré-amorcé (ni PING, ni
    ré-application de l'état).
    """
    port = FakePort()
    monkeypatch.setattr(codi6, "_port", port)
    monkeypatch.setattr(codi6, "_port_name", "/dev/ttyUSB0")
    monkeypatch.setattr(codi6, "_last_ack_at", 0.0)      # ACK périmé
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    monkeypatch.setattr(codi6, "PING_RETRY_DELAY", 0.01)

    def no_reopen(name):          # le port ne doit PAS être rouvert (DTR !)
        raise AssertionError("le port déjà ouvert ne doit pas être rouvert")

    monkeypatch.setattr(codi6, "_open_port", no_reopen)

    result = codi6.codi6_connect(timeout=0.5)
    assert result["ok"] is True
    assert result["connected"] is True
    assert result["applied"] is True
    assert port.written[0] == "PING"
    assert "VERSION" in port.written
    assert "GLOBAL FPS 25" in port.written          # poussée forcée
    assert "CH 1 ANIM incandescence" in port.written
    assert result["error"] is None


def test_connect_fresh_ack_is_idempotent_without_traffic(monkeypatch, cfgdir,
                                                         with_pyserial):
    """Inverse de C3 : ACK frais ⇒ ok immédiat, aucune ligne sur le fil."""
    port = FakePort()
    monkeypatch.setattr(codi6, "_port", port)
    monkeypatch.setattr(codi6, "_port_name", "/dev/ttyUSB0")
    monkeypatch.setattr(codi6, "_last_ack_at", time.monotonic())
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    monkeypatch.setattr(codi6, "_open_port",
                        lambda name: (_ for _ in ()).throw(AssertionError))

    result = codi6.codi6_connect()
    assert result["ok"] is True
    assert result["connected"] is True
    assert port.written == []


def test_connect_reports_push_failure_without_lying(monkeypatch, cfgdir,
                                                   with_pyserial):
    """Une poussée initiale refusée est remontée dans ``error``/``applied``."""
    port = FakePort(replies={"CH 1 ANIM incandescence": "ERR BAD_VALUE"})
    monkeypatch.setattr(codi6, "_open_port", lambda name: port)
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])
    monkeypatch.setattr(
        codi6, "list_ports",
        _fake_list_ports([FakePortInfo("/dev/ttyUSB0", vid=codi6.CODI6_VID,
                                       pid=codi6.CODI6_PID)]))
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)

    result = codi6.codi6_connect()
    assert result["ok"] is True                 # le lien est amorcé…
    assert result["applied"] is False           # …mais l'état n'est pas passé
    assert "CH 1 ANIM incandescence" in result["error"]
    assert result["errors"] and "ERR BAD_VALUE" in result["errors"][0]
    assert result["sent"][-1] == "CH 1 ANIM incandescence"


def test_connect_without_device(monkeypatch, cfgdir, with_pyserial):
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])
    result = codi6.codi6_connect()
    assert result["ok"] is False
    assert result["connected"] is False
    assert "Aucun CODI6" in result["error"]


def test_connect_mute_device_marks_failure(monkeypatch, cfgdir, with_pyserial):
    """PING sans réponse : échec explicite et port refermé."""
    port = FakePort(silent=True)
    monkeypatch.setattr(codi6, "_open_port", lambda name: port)
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])
    monkeypatch.setattr(
        codi6, "list_ports",
        _fake_list_ports([FakePortInfo("/dev/ttyUSB0", vid=codi6.CODI6_VID,
                                       pid=codi6.CODI6_PID)]))
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.02)
    monkeypatch.setattr(codi6, "PING_RETRY_DELAY", 0.01)

    result = codi6.codi6_connect(timeout=0.15)
    assert result["ok"] is False
    assert "PING" in result["error"]
    assert port.closed is True
    assert codi6._port is None


def test_connect_open_failure_is_reported(monkeypatch, cfgdir, with_pyserial):
    """Port occupé (IDE Arduino) : message clair, aucune exception."""
    def boom(name):
        raise OSError("Accès refusé")

    monkeypatch.setattr(codi6, "_open_port", boom)
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])
    monkeypatch.setattr(
        codi6, "list_ports",
        _fake_list_ports([FakePortInfo("/dev/ttyUSB0", vid=codi6.CODI6_VID,
                                       pid=codi6.CODI6_PID)]))

    result = codi6.codi6_connect()
    assert result["ok"] is False
    assert "impossible" in result["error"]


def test_status_connected_requires_recent_ack(monkeypatch, cfgdir, with_pyserial):
    """Sans acquittement récent, ``connected`` est faux (aucun ok inventé)."""
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])
    port = FakePort()
    monkeypatch.setattr(codi6, "_port", port)
    monkeypatch.setattr(codi6, "_port_name", "/dev/ttyUSB0")
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)

    status = codi6.codi6_status()
    assert status["port"] == "/dev/ttyUSB0"     # le port est ouvert…
    assert status["connected"] is False         # …mais rien n'a été acquitté

    assert codi6._send("PING")["ok"] is True
    assert codi6.codi6_status()["connected"] is True

    # Péremption : un acquittement trop vieux ne compte plus.
    monkeypatch.setattr(codi6, "ACK_FRESH_SECONDS", -1.0)
    assert codi6.codi6_status()["connected"] is False


def test_status_probe_pings_when_stale(monkeypatch, cfgdir, with_pyserial):
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])
    port = FakePort()
    monkeypatch.setattr(codi6, "_port", port)
    monkeypatch.setattr(codi6, "_port_name", "/dev/ttyUSB0")
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)

    status = codi6.codi6_status(probe=True)
    assert status["connected"] is True
    assert port.written == ["PING"]


def test_status_shape(monkeypatch, cfgdir, with_pyserial):
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])
    status = codi6.codi6_status()
    assert set(status) == {"available", "detected", "port", "connected",
                           "firmware", "channels", "error",
                           "legacy_firmware", "firmware_note",
                           "mcu_channels", "mcu_mismatch", "mcu_checked_at"}
    assert len(status["channels"]) == 6
    # Aucun readback n'a encore eu lieu : on ne prétend rien connaître
    assert status["mcu_channels"] is None
    assert status["mcu_mismatch"] == []
    assert status["legacy_firmware"] is False
    assert status["firmware_note"] is None


def test_update_settings_pushes_only_the_patch(monkeypatch, attached):
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    result = codi6.codi6_update_settings(
        channels=[{"id": 3, "effect": {"anim": "pulse"}}])
    assert result["settings"]["channels"][2]["effect"]["anim"] == "pulse"
    assert result["settings"]["channels"][0]["effect"]["anim"] == "incandescence"
    assert result["push"]["sent"] == ["CH 3 ANIM pulse"]


# ═══════════════════════════════════════════════════════════════
# 5bis. Protocole 2.0.0 : ACK strict, readback STATE, firmware 1.x
# ═══════════════════════════════════════════════════════════════

def test_classify_only_ok_acks_a_command():
    """Seul ``OK …`` acquitte une commande (PONG/VERSION/STATE/BOOT non)."""
    assert codi6._classify("OK CH 1 LEDS 18")["ok"] is True
    assert codi6._classify("ERR BAD_VALUE")["ok"] is False
    # ⚠ le bug corrigé : ces lignes « acquittaient » la 1re commande
    for line in ("PONG 1", "VERSION 2.0.0", "STATE 1:18,off,uni,0,0,0,",
                 "BOOT 2.0.0"):
        result = codi6._classify(line)
        assert result["ok"] is False, line
        assert "inattendue" in result["error"]
    # … mais chacune est bien la réponse de SON interrogation
    assert codi6._classify("PONG 1", "PONG")["ok"] is True
    assert codi6._classify("VERSION 2.0.0", "VERSION")["ok"] is True
    assert codi6._classify("STATE 1:18", "STATE")["ok"] is True
    # et `OK` n'est pas une réponse à PING
    assert codi6._classify("OK APPLY", "PONG")["ok"] is False


def test_expected_prefix_per_command():
    assert codi6._expected_prefix("PING") == "PONG"
    assert codi6._expected_prefix("VERSION") == "VERSION"
    assert codi6._expected_prefix("STATE") == "STATE"
    assert codi6._expected_prefix("CH 1 LEDS 18") == "OK"
    assert codi6._expected_prefix("SAVE") == "OK"
    assert codi6._expected_prefix("") == "OK"


def test_send_ignores_boot_line_and_waits_for_the_real_ack(monkeypatch):
    """Un ``BOOT`` (reset DTR) n'acquitte pas la commande : on attend le OK."""
    port = FakePort()
    port._buffer = b"BOOT 2.0.0\n"
    port.in_waiting = len(port._buffer)
    monkeypatch.setattr(codi6, "_port", port)
    monkeypatch.setattr(codi6, "_port_name", "/dev/ttyUSB0")
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)

    result = codi6._send("CH 1 LEDS 18")
    assert result["ok"] is True
    assert result["ack"] == "OK CH 1 LEDS 18"


def test_parse_state_line_v2_and_v1():
    line = ("STATE 1:18,incandescence,uni,255,80,0,255,0,0,50,60,bounce,30;"
            "6:0,off,uni,0,0,0,0,0,0,50,60,fwd,30;FPS=40")
    parsed = codi6.parse_state_line(line)
    assert parsed["format"] == 2
    assert parsed["fps"] == 40
    first = parsed["channels"][1]
    assert first["leds"] == 18
    assert first["anim"] == "incandescence"
    assert first["palette"] == "uni"
    assert first["colors"] == [[255, 80, 0], [255, 0, 0]]
    assert first["speed"] == 50
    assert first["brightness"] == 60
    assert first["direction"] == "bounce"
    assert first["depth"] == 30

    legacy = codi6.parse_state_line("STATE 1:18,fire,255,80,0,50,60;FPS=25")
    assert legacy["format"] == 1
    assert legacy["channels"][1]["anim"] == "incandescence"
    assert legacy["channels"][1]["palette"] == "uni"
    assert legacy["channels"][1]["mode"] == "fire"
    assert legacy["channels"][1]["direction"] is None
    assert legacy["channels"][1]["depth"] is None

    # rien d'exploitable → None (on n'invente pas un état)
    assert codi6.parse_state_line("PONG 1") is None
    assert codi6.parse_state_line("") is None


def test_verify_state_reports_mismatch_and_repairs(monkeypatch, attached):
    """Readback : un canal resté noir côté MCU est vu ET réémis."""
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    section = codi6.codi6_get_settings()
    # le « MCU » est éteint sur les canaux 1..4 (ventilos noirs)
    for ch in range(1, 5):
        attached.state[ch]["anim"] = "off"
    attached.written.clear()

    verify = codi6.codi6_verify_state(section)
    assert verify["checked"] is True
    assert verify["format"] == 2
    assert verify["initial_mismatch"] == [1, 2, 3, 4]
    # les canaux divergents ont été réémis…
    assert verify["repaired"] == [1, 2, 3, 4]
    assert "CH 1 ANIM incandescence" in verify["repaired_commands"]
    # … et le MCU est maintenant conforme
    assert verify["mismatch"] == []
    assert codi6.codi6_verify_state(section)["mismatch"] == []


def test_verify_state_without_state_reply_is_not_a_failure(
        monkeypatch, attached):
    """Pas de STATE exploitable : on rapporte « non vérifié », pas un échec."""
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    attached.replies["STATE"] = "ERR UNKNOWN_CMD"     # firmware 1.x sans STATE
    verify = codi6.codi6_verify_state(codi6.codi6_get_settings())
    assert verify["checked"] is False
    assert verify["error"]
    assert verify["mismatch"] == []


def test_status_exposes_mcu_readback_after_a_push(monkeypatch, cfgdir,
                                                  with_pyserial, attached):
    """``/api/codi6/status`` expose l'état RÉEL du MCU et ses écarts."""
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])
    codi6.codi6_apply_state(codi6.codi6_get_settings(), force=True)

    status = codi6.codi6_status()
    assert status["mcu_channels"] is not None
    assert len(status["mcu_channels"]) == 6
    assert status["mcu_mismatch"] == []
    assert status["mcu_checked_at"] is not None

    # Le boîtier n'a pas suivi (ou la mémoire a bougé sans poussée) : l'écart
    # entre l'état RELU et l'état désiré est visible dans le statut.
    codi6.codi6_update_settings(
        channels=[{"id": 1, "effect": {"anim": "scroll"}}], push=False)
    status = codi6.codi6_status()
    assert status["mcu_mismatch"] == [1]
    assert status["mcu_channels"][0]["anim"] == "incandescence"


def test_legacy_firmware_gets_mode_commands_and_a_status_note(
        monkeypatch, cfgdir, with_pyserial):
    """Firmware 1.0.0 : jeu de commandes legacy + avertissement du statut."""
    port = FakePort(version="1.0.0")
    monkeypatch.setattr(codi6, "_open_port", lambda name: port)
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])
    monkeypatch.setattr(
        codi6, "list_ports",
        _fake_list_ports([FakePortInfo("/dev/ttyUSB0", vid=codi6.CODI6_VID,
                                       pid=codi6.CODI6_PID)]))
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)

    result = codi6.codi6_connect()
    assert result["firmware"] == "1.0.0"
    assert "CH 1 MODE fire" in port.written
    assert not any("ANIM" in line or "PALETTE" in line
                   or "DEPTH" in line for line in port.written)

    status = codi6.codi6_status()
    assert status["legacy_firmware"] is True
    assert "modèle d'effets simplifié" in status["firmware_note"]
    assert "1.0.0" in status["firmware_note"]


def test_config_migrates_a_legacy_mode_section(cfgdir):
    """Un config.json 1.x (effets `mode`) est migré à la lecture."""
    cfgdir.parent.mkdir(parents=True, exist_ok=True)
    cfgdir.write_text(json.dumps({
        "version": 4,
        "codi6": {"channels": [
            {"id": 1, "wired": True, "leds": 18,
             "effect": {"mode": "fire", "color": [10, 20, 30],
                        "color2": [40, 50, 60], "speed": 70,
                        "brightness": 80, "direction": "rev"}},
            {"id": 2, "wired": True, "leds": 18,
             "effect": {"mode": "rainbow"}},
            {"id": 3, "wired": True, "leds": 18,
             "effect": {"mode": "chase"}},
            {"id": 4, "wired": True, "leds": 18,
             "effect": {"mode": "breathe"}},
        ]},
    }))
    section = config.load()["codi6"]
    effects = [ch["effect"] for ch in section["channels"]]
    assert (effects[0]["anim"], effects[0]["palette"]) == \
        ("incandescence", "uni")
    assert effects[0]["colors"] == [[10, 20, 30], [40, 50, 60]]
    assert effects[0]["speed"] == 70
    assert effects[0]["direction"] == "rev"
    assert (effects[1]["anim"], effects[1]["palette"]) == \
        ("scroll", "arcenciel")
    assert (effects[2]["anim"], effects[2]["palette"]) == ("scroll", "deux")
    assert (effects[3]["anim"], effects[3]["palette"]) == ("pulse", "uni")
    for effect in effects:
        assert "mode" not in effect
        assert effect["depth"] == 30


# ═══════════════════════════════════════════════════════════════
# 6. Intégration Save / Cancel (référence persistée)
# ═══════════════════════════════════════════════════════════════

@pytest.fixture()
def bx(cfgdir, tmp_path, monkeypatch):
    """Environnement isolé : config + dépôt Kraken + SMBus sans stick."""
    def fake_store_dir():
        directory = tmp_path / "kraken"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    monkeypatch.setattr(kraken, "_store_dir", fake_store_dir)
    monkeypatch.setattr(kraken, "_run_cmd",
                        lambda args, timeout=None: {"ok": True, "code": 0,
                                                    "stdout": "ok", "stderr": ""})
    smbus = server.smbus
    smbus.cleanup()
    smbus._save_timer = None
    smbus._sticks = []
    smbus._bus_map = {}
    return smbus


def test_reference_payload_exposes_codi6(bx):
    payload = server._reference_payload(config.load())
    assert "codi6" in payload
    assert len(payload["codi6"]["channels"]) == 6
    assert payload["codi6"]["channels"][0]["effect"]["anim"] == "incandescence"


def test_save_current_freezes_codi6_and_saves_eeprom(monkeypatch, bx):
    """Save fige l'état mémoire CODI6 et demande l'écriture EEPROM."""
    codi6.codi6_update_settings(
        channels=[{"id": 1, "effect": {"anim": "scroll",
                                        "palette": "arcenciel"}}], push=False)
    saved = []
    monkeypatch.setattr(codi6, "_send", lambda cmd: (saved.append(cmd),
                        {"ok": True, "ack": "OK SAVE", "error": None})[1])

    reference = bx.save_current()

    assert reference["codi6"]["channels"][0]["effect"]["anim"] == "scroll"
    assert saved == ["SAVE"]
    on_disk = config.load()["codi6"]
    assert on_disk["channels"][0]["effect"]["anim"] == "scroll"
    assert on_disk["channels"][0]["effect"]["palette"] == "arcenciel"


def test_save_current_tolerates_absent_device(monkeypatch, bx):
    """Sans CODI6, Save écrit la config et ignore l'échec EEPROM."""
    def boom(cmd):
        raise RuntimeError("pas de device")

    monkeypatch.setattr(codi6, "_send", boom)
    reference = bx.save_current()          # ne doit pas lever
    assert "codi6" in reference


def test_restore_reference_applies_codi6_non_blocking(monkeypatch, bx):
    calls = []
    monkeypatch.setattr(codi6, "codi6_apply_state",
                        lambda section, non_blocking=False, force=False:
                        calls.append((section, non_blocking)))
    monkeypatch.setattr(server, "codi6_apply_state",
                        lambda section, non_blocking=False, force=False:
                        calls.append((section, non_blocking)))

    ref = bx.restore_reference()
    assert calls and calls[0][1] is True
    assert calls[0][0] == ref["codi6"]


def test_restore_reference_forces_full_codi6_push(monkeypatch, bx):
    """C1 : un restore est une RESYNCHRONISATION (``force=True``).

    Sans ``force``, le diff contre l'état mémoire est vide après un reset du
    MCU (EEPROM invalide ⇒ canaux off côté boîtier) : rien n'était envoyé.
    """
    calls = []
    recorder = lambda section, non_blocking=False, force=False: calls.append(
        (section, non_blocking, force))
    monkeypatch.setattr(codi6, "codi6_apply_state", recorder)
    monkeypatch.setattr(server, "codi6_apply_state", recorder)

    ref = bx.restore_reference()
    assert calls, "restore doit réappliquer la section codi6"
    assert calls[0][0] == ref["codi6"]
    assert calls[0][1] is True        # non bloquant (pas de device supposé)
    assert calls[0][2] is True        # force : tout réémettre


def test_restore_reference_never_raises_without_hardware(bx):
    """Un restore sans CODI6 et sans pyserial reste sans effet de bord."""
    ref = bx.restore_reference()
    assert len(ref["codi6"]["channels"]) == 6


# ═══════════════════════════════════════════════════════════════
# 7. Démarrage non bloquant (contrainte CI : /api/status ≤ 15 s)
# ═══════════════════════════════════════════════════════════════

def test_lifespan_does_not_wait_for_codi6(monkeypatch, cfgdir):
    """Une connexion lente ne retarde jamais le démarrage du serveur."""
    def slow_connect(*args, **kwargs):
        time.sleep(3.0)
        return {"ok": False, "connected": False, "port": None,
                "firmware": None, "error": "lent"}

    monkeypatch.setattr(server, "codi6_connect", slow_connect)
    started = time.monotonic()
    with TestClient(server.app) as client:
        assert client.get("/api/status").json()["status"] == "running"
    assert time.monotonic() - started < 1.5


def test_route_status_answers_fast_without_device(monkeypatch, cfgdir):
    monkeypatch.setattr(codi6, "serial", None)
    monkeypatch.setattr(codi6, "list_ports", None)
    started = time.monotonic()
    with TestClient(server.app) as client:
        response = client.get("/api/codi6/status")
    assert response.status_code == 200
    assert time.monotonic() - started < 1.5
    body = response.json()
    assert body["available"] is False
    assert body["connected"] is False
    assert len(body["channels"]) == 6


def test_route_settings_returns_memory_state(cfgdir):
    with TestClient(server.app) as client:
        body = client.get("/api/codi6/settings").json()
    assert body["device"]["fps"] == 25
    assert [ch["id"] for ch in body["channels"]] == [1, 2, 3, 4, 5, 6]


def test_route_apply_patches_memory_without_device(cfgdir):
    """POST /api/codi6/apply met à jour l'état même sans boîtier branché."""
    with TestClient(server.app) as client:
        response = client.post("/api/codi6/apply", json={
            "channels": [{"id": 2, "leds": 24,
                          "effect": {"anim": "scroll", "palette": "deux",
                                     "speed": 90}}],
            "fps": 30,
        })
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["settings"]["device"]["fps"] == 30
    channel = body["settings"]["channels"][1]
    assert channel["leds"] == 24
    assert channel["effect"]["anim"] == "scroll"
    assert channel["effect"]["palette"] == "deux"
    assert channel["effect"]["speed"] == 90
    # Le boîtier est absent : la poussée est un échec explicite, pas un ok.
    assert body["push"]["ok"] is False
    assert "non ouvert" in body["push"]["errors"][0]


def test_route_resync_pushes_full_state(monkeypatch, cfgdir):
    """C1 : POST /api/codi6/resync réémet TOUT l'état (canaux compris)."""
    sent = []

    def fake_send(cmd):
        sent.append(cmd)
        return {"ok": True, "ack": "OK " + cmd.split()[0], "error": None}

    monkeypatch.setattr(codi6, "_send", fake_send)
    with TestClient(server.app) as client:
        response = client.post("/api/codi6/resync")
        second = client.post("/api/codi6/resync")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["ok"] is True
    assert body["nothing_to_push"] is False
    assert body["sent"][0] == "GLOBAL FPS 25"
    assert "CH 1 LEDS 18" in body["sent"]
    assert "CH 1 ANIM incandescence" in body["sent"]
    assert "CH 4 ANIM incandescence" in body["sent"]
    # l'état mémoire n'est pas modifié par la resynchro
    assert body["settings"]["channels"][0]["effect"]["anim"] == "incandescence"
    # la 2e resynchro réémet TOUT (ce n'est pas un diff vide)
    assert second.status_code == 200
    assert second.json()["sent"] == body["sent"]
    # chaque poussée est suivie de son readback STATE
    assert len(sent) == 2 * (len(body["sent"]) + 1)


def test_route_apply_accepts_force(monkeypatch, cfgdir):
    """C1 : ``{"force": true}`` sur /api/codi6/apply réémet tout."""
    monkeypatch.setattr(codi6, "_send", lambda cmd: {
        "ok": True, "ack": "OK", "error": None})
    with TestClient(server.app) as client:
        response = client.post("/api/codi6/apply", json={
            "channels": [{"id": 1, "effect": {"anim": "static"}}],
            "force": True,
        })
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["settings"]["channels"][0]["effect"]["anim"] == "static"
    push = body["push"]
    assert push["ok"] is True
    assert push["nothing_to_push"] is False
    assert "GLOBAL FPS 25" in push["sent"]
    assert "CH 1 ANIM static" in push["sent"]
    assert "CH 4 ANIM incandescence" in push["sent"]   # le reste part aussi


def test_route_apply_without_force_still_sends_only_the_diff(
        monkeypatch, cfgdir):
    """Sans ``force``, /api/codi6/apply reste un diff (comportement acquis)."""
    sent = []
    monkeypatch.setattr(codi6, "_send", lambda cmd: (sent.append(cmd), {
        "ok": True, "ack": "OK", "error": None})[1])
    with TestClient(server.app) as client:
        client.post("/api/codi6/apply", json={
            "channels": [{"id": 2, "effect": {"anim": "scroll",
                                              "palette": "deux"}}]})
    # le diff, puis le readback STATE
    assert sent == ["CH 2 ANIM scroll", "CH 2 PALETTE deux", "STATE"]


def test_route_channels_requires_list(cfgdir):
    with TestClient(server.app) as client:
        response = client.post("/api/codi6/channels", json={"channels": 18})
    assert response.status_code == 400


def test_route_channels_normalizes_lengths(cfgdir):
    with TestClient(server.app) as client:
        response = client.post("/api/codi6/channels", json={
            "channels": [
                {"id": 4, "leds": 36},
                {"id": 5, "leds": 12, "wired": False},
            ]})
    assert response.status_code == 200
    channels = response.json()["settings"]["channels"]
    assert channels[3]["leds"] == 36
    assert channels[4]["leds"] == 0        # non câblé ⇒ 0 LED


# ═══════════════════════════════════════════════════════════════
# 8. Firmware : info + flash (PLACEHOLDER)


# ═══════════════════════════════════════════════════════════════
# 8. Firmware : info + flash (vague 2 : avrdude réel, binaire embarqué)
# ═══════════════════════════════════════════════════════════════

def test_firmware_info_reads_info_json():
    info = codi6.codi6_firmware_info()
    assert info["version"] == "2.0.0"
    assert info["protocol_version"] == "2.0.0"
    assert info["max_channels"] == 6
    assert info["max_total_leds"] == 192
    assert info["max_leds_per_channel"] == 90
    assert info["error"] is None
    # Le firmware n'est pas compilé ici : rien n'est inventé.
    assert info["sha256"] is None
    assert info["built"] is False
    assert info["hex_present"] is False


def test_firmware_info_missing_file_is_reported(monkeypatch, tmp_path):
    monkeypatch.setattr(codi6, "_firmware_dir", lambda: tmp_path)
    info = codi6.codi6_firmware_info()
    assert info["error"] is not None
    assert info["avrdude"] is None or isinstance(info["avrdude"], str)


@pytest.fixture()
def firmware_dir(tmp_path, monkeypatch):
    """Dossier ``firmware/codi6`` factice : info.json « compilé » + .hex.

    Reproduit ce que l'étage Docker ``codi6-firmware`` produit dans l'image.
    """
    directory = tmp_path / "firmware" / "codi6"
    (directory / "build").mkdir(parents=True)
    hex_path = directory / "build" / "codi6.ino.hex"
    hex_path.write_text(":100000000C945C000C946E00000000000000\n:00000001FF\n",
                        encoding="ascii")
    info = {
        "firmware": "codi6",
        "version": "1.0.0",
        "sha256": hashlib.sha256(hex_path.read_bytes()).hexdigest(),
        "built_at": "2026-01-02T03:04:05Z",
        "built": True,
        "ram_bytes": 1450,
        "flash_bytes": 12345,
        "max_channels": 6,
        "max_total_leds": 192,
        "max_leds_per_channel": 90,
        "memory_model": "shared_quota",
        "protocol_version": "1.0.0",
    }
    (directory / "codi6.info.json").write_text(json.dumps(info),
                                               encoding="utf-8")
    monkeypatch.setattr(codi6, "_firmware_dir", lambda: directory)
    monkeypatch.setattr(codi6.shutil, "which",
                        lambda name: "/usr/bin/avrdude" if name == "avrdude"
                        else None)
    return types.SimpleNamespace(dir=directory, hex=hex_path, info=info)


def _fake_run(returncode=0, stdout="", stderr=""):
    """Remplace ``subprocess.run`` : capture la commande, rend un compte-rendu."""
    runs = []

    def run(command, **kwargs):
        runs.append({"command": list(command), "kwargs": kwargs})
        return types.SimpleNamespace(returncode=returncode, stdout=stdout,
                                     stderr=stderr)

    return run, runs


def test_firmware_info_built_true_exposes_hex_and_avrdude(firmware_dir):
    info = codi6.codi6_firmware_info()
    assert info["built"] is True
    assert info["sha256"] == firmware_dir.info["sha256"]
    assert info["built_at"] == "2026-01-02T03:04:05Z"
    assert info["ram_bytes"] == 1450
    assert info["flash_bytes"] == 12345
    assert info["error"] is None
    assert info["hex_present"] is True
    assert info["hex_path"] == str(firmware_dir.hex)
    assert info["avrdude"] == "/usr/bin/avrdude"


def test_avrdude_command_matches_unos_bootloader():
    command = codi6.avrdude_command("/dev/ttyUSB0", "/app/codi6.ino.hex",
                                    "/usr/bin/avrdude")
    assert command == [
        "/usr/bin/avrdude",
        "-D",                     # PAS d'effacement auto : l'EEPROM survit
        "-c", "arduino",          # UNO/CH340 à bootloader optiboot
        "-p", "m328p",
        "-P", "/dev/ttyUSB0",
        "-b", "115200",
        "-U", "flash:w:/app/codi6.ino.hex:i",
    ]
    # Un chemin avec des espaces reste UN argument (aucun shell) :
    spaced = codi6.avrdude_command("/dev/ttyUSB0", "/tmp/mon hex.hex", "avrdude")
    assert "-U" in spaced and "flash:w:/tmp/mon hex.hex:i" in spaced


def test_flash_refuses_binary_outside_firmware_dir(monkeypatch, cfgdir,
                                                   firmware_dir):
    """Aucun binaire fourni par l'appelant n'est accepté."""
    evil = firmware_dir.dir.parent.parent / "evil.hex"
    evil.write_text(":00000001FF\n", encoding="ascii")
    run, runs = _fake_run()
    monkeypatch.setattr(codi6.subprocess, "run", run)

    result = codi6.codi6_flash(port="/dev/ttyUSB0", hex_path=str(evil))

    assert result["ok"] is False
    assert result["flashed"] is False
    assert "refusé" in result["error"]
    assert runs == []                      # avrdude n'est jamais lancé


def test_flash_refuses_non_hex_extension(monkeypatch, cfgdir, firmware_dir):
    bogus = firmware_dir.dir / "codi6.ino.elf"
    bogus.write_text("ELF", encoding="ascii")
    run, runs = _fake_run()
    monkeypatch.setattr(codi6.subprocess, "run", run)

    result = codi6.codi6_flash(port="/dev/ttyUSB0", hex_path=str(bogus))

    assert result["ok"] is False
    assert "extension attendue .hex" in result["error"]
    assert runs == []


def test_flash_without_avrdude_or_hex_or_port(monkeypatch, cfgdir, tmp_path):
    monkeypatch.setattr(codi6, "_firmware_dir", lambda: tmp_path)
    monkeypatch.setattr(codi6.shutil, "which", lambda name: None)
    monkeypatch.setattr(codi6, "codi6_detect",
                        lambda preferred_port=None: {"available": True,
                                                     "detected": False,
                                                     "port": None,
                                                     "port_source": None,
                                                     "devices": [],
                                                     "error": "rien"})
    run, runs = _fake_run()
    monkeypatch.setattr(codi6.subprocess, "run", run)

    result = codi6.codi6_flash()

    assert result["ok"] is False
    assert "avrdude introuvable" in result["error"]
    assert "aucun binaire compilé" in result["error"]
    assert "aucun port série CODI6" in result["error"]
    assert runs == []


def test_flash_rejects_invalid_port(monkeypatch, cfgdir, firmware_dir):
    run, runs = _fake_run()
    monkeypatch.setattr(codi6.subprocess, "run", run)
    result = codi6.codi6_flash(port="ttyUSB0")
    assert result["ok"] is False
    assert "port série invalide" in result["error"]
    assert runs == []


def test_flash_success_closes_port_runs_avrdude_and_reapplies_state(
        monkeypatch, cfgdir, firmware_dir, with_pyserial, attached):
    """Séquence complète : port fermé → avrdude → port rouvert → état réémis."""
    entries = [FakePortInfo("/dev/ttyUSB0", vid=codi6.CODI6_VID,
                            pid=codi6.CODI6_PID)]
    monkeypatch.setattr(codi6, "list_ports", _fake_list_ports(entries))
    reopened = FakePort()
    monkeypatch.setattr(codi6, "_open_port", lambda name: reopened)
    run, runs = _fake_run(returncode=0, stdout="avrdude done.  Thank you.\n")
    monkeypatch.setattr(codi6.subprocess, "run", run)

    result = codi6.codi6_flash()

    assert len(runs) == 1
    assert runs[0]["command"] == [
        "/usr/bin/avrdude", "-D", "-c", "arduino", "-p", "m328p",
        "-P", "/dev/ttyUSB0", "-b", "115200",
        "-U", f"flash:w:{firmware_dir.hex}:i",
    ]
    assert runs[0]["kwargs"]["timeout"] == codi6.FLASH_TIMEOUT
    assert runs[0]["kwargs"]["capture_output"] is True
    assert runs[0]["kwargs"]["check"] is False

    # Le port du daemon est libéré AVANT avrdude (le port est exclusif).
    assert attached.closed is True
    # … puis rouvert, et l'état mémoire est ré-émis (le MCU a redémarré).
    assert codi6._port is reopened
    assert codi6._port_name == "/dev/ttyUSB0"
    assert reopened.written[0] == "PING"
    assert "VERSION" in reopened.written
    assert "GLOBAL FPS 25" in reopened.written
    assert "CH 1 LEDS 18" in reopened.written

    assert result["ok"] is True
    assert result["flashed"] is True
    assert result["implemented"] is True
    assert result["busy"] is False
    assert result["returncode"] == 0
    assert result["port"] == "/dev/ttyUSB0"
    assert result["hex"] == str(firmware_dir.hex)
    assert result["sha256"] == firmware_dir.info["sha256"]
    assert result["error"] is None
    assert result["duration_s"] is not None and result["duration_s"] >= 0
    assert result["reconnect"]["ok"] is True


def test_flash_failure_is_propagated_and_port_reopened(
        monkeypatch, cfgdir, firmware_dir, with_pyserial, attached):
    entries = [FakePortInfo("/dev/ttyUSB0", vid=codi6.CODI6_VID,
                            pid=codi6.CODI6_PID)]
    monkeypatch.setattr(codi6, "list_ports", _fake_list_ports(entries))
    reopened = FakePort()
    monkeypatch.setattr(codi6, "_open_port", lambda name: reopened)
    run, runs = _fake_run(
        returncode=1,
        stderr="avrdude: stk500_recv(): programmer is not responding\n")
    monkeypatch.setattr(codi6.subprocess, "run", run)

    result = codi6.codi6_flash()

    assert len(runs) == 1
    assert result["ok"] is False
    assert result["flashed"] is False
    assert result["returncode"] == 1
    assert "avrdude a échoué (code 1)" in result["error"]
    assert "programmer is not responding" in result["error"]
    assert result["stderr"].strip().endswith("programmer is not responding")
    # Le boîtier n'est pas laissé sans lien : le port est rouvert.
    assert codi6._port is reopened
    assert result["reconnect"]["ok"] is True


def test_flash_timeout_is_reported(monkeypatch, cfgdir, firmware_dir,
                                   with_pyserial, attached):
    entries = [FakePortInfo("/dev/ttyUSB0", vid=codi6.CODI6_VID,
                            pid=codi6.CODI6_PID)]
    monkeypatch.setattr(codi6, "list_ports", _fake_list_ports(entries))
    monkeypatch.setattr(codi6, "_open_port", lambda name: FakePort())

    def timeout_run(command, **kwargs):
        raise subprocess.TimeoutExpired(cmd=command, timeout=kwargs.get("timeout"))

    monkeypatch.setattr(codi6.subprocess, "run", timeout_run)

    result = codi6.codi6_flash(timeout=2.0)

    assert result["ok"] is False
    assert result["flashed"] is False
    assert "n'a pas terminé en 2 s" in result["error"]


def test_flash_missing_avrdude_binary_at_runtime(monkeypatch, cfgdir,
                                                 firmware_dir, with_pyserial,
                                                 attached):
    """``avrdude`` annoncé par le PATH mais introuvable à l'exécution."""
    entries = [FakePortInfo("/dev/ttyUSB0", vid=codi6.CODI6_VID,
                            pid=codi6.CODI6_PID)]
    monkeypatch.setattr(codi6, "list_ports", _fake_list_ports(entries))
    monkeypatch.setattr(codi6, "_open_port", lambda name: FakePort())

    def no_binary(command, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", command[0])

    monkeypatch.setattr(codi6.subprocess, "run", no_binary)

    result = codi6.codi6_flash()

    assert result["ok"] is False
    assert result["flashed"] is False
    assert "avrdude introuvable" in result["error"]


def test_flash_reports_reconnect_failure_honestly(monkeypatch, cfgdir,
                                                  firmware_dir, with_pyserial,
                                                  attached):
    """Flash OK mais port non rouvert : ``flashed`` vrai, ``ok`` faux."""
    monkeypatch.setattr(codi6, "list_ports", _fake_list_ports([]))
    monkeypatch.setattr(codi6, "_by_id_ports", lambda: [])

    def no_open(name):
        raise OSError("device occupé")

    monkeypatch.setattr(codi6, "_open_port", no_open)
    run, _runs = _fake_run(returncode=0)
    monkeypatch.setattr(codi6.subprocess, "run", run)

    result = codi6.codi6_flash()

    assert result["flashed"] is True
    assert result["ok"] is False
    assert "firmware flashé mais port non rouvert" in result["error"]
    assert "device occupé" in result["error"]
    assert result["reconnect"]["ok"] is False


def test_flash_push_failure_is_not_masked(monkeypatch, cfgdir, firmware_dir,
                                         with_pyserial, attached):
    """C2 : flash écrit MAIS poussée post-flash refusée ⇒ ``ok`` faux.

    Avant : ``codi6_connect`` renvoyait ``ok=True`` malgré l'échec de la
    poussée et ``codi6_flash`` ne testait que ``reconnect.ok`` ⇒ l'UI
    annonçait « Firmware installé, état ré-appliqué » alors que les LED
    restaient éteintes.
    """
    entries = [FakePortInfo("/dev/ttyUSB0", vid=codi6.CODI6_VID,
                            pid=codi6.CODI6_PID)]
    monkeypatch.setattr(codi6, "list_ports", _fake_list_ports(entries))
    reopened = FakePort(replies={"CH 1 ANIM incandescence": "ERR BAD_VALUE"})
    monkeypatch.setattr(codi6, "_open_port", lambda name: reopened)
    run, _runs = _fake_run(returncode=0)
    monkeypatch.setattr(codi6.subprocess, "run", run)
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)

    result = codi6.codi6_flash()

    assert result["flashed"] is True
    assert result["ok"] is False
    assert result["reconnect"]["ok"] is True
    assert "CH 1 ANIM incandescence" in result["reconnect"]["error"]
    assert result["error"] is not None
    assert "état non ré-appliqué" in result["error"]
    assert "CH 1 ANIM incandescence" in result["error"]


def test_flash_logs_sent_lines_and_errors(monkeypatch, cfgdir, firmware_dir,
                                          with_pyserial, attached, caplog):
    """C5 : les lignes envoyées/refusées après le flash sont tracées."""
    entries = [FakePortInfo("/dev/ttyUSB0", vid=codi6.CODI6_VID,
                            pid=codi6.CODI6_PID)]
    monkeypatch.setattr(codi6, "list_ports", _fake_list_ports(entries))
    reopened = FakePort(replies={"CH 1 ANIM incandescence": "ERR BAD_VALUE"})
    monkeypatch.setattr(codi6, "_open_port", lambda name: reopened)
    run, _runs = _fake_run(returncode=0)
    monkeypatch.setattr(codi6.subprocess, "run", run)
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)

    with caplog.at_level("INFO", logger="ballistix.codi6"):
        codi6.codi6_flash()

    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "ligne(s) envoyée(s) après flash" in text
    assert "GLOBAL FPS 25" in text
    assert "reconnexion incomplète" in text
    assert "ERR BAD_VALUE" in text


def test_flash_is_exclusive_busy_guard(monkeypatch, cfgdir, firmware_dir,
                                      with_pyserial, attached):
    run, runs = _fake_run(returncode=0)
    monkeypatch.setattr(codi6.subprocess, "run", run)
    assert codi6._flash_lock.acquire(blocking=False)
    try:
        result = codi6.codi6_flash(port="/dev/ttyUSB0")
    finally:
        codi6._flash_lock.release()
    assert result["busy"] is True
    assert result["ok"] is False
    assert "déjà en cours" in result["error"]
    assert runs == []


def test_flash_real_environment_is_honest():
    """Sans avrdude ni .hex ici : échec explicite, jamais d'exception."""
    result = codi6.codi6_flash()
    assert result["ok"] is False
    assert result["flashed"] is False
    assert result["implemented"] is True
    assert result["error"]


# ── Route POST /api/codi6/firmware/flash ────────────────────────

def _flash_payload(ok=True, flashed=True, message=None, **extra):
    payload = {
        "ok": ok, "flashed": flashed, "implemented": True, "busy": False,
        "port": "/dev/ttyUSB0", "hex": "/app/firmware/codi6/build/codi6.ino.hex",
        "sha256": "ab" * 32, "avrdude": "/usr/bin/avrdude",
        "command": ["/usr/bin/avrdude"], "returncode": 0 if ok else 1,
        "duration_s": 4.5, "stdout": "", "stderr": "",
        "error": None if ok else "avrdude a échoué (code 1) : boom",
        "reconnect": {"ok": True, "connected": True, "port": "/dev/ttyUSB0",
                      "firmware": "1.0.0", "error": None},
        "firmware": {"version": "1.0.0", "flash_bytes": 12345},
    }
    payload.update(extra)
    if message is not None:
        payload["message"] = message
    return payload


def test_route_flash_success_payload(cfgdir, monkeypatch):
    captured = []

    def fake_flash(port=None, *args, **kwargs):
        captured.append(port)
        return _flash_payload()

    monkeypatch.setattr(server, "codi6_flash", fake_flash)
    with TestClient(server.app) as client:
        response = client.post("/api/codi6/firmware/flash", json={})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["flashed"] is True
    assert "Firmware 1.0.0 installé" in body["message"]
    assert "12345 octets" in body["message"]
    assert body["error"] is None
    assert body["duration_s"] == 4.5
    assert body["port"] == "/dev/ttyUSB0"
    assert captured == [None]


def test_route_flash_ignores_user_supplied_binary(cfgdir, monkeypatch):
    """Un champ ``hex``/``file`` du body est ignoré : seul le port est lu."""
    captured = []

    def fake_flash(port=None, *args, **kwargs):
        captured.append((port, args, kwargs))
        return _flash_payload()

    monkeypatch.setattr(server, "codi6_flash", fake_flash)
    with TestClient(server.app) as client:
        response = client.post("/api/codi6/firmware/flash", json={
            "port": "/dev/ttyUSB3",
            "hex": "/tmp/evil.hex",
            "file": "/tmp/evil.hex",
            "hex_path": "/tmp/evil.hex",
        })
    assert response.status_code == 200
    assert captured[0][0] == "/dev/ttyUSB3"
    assert captured[0][1] == () and captured[0][2] == {}


def test_route_flash_failure_is_ok_false(cfgdir, monkeypatch):
    monkeypatch.setattr(server, "codi6_flash",
                        lambda port=None, *a, **k: _flash_payload(ok=False,
                                                                  flashed=False))
    with TestClient(server.app) as client:
        response = client.post("/api/codi6/firmware/flash", json={})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["flashed"] is False
    assert body["message"].startswith("Flash impossible :")
    assert "avrdude a échoué" in body["error"]


def test_route_flash_flashed_but_disconnected_message(cfgdir, monkeypatch):
    monkeypatch.setattr(server, "codi6_flash", lambda port=None, *a, **k:
                        _flash_payload(ok=False, flashed=True,
                                       error="firmware flashé mais port non rouvert"))
    with TestClient(server.app) as client:
        body = client.post("/api/codi6/firmware/flash", json={}).json()
    assert body["ok"] is False
    assert body["flashed"] is True
    assert "n'a pas répondu après le flash" in body["message"]


def test_route_flash_push_failure_shows_reconnect_error(cfgdir, monkeypatch):
    """C2 : flash écrit + poussée refusée ⇒ message honnête (pas « ok »)."""
    push_error = "CH 1 MODE fire → ERR BAD_VALUE"
    monkeypatch.setattr(server, "codi6_flash", lambda port=None, *a, **k:
                        _flash_payload(
                            ok=False, flashed=True,
                            error="firmware flashé mais état non ré-appliqué : "
                                  + push_error,
                            reconnect={"ok": True, "connected": True,
                                       "port": "/dev/ttyUSB0",
                                       "firmware": "1.0.0", "applied": False,
                                       "error": push_error,
                                       "sent": ["GLOBAL FPS 25"],
                                       "errors": [push_error]}))
    with TestClient(server.app) as client:
        body = client.post("/api/codi6/firmware/flash", json={}).json()
    assert body["ok"] is False
    assert body["flashed"] is True
    assert "l'état n'a pas pu être ré-appliqué" in body["message"]
    assert push_error in body["message"]
    assert body["reconnect"]["error"] == push_error


def test_route_flash_busy_returns_409(cfgdir, monkeypatch):
    monkeypatch.setattr(server, "codi6_flash", lambda port=None, *a, **k: {
        "ok": False, "flashed": False, "implemented": True, "busy": True,
        "port": None, "hex": None, "error": "un flash est déjà en cours",
        "firmware": {},
    })
    with TestClient(server.app) as client:
        response = client.post("/api/codi6/firmware/flash", json={})
    assert response.status_code == 409
    assert response.json()["detail"]["busy"] is True
    assert "déjà en cours" in response.json()["detail"]["message"]


def test_route_flash_does_not_block_the_event_loop(cfgdir, monkeypatch):
    """Un flash lent ne doit pas geler /api/status (asyncio.to_thread)."""
    release = threading.Event()

    def slow_flash(port=None, *args, **kwargs):
        release.wait(5.0)
        return _flash_payload()

    monkeypatch.setattr(server, "codi6_flash", slow_flash)
    box = {}
    with TestClient(server.app) as client:
        worker = threading.Thread(
            target=lambda: box.update(
                response=client.post("/api/codi6/firmware/flash", json={})),
            daemon=True)
        worker.start()
        time.sleep(0.25)
        started = time.monotonic()
        status = client.get("/api/status")
        elapsed = time.monotonic() - started
        release.set()
        worker.join(5.0)
    assert status.status_code == 200
    assert elapsed < 1.5
    assert box["response"].json()["ok"] is True


def test_route_flash_real_without_device_is_ok_false(cfgdir):
    """Sans avrdude/binaire/device ici : 200 + message explicite (pas 501)."""
    with TestClient(server.app) as client:
        response = client.post("/api/codi6/firmware/flash", json={})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["flashed"] is False
    assert body["message"].startswith("Flash impossible :")
    assert body["error"]


# ═══════════════════════════════════════════════════════════════
# 9. Génération de firmware/codi6/codi6.info.json (étage Docker)
# ═══════════════════════════════════════════════════════════════

BUILD_LOG_OK = (
    "Sketch uses 12345 bytes (38%) of program storage space. Maximum is "
    "32256 bytes.\nGlobal variables use 1450 bytes (70%) of dynamic memory, "
    "leaving 598 bytes for local variables. Maximum is 2048 bytes.\n"
)


def _load_builder():
    """Charge ``scripts/build_codi6_info.py`` (script hors paquet)."""
    path = Path(__file__).resolve().parent.parent / "scripts" / \
        "build_codi6_info.py"
    spec = importlib.util.spec_from_file_location("build_codi6_info", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _build_inputs(tmp_path):
    hex_path = tmp_path / "codi6.ino.hex"
    hex_path.write_text(":00000001FF\n", encoding="ascii")
    source = tmp_path / "codi6.ino"
    source.write_text("// sketch CODI6\n", encoding="utf-8")
    return hex_path, source


def test_build_info_parses_compiler_output(tmp_path):
    builder = _load_builder()
    hex_path, source = _build_inputs(tmp_path)
    info, error = builder.build_info(
        {"version": "1.0.0", "built": False, "note": "pas compile"},
        BUILD_LOG_OK, hex_path, source)
    assert error is None
    assert info["built"] is True
    assert info["ram_bytes"] == 1450
    assert info["flash_bytes"] == 12345
    assert info["sha256"] == hashlib.sha256(hex_path.read_bytes()).hexdigest()
    assert info["built_at"].endswith("Z")
    assert "note" not in info
    assert info["estimates"] == {
        "ram_bytes": 1450, "ram_limit": 2048, "ram_budget_pct": 70.8,
        "flash_bytes": 12345, "flash_limit": 32256, "flash_budget_pct": 38.3,
    }


def test_build_info_ram_guard_blocks(tmp_path):
    builder = _load_builder()
    hex_path, source = _build_inputs(tmp_path)
    log = BUILD_LOG_OK.replace("1450 bytes", "1700 bytes")
    info, error = builder.build_info({}, log, hex_path, source)
    assert info is None
    assert "RAM globale 1700 o > 1600 o" in error


def test_build_info_flash_guard_blocks(tmp_path):
    builder = _load_builder()
    hex_path, source = _build_inputs(tmp_path)
    log = BUILD_LOG_OK.replace("Sketch uses 12345 bytes", "Sketch uses 30000 bytes")
    info, error = builder.build_info({}, log, hex_path, source)
    assert info is None
    assert "flash 30000 o > 28707 o" in error


def test_build_info_unrecognised_log_fails(tmp_path):
    builder = _load_builder()
    hex_path, source = _build_inputs(tmp_path)
    info, error = builder.build_info({}, "compilation terminée\n", hex_path,
                                     source)
    assert info is None
    assert "non reconnue" in error
    assert "Global variables use" in error and "Sketch uses" in error


def test_build_info_missing_or_empty_hex_fails(tmp_path):
    builder = _load_builder()
    hex_path, source = _build_inputs(tmp_path)
    hex_path.unlink()
    info, error = builder.build_info({}, BUILD_LOG_OK, hex_path, source)
    assert info is None
    assert "binaire absent" in error
    empty = tmp_path / "vide.hex"
    empty.write_text("", encoding="ascii")
    info, error = builder.build_info({}, BUILD_LOG_OK, empty, source)
    assert info is None
    assert "binaire vide" in error


def test_build_info_cli_writes_json(tmp_path):
    """Le script (appelé par le Dockerfile) sort 0 et écrit l'info.json."""
    script = Path(__file__).resolve().parent.parent / "scripts" / \
        "build_codi6_info.py"
    hex_path, source = _build_inputs(tmp_path)
    log = tmp_path / "build.log"
    log.write_text(BUILD_LOG_OK, encoding="utf-8")
    base = tmp_path / "base.json"
    base.write_text(json.dumps({"version": "1.0.0", "built": False}),
                    encoding="utf-8")
    out = tmp_path / "out" / "codi6.info.json"
    proc = subprocess.run(
        [sys.executable, str(script), "--log", str(log), "--hex", str(hex_path),
         "--base", str(base), "--source", str(source), "--out", str(out)],
        capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["built"] is True
    assert written["flash_bytes"] == 12345
    assert written["ram_bytes"] == 1450
    assert written["sha256"] == hashlib.sha256(hex_path.read_bytes()).hexdigest()

    # Garde-fou : RAM hors budget → code retour 1 et aucun fichier écrit.
    log.write_text(BUILD_LOG_OK.replace("1450 bytes", "1900 bytes"),
                   encoding="utf-8")
    out2 = tmp_path / "out2.json"
    proc = subprocess.run(
        [sys.executable, str(script), "--log", str(log), "--hex", str(hex_path),
         "--base", str(base), "--source", str(source), "--out", str(out2)],
        capture_output=True, text=True, check=False)
    assert proc.returncode == 1
    assert "garde-fou" in proc.stderr
    assert not out2.exists()
