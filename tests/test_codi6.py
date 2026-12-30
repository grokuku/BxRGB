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
    """Port série factice qui répond comme le firmware CODI6.

    ``replies`` permet de forcer la réponse à une commande précise
    (``{"PING": "ERR BAD_VALUE"}``), ``silent`` simule un MCU muet.
    """

    def __init__(self, replies=None, silent=False):
        self.replies = dict(replies or {})
        self.silent = silent
        self.written = []
        self.closed = False
        self.in_waiting = 0
        self._buffer = b""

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
    @staticmethod
    def _firmware(line):
        """Réponses du firmware (firmware/codi6/codi6.ino)."""
        upper = line.upper()
        if upper == "PING":
            return "PONG 1"
        if upper == "VERSION":
            return "VERSION 1.0.0"
        if upper == "STATE":
            return "STATE 1:18,fire,255,80,0,50,60;FPS=25"
        if upper in ("APPLY", "SAVE"):
            return f"OK {upper}"
        if upper.startswith("GLOBAL FPS "):
            return upper.replace("GLOBAL FPS", "OK GLOBAL FPS")
        if upper.startswith("CH "):
            parts = upper.split()
            if len(parts) == 4 and parts[2] in ("LEDS", "SPEED", "BRIGHT",
                                                "MODE", "DIR"):
                return " ".join(["OK", "CH", parts[1], parts[2], parts[3]])
            if len(parts) == 4 and parts[2] in ("COLOR", "COLOR2"):
                return " ".join(["OK", "CH", parts[1], parts[2]])
        return "ERR UNKNOWN_CMD"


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
    assert section["channels"][0]["effect"]["mode"] == "fire"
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
    assert ch1["effect"]["mode"] == "off"        # mode inconnu
    assert ch1["effect"]["color"] == [255, 0, 3]
    assert ch1["effect"]["color2"] == [0, 0, 0]  # forme invalide → noir
    assert ch1["effect"]["speed"] == 100
    assert ch1["effect"]["brightness"] == 0
    assert ch1["effect"]["direction"] == "fwd"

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
    section["channels"][0]["effect"]["mode"] = "chase"
    saved = config.save_codi6(section)
    assert saved["channels"][3]["leds"] == 36
    reloaded = config.load()["codi6"]
    assert reloaded["channels"][3]["leds"] == 36
    assert reloaded["channels"][0]["effect"]["mode"] == "chase"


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
    """Les 7 lignes du protocole sont produites avec la bonne syntaxe."""
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    # état mémoire : canal 1 en « fire » (défaut)
    result = codi6.codi6_push_channel(1, {
        "leds": 24,
        "effect": {"mode": "chase", "color": [1, 2, 3],
                   "color2": [4, 5, 6], "speed": 77, "brightness": 33,
                   "direction": "rev"},
    })
    assert result["ok"] is True
    assert result["sent"] == [
        "CH 1 LEDS 24",
        "CH 1 MODE chase",
        "CH 1 COLOR 1,2,3",
        "CH 1 COLOR2 4,5,6",
        "CH 1 SPEED 77",
        "CH 1 BRIGHT 33",
        "CH 1 DIR rev",
    ]


def test_push_channel_only_sends_differences(monkeypatch, attached):
    """Deuxième poussée identique → aucune ligne sur le fil."""
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    payload = {"effect": {"mode": "static", "color": [10, 20, 30]}}
    first = codi6.codi6_push_channel(2, payload)
    assert first["sent"] == ["CH 2 MODE static", "CH 2 COLOR 10,20,30"]
    sent_before = len(attached.written)

    second = codi6.codi6_push_channel(2, payload)
    assert second["ok"] is True
    assert second["sent"] == []
    assert len(attached.written) == sent_before

    # Un seul champ changé → une seule ligne.
    third = codi6.codi6_push_channel(2, {"effect": {"speed": 10}})
    assert third["sent"] == ["CH 2 SPEED 10"]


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
                                         "effect": {"mode": "static"}})
    assert result["ok"] is True
    assert result["sent"] == ["CH 5 LEDS 12", "CH 5 MODE static"]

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
    attached.replies["CH 1 MODE chase"] = "ERR BAD_VALUE"
    before = codi6.codi6_get_settings()["channels"][0]["effect"]["mode"]

    result = codi6.codi6_push_channel(1, {"effect": {"mode": "chase"}})
    assert result["ok"] is False
    assert codi6.codi6_get_settings()["channels"][0]["effect"]["mode"] == before


def test_apply_state_sends_fps_and_only_board_channels(monkeypatch, attached):
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    section = codi6.codi6_get_settings()
    section["device"]["fps"] = 40
    section["channels"][0]["effect"]["mode"] = "rainbow"
    result = codi6.codi6_apply_state(section)

    assert result["ok"] is True
    assert result["sent"] == ["GLOBAL FPS 40", "CH 1 MODE rainbow"]
    # deuxième application : plus rien à envoyer
    assert codi6.codi6_apply_state(section)["unchanged"] is True


def test_apply_state_force_sends_everything(monkeypatch, attached):
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    result = codi6.codi6_apply_state(codi6.codi6_get_settings(), force=True)
    assert result["ok"] is True
    assert result["sent"][0] == "GLOBAL FPS 25"
    assert "CH 1 LEDS 18" in result["sent"]
    assert "CH 4 MODE fire" in result["sent"]
    # les connecteurs libres (0 LED, mode off) ne produisent aucune ligne
    assert not any(line.startswith("CH 5") for line in result["sent"])
    assert not any(line.startswith("CH 6") for line in result["sent"])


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
    section["channels"][0]["effect"]["mode"] = "chase"

    result = codi6.codi6_apply_state(section, non_blocking=True)
    assert result["async"] is True
    assert result["queued"] == 1
    gate.set()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not attached.written:
        time.sleep(0.01)
    assert attached.written == ["CH 1 MODE chase"]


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
    assert result["firmware"] == "1.0.0"
    assert result["connected"] is True
    assert port.written[0] == "PING"
    assert "VERSION" in port.written
    assert "GLOBAL FPS 25" in port.written        # poussée complète
    assert "CH 1 MODE fire" in port.written

    # Idempotent : un second appel ne rouvre pas le port.
    calls = []
    monkeypatch.setattr(codi6, "_open_port", lambda name: calls.append(name))
    assert codi6.codi6_connect()["ok"] is True
    assert calls == []

    codi6.codi6_close()
    assert port.closed is True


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
                           "firmware", "channels", "error"}
    assert len(status["channels"]) == 6


def test_update_settings_pushes_only_the_patch(monkeypatch, attached):
    monkeypatch.setattr(codi6, "ACK_TIMEOUT", 0.05)
    result = codi6.codi6_update_settings(
        channels=[{"id": 3, "effect": {"mode": "breathe"}}])
    assert result["settings"]["channels"][2]["effect"]["mode"] == "breathe"
    assert result["settings"]["channels"][0]["effect"]["mode"] == "fire"
    assert result["push"]["sent"] == ["CH 3 MODE breathe"]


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
    assert payload["codi6"]["channels"][0]["effect"]["mode"] == "fire"


def test_save_current_freezes_codi6_and_saves_eeprom(monkeypatch, bx):
    """Save fige l'état mémoire CODI6 et demande l'écriture EEPROM."""
    codi6.codi6_update_settings(
        channels=[{"id": 1, "effect": {"mode": "rainbow"}}], push=False)
    saved = []
    monkeypatch.setattr(codi6, "_send", lambda cmd: (saved.append(cmd),
                        {"ok": True, "ack": "OK SAVE", "error": None})[1])

    reference = bx.save_current()

    assert reference["codi6"]["channels"][0]["effect"]["mode"] == "rainbow"
    assert saved == ["SAVE"]
    on_disk = config.load()["codi6"]
    assert on_disk["channels"][0]["effect"]["mode"] == "rainbow"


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
                          "effect": {"mode": "chase", "speed": 90}}],
            "fps": 30,
        })
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["settings"]["device"]["fps"] == 30
    channel = body["settings"]["channels"][1]
    assert channel["leds"] == 24
    assert channel["effect"]["mode"] == "chase"
    assert channel["effect"]["speed"] == 90
    # Le boîtier est absent : la poussée est un échec explicite, pas un ok.
    assert body["push"]["ok"] is False
    assert "non ouvert" in body["push"]["errors"][0]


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
    assert info["version"] == "1.0.0"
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
        "/usr/bin/avrdude", "-c", "arduino", "-p", "m328p",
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
