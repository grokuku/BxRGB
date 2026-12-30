#!/usr/bin/env python3
"""Tests de ``tools/codi6_probe.py`` — sonde série CODI6 (sans matériel).

L'environnement de dev/CI n'a NI CODI6 NI ``/dev/ttyUSB0``. On teste donc :

  * les **fonctions pures** : décodage des réponses (``PONG``, ``VERSION``,
    ``BOOT``, ``STATE``, ``OK …``, ``ERR UNKNOWN_CMD|BAD_CH|BAD_VALUE|
    TOO_LONG``), construction des séquences de commandes (`--on`,
    ``--from-config``), résolution du port (argument, by-id, sysfs, ttyUSB),
    messages d'erreur (EBUSY = daemon qui tient le port) ;
  * le **dialogue** avec un faux lien (réessais du PING, lignes envoyées,
    erreurs collectées, lignes ``BOOT`` mémorisées) ;
  * le **transport stdlib réel** sur un pseudo-terminal (``pty``) avec un
    firmware simulé en face : ``--on --save`` doit envoyer exactement
    ``CH n LEDS / MODE / COLOR / BRIGHT`` puis ``GLOBAL FPS``, ``APPLY``,
    ``SAVE``, et sortir en 0.

Lancement :
    python -m pytest tests/test_codi6_probe.py -v
"""

import errno
import importlib.util
import json
import os
import select
import threading
import time
from pathlib import Path

import pytest

TOOL_PATH = Path(__file__).resolve().parent.parent / "tools" / "codi6_probe.py"


@pytest.fixture(scope="module")
def probe():
    """Module ``tools/codi6_probe.py`` chargé par chemin (outil autonome)."""
    spec = importlib.util.spec_from_file_location("codi6_probe", TOOL_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeLink:
    """Lien série factice : répond aux commandes connues, mémorise les envois."""

    backend = "fake"

    def __init__(self, replies=None, default=None):
        self.replies = dict(replies or {})
        self.default = default
        self.written = []
        self.closed = False
        self._pending = []

    def write_line(self, text):
        command = str(text).strip()
        self.written.append(command)
        reply = self.replies.get(command, self.default)
        if reply is None:
            reply = self.canned(command)
        if reply:
            self._pending.append(reply)
        return len(command) + 1

    def read_line(self, timeout=0.2):
        if self._pending:
            return self._pending.pop(0)
        return None

    def drain(self):
        self._pending = []

    def close(self):
        self.closed = True

    @staticmethod
    def canned(command):
        """Réponses du firmware (miroir de firmware/codi6/codi6.ino)."""
        upper = command.upper()
        if upper == "PING":
            return "PONG 1"
        if upper == "VERSION":
            return "VERSION 2.0.0"
        if upper == "STATE":
            return ("STATE 1:18,incandescence,uni,255,80,0,255,0,0,50,60,fwd,"
                    "30;2:18,off,uni,255,80,0,255,0,0,50,60,fwd,30;"
                    "6:0,off,uni,255,80,0,255,0,0,50,60,fwd,30;FPS=25")
        if upper in ("APPLY", "SAVE"):
            return "OK " + upper
        if upper.startswith("GLOBAL FPS "):
            return upper.replace("GLOBAL FPS", "OK GLOBAL FPS")
        if upper.startswith("CH "):
            parts = upper.split()
            if len(parts) == 4 and parts[2] in ("COLOR", "COLOR2"):
                return " ".join(["OK", "CH", parts[1], parts[2]])
            if len(parts) == 4:
                return " ".join(["OK", "CH", parts[1], parts[2], parts[3]])
        return "ERR UNKNOWN_CMD"


# ═══════════════════════════════════════════════════════════════════
# 1. Décodage des réponses (fonctions pures)
# ═══════════════════════════════════════════════════════════════════

def test_classify_pong_version_boot(probe):
    pong = probe.classify_reply("PONG 1")
    assert pong["ok"] is True and pong["kind"] == "pong"

    version = probe.classify_reply("VERSION 1.0.0")
    assert version["ok"] is True and version["kind"] == "version"
    assert version["detail"] == "1.0.0"

    boot = probe.classify_reply("BOOT 1.0.0")
    assert boot["ok"] is True and boot["kind"] == "boot"
    assert boot["detail"] == "1.0.0"


def test_classify_ok_lines(probe):
    for line in ("OK APPLY", "OK SAVE", "OK GLOBAL FPS 25",
                 "OK CH 1 MODE 5", "OK CH 2 COLOR"):
        result = probe.classify_reply(line)
        assert result["ok"] is True
        assert result["kind"] == "ok"


def test_classify_err_codes(probe):
    for code in ("UNKNOWN_CMD", "BAD_CH", "BAD_VALUE", "TOO_LONG"):
        result = probe.classify_reply("ERR " + code)
        assert result["ok"] is False
        assert result["kind"] == "err"
        assert result["code"] == code
        assert result["detail"] == probe.ERROR_DESCRIPTIONS[code]
        assert probe.describe_error("ERR " + code).startswith(code)


def test_classify_empty_and_unknown(probe):
    empty = probe.classify_reply("")
    assert empty["ok"] is False and empty["kind"] == "empty"
    assert "aucune réponse" in empty["error"]

    unknown = probe.classify_reply("BLARB 42")
    assert unknown["ok"] is False and unknown["kind"] == "unknown"
    assert "inattendue" in unknown["error"]


def test_decode_state_line(probe):
    line = ("STATE 1:18,fire,255,80,0,50,60;2:36,chase,10,20,30,90,100;"
            "6:0,off,255,80,0,50,60;FPS=25")
    decoded = probe.decode_state(line)
    assert decoded["ok"] is True
    assert decoded["fps"] == 25
    assert [ch["id"] for ch in decoded["channels"]] == [1, 2, 6]
    first = decoded["channels"][0]
    assert first["leds"] == 18
    assert first["mode"] == "fire"
    assert first["color"] == [255, 80, 0]
    assert first["speed"] == 50
    assert first["brightness"] == 60
    assert decoded["channels"][1]["color"] == [10, 20, 30]
    assert decoded["channels"][2]["leds"] == 0


def test_decode_state_line_v2(probe):
    """STATE du firmware 2.0.0 : anim, palette, deux couleurs, sens, depth."""
    line = ("STATE 1:18,incandescence,uni,255,80,0,255,0,0,50,60,bounce,30;"
            "2:36,scroll,arcenciel,10,20,30,40,50,60,90,100,rev,70;FPS=40")
    decoded = probe.decode_state(line)
    assert decoded["ok"] is True
    assert decoded["format"] == 2
    assert decoded["fps"] == 40
    first = decoded["channels"][0]
    assert first["leds"] == 18
    assert first["anim"] == "incandescence"
    assert first["palette"] == "uni"
    assert first["colors"] == [[255, 80, 0], [255, 0, 0]]
    assert first["color"] == [255, 80, 0]
    assert first["color2"] == [255, 0, 0]
    assert first["speed"] == 50 and first["brightness"] == 60
    assert first["direction"] == "bounce"
    assert first["depth"] == 30
    second = decoded["channels"][1]
    assert second["anim"] == "scroll" and second["palette"] == "arcenciel"
    assert second["direction"] == "rev" and second["depth"] == 70
    lines = probe.format_state(decoded)
    assert "animation incandescence" in lines[0]
    assert "palette uni" in lines[0]
    assert "profondeur 30" in lines[0]
    assert lines[-1] == "FPS : 40"


def test_format_state_one_line_per_channel(probe):
    decoded = probe.decode_state(
        "STATE 1:18,fire,255,80,0,50,60;2:0,off,255,80,0,50,60;FPS=25")
    lines = probe.format_state(decoded)
    assert lines[0] == ("canal 1: 18 LED, mode fire, couleur 255,80,0, "
                        "vitesse 50, luminosité 60")
    assert lines[1] == ("canal 2: 0 LED, mode off, couleur 255,80,0, "
                        "vitesse 50, luminosité 60")
    assert lines[2] == "FPS : 25"


def test_decode_state_reports_malformed_without_raising(probe):
    decoded = probe.decode_state("STATE 1:18,fire,zz,80,0,50,60;FPS=25")
    assert decoded["ok"] is False
    assert "illisible" in decoded["error"]
    decoded = probe.decode_state("PONG 1")
    assert decoded["ok"] is False
    assert "STATE attendu" in decoded["error"]
    # tolérance : FPS illisible signalé, canaux valides conservés
    partial = probe.decode_state("STATE 1:18,off,0,0,0,0,0;FPS=abc")
    assert partial["fps"] is None
    assert partial["error"] and "FPS illisible" in partial["error"]
    assert len(partial["channels"]) == 1


# ═══════════════════════════════════════════════════════════════════
# 2. Résolution du port
# ═══════════════════════════════════════════════════════════════════

def test_resolve_port_explicit_argument_wins(probe, tmp_path):
    port, source = probe.resolve_port(explicit="/dev/ttyUSB7")
    assert port == "/dev/ttyUSB7" and source == "argument"


def test_resolve_port_by_id_glob(probe, tmp_path):
    by_id = tmp_path / "by-id"
    by_id.mkdir()
    target = by_id / "usb-1a86_USB_Serial-if00-port0"
    target.write_text("")
    port, source = probe.resolve_port(
        by_id_glob=str(by_id / "usb-1a86*"),
        sysfs_root=str(tmp_path / "nosys"),
        dev_root=str(tmp_path / "nodev"))
    assert source == "by-id"
    assert port == str(target)


def test_resolve_port_sysfs_vid_pid(probe, tmp_path):
    """Sysfs : le device USB parent porte idVendor 1a86 / idProduct 7523."""
    devices = tmp_path / "devices"
    usb = devices / "usb1" / "1-1"
    (usb).mkdir(parents=True)
    (usb / "idVendor").write_text("1a86\n")
    (usb / "idProduct").write_text("7523\n")
    port_node = usb / "1-1:1.0" / "ttyUSB0"
    port_node.mkdir(parents=True)
    other = devices / "usb1" / "1-2"
    other.mkdir(parents=True)
    (other / "idVendor").write_text("1234\n")
    (other / "idProduct").write_text("5678\n")
    other_node = other / "1-2:1.0" / "ttyUSB1"
    other_node.mkdir(parents=True)

    tty_root = tmp_path / "class" / "tty"
    tty_root.mkdir(parents=True)
    (tty_root / "ttyUSB0").mkdir()
    os.symlink(port_node, tty_root / "ttyUSB0" / "device")
    (tty_root / "ttyUSB1").mkdir()
    os.symlink(other_node, tty_root / "ttyUSB1" / "device")
    (tty_root / "ttyS0").mkdir()

    found = probe.sysfs_codi6_ports(sysfs_root=str(tty_root), dev_root="/dev")
    assert found == ["/dev/ttyUSB0"]

    port, source = probe.resolve_port(
        by_id_glob=str(tmp_path / "none*"),
        sysfs_root=str(tty_root), dev_root="/dev")
    assert port == "/dev/ttyUSB0" and source == "sysfs"


def test_resolve_port_ttyusb_fallback(probe, tmp_path):
    dev = tmp_path / "dev"
    dev.mkdir()
    (dev / "ttyUSB3").write_text("")
    port, source = probe.resolve_port(
        by_id_glob=str(tmp_path / "none*"),
        sysfs_root=str(tmp_path / "nosys"),
        dev_root=str(dev))
    assert source == "ttyUSB"
    assert port == str(dev / "ttyUSB3")


def test_resolve_port_nothing_found(probe, tmp_path):
    port, source = probe.resolve_port(
        by_id_glob=str(tmp_path / "none*"),
        sysfs_root=str(tmp_path / "nosys"),
        dev_root=str(tmp_path / "nodev"))
    assert port is None and source is None


# ═══════════════════════════════════════════════════════════════════
# 3. Séquences de commandes
# ═══════════════════════════════════════════════════════════════════

def test_white_commands_channels_1_to_4(probe):
    commands = probe.white_commands()
    for channel in (1, 2, 3, 4):
        assert "CH %d LEDS 18" % channel in commands
        assert "CH %d ANIM static" % channel in commands
        assert "CH %d PALETTE uni" % channel in commands
        assert "CH %d COLOR 255,255,255" % channel in commands
        assert "CH %d BRIGHT 30" % channel in commands
    assert not any(line.startswith("CH 5") for line in commands)
    assert not any(line.startswith("CH 6") for line in commands)
    assert commands[-2:] == ["GLOBAL FPS 25", "APPLY"]
    # ordre : par canal, LEDS puis ANIM puis PALETTE puis COLOR puis BRIGHT
    assert commands.index("CH 1 LEDS 18") < commands.index("CH 1 ANIM static")
    assert commands.index("CH 1 ANIM static") < commands.index("CH 1 PALETTE uni")
    assert commands.index("CH 1 PALETTE uni") < commands.index("CH 1 COLOR 255,255,255")
    assert commands.index("CH 1 COLOR 255,255,255") < commands.index("CH 1 BRIGHT 30")


def test_white_commands_legacy_firmware_uses_mode(probe):
    """Firmware 1.x : `CH n MODE static` (pas d'ANIM/PALETTE)."""
    commands = probe.white_commands(legacy=True)
    assert "CH 1 MODE static" in commands
    assert not any("ANIM" in line or "PALETTE" in line for line in commands)


def test_white_commands_brightness_override(probe):
    commands = probe.white_commands(bright=100)
    assert "CH 1 BRIGHT 100" in commands
    assert "CH 4 BRIGHT 100" in commands
    # valeur hors bornes : bornée (jamais d'ERR BAD_VALUE pour rien)
    assert "CH 1 BRIGHT 100" in probe.white_commands(bright=999)
    assert "CH 1 BRIGHT 0" in probe.white_commands(bright=-5)


def test_config_commands_replays_section(probe):
    section = {
        "device": {"fps": 30},
        "channels": [
            {"id": 1, "wired": True, "leds": 18,
             "effect": {"mode": "fire", "color": [255, 80, 0],
                        "color2": [255, 0, 0], "speed": 50,
                        "brightness": 60, "direction": "fwd"}},
            {"id": 4, "wired": True, "leds": 36,
             "effect": {"mode": "chase", "color": [0, 128, 255],
                        "color2": [255, 255, 0], "speed": 90,
                        "brightness": 80, "direction": "rev"}},
            {"id": 5, "wired": False, "leds": 0,
             "effect": {"mode": "off", "color": [1, 2, 3],
                        "color2": [4, 5, 6], "speed": 10,
                        "brightness": 20, "direction": "fwd"}},
        ],
    }
    commands = probe.config_commands(section)
    assert "CH 1 LEDS 18" in commands
    # `mode: fire` (config 1.x) est migré vers animation × palette
    assert "CH 1 ANIM incandescence" in commands
    assert "CH 1 PALETTE uni" in commands
    assert "CH 1 DEPTH 30" in commands
    assert "CH 1 COLOR 255,80,0" in commands
    assert "CH 1 COLOR2 255,0,0" in commands
    assert "CH 1 SPEED 50" in commands
    assert "CH 1 BRIGHT 60" in commands
    assert "CH 1 DIR fwd" in commands
    assert "CH 4 LEDS 36" in commands
    assert "CH 4 ANIM scroll" in commands      # `chase` → scroll × deux
    assert "CH 4 PALETTE deux" in commands
    assert "CH 4 COLOR 0,128,255" in commands
    assert "CH 4 DIR rev" in commands
    assert not any(" MODE " in line for line in commands)
    # connecteur 5 libre (non câblé, 0 LED, off) : rien à envoyer
    assert not any(line.startswith("CH 5") for line in commands)
    assert commands[-2:] == ["GLOBAL FPS 30", "APPLY"]


def test_config_commands_accepts_the_new_effect_shape(probe):
    """Section au schéma courant (`anim`/`palette`/`colors`/`depth`)."""
    section = {"device": {"fps": 25}, "channels": [
        {"id": 3, "wired": True, "leds": 24,
         "effect": {"anim": "incandescence", "palette": "feu",
                    "colors": [[1, 2, 3], [4, 5, 6]], "speed": 40,
                    "brightness": 70, "direction": "bounce", "depth": 65}},
    ]}
    commands = probe.config_commands(section)
    assert "CH 3 ANIM incandescence" in commands
    assert "CH 3 PALETTE feu" in commands
    assert "CH 3 DEPTH 65" in commands
    assert "CH 3 COLOR 1,2,3" in commands
    assert "CH 3 COLOR2 4,5,6" in commands
    assert "CH 3 DIR bounce" in commands


def test_config_commands_legacy_firmware(probe):
    """Firmware 1.x : un seul `CH n MODE` dérivé du couple (anim, palette)."""
    section = {"device": {"fps": 25}, "channels": [
        {"id": 1, "wired": True, "leds": 18,
         "effect": {"anim": "scroll", "palette": "arcenciel",
                    "direction": "bounce", "depth": 40}},
    ]}
    commands = probe.config_commands(section, legacy=True)
    assert "CH 1 MODE rainbow" in commands
    assert "CH 1 DIR fwd" in commands          # `bounce` inconnu du 1.x
    assert not any("ANIM" in line or "PALETTE" in line or "DEPTH" in line
                   for line in commands)


def test_config_commands_keeps_wired_off_channel(probe):
    """Un canal CÂBLÉ éteint est bien rejoué (MODE off explicite)."""
    section = {"device": {"fps": 25}, "channels": [
        {"id": 2, "wired": True, "leds": 0,
         "effect": {"mode": "off"}},
    ]}
    commands = probe.config_commands(section)
    assert "CH 2 LEDS 0" in commands
    assert "CH 2 ANIM off" in commands


def test_config_commands_rejects_malformed_section(probe):
    with pytest.raises(probe.ProbeError):
        probe.config_commands(None)
    with pytest.raises(probe.ProbeError):
        probe.config_commands({"device": {}})


def test_config_commands_sanitizes_bad_values(probe):
    section = {"device": {"fps": 999}, "channels": [
        {"id": 1, "wired": True, "leds": 500,
         "effect": {"mode": "static", "color": ["a", None, 3],
                    "speed": -4, "brightness": "x", "direction": "sideways"}},
    ]}
    commands = probe.config_commands(section)
    assert "CH 1 LEDS 90" in commands          # borné à MAX_LEDS_PER_CHANNEL
    assert "CH 1 COLOR 0,0,3" in commands      # composante invalide → 0
    assert "CH 1 SPEED 0" in commands
    assert "CH 1 BRIGHT 60" in commands        # défaut
    assert "CH 1 DIR fwd" in commands          # direction invalide → fwd
    assert "GLOBAL FPS 60" in commands         # fps borné à 60


def test_load_config_and_errors(probe, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"codi6": {"channels": []}}))
    assert probe.load_config(str(path))["codi6"]["channels"] == []

    with pytest.raises(probe.ProbeError) as missing:
        probe.load_config(str(tmp_path / "absent.json"))
    assert "introuvable" in str(missing.value)
    assert "--from-config" in str(missing.value)

    broken = tmp_path / "broken.json"
    broken.write_text("{pas du json")
    with pytest.raises(probe.ProbeError) as illisible:
        probe.load_config(str(broken))
    assert "illisible" in str(illisible.value)


# ═══════════════════════════════════════════════════════════════════
# 4. Messages d'erreur d'ouverture (port tenu par le daemon)
# ═══════════════════════════════════════════════════════════════════

def test_describe_open_error_ebusy_points_to_the_daemon(probe):
    exc = OSError(errno.EBUSY, "Device or resource busy")
    message = probe.describe_open_error("/dev/ttyUSB0", exc)
    assert "EBUSY" in message
    assert "EXCLUSIF" in message
    assert "docker stop bxrgb" in message
    assert "docker start bxrgb" in message


def test_describe_open_error_other_errnos(probe):
    assert "EACCES" in probe.describe_open_error(
        "/dev/ttyUSB0", OSError(errno.EACCES, "Permission denied"))
    assert "introuvable" in probe.describe_open_error(
        "/dev/ttyUSB0", OSError(errno.ENOENT, "No such file"))
    assert "impossible" in probe.describe_open_error(
        "/dev/ttyUSB0", OSError(errno.EIO, "I/O error"))


def test_open_link_missing_device_raises_oserror(probe, tmp_path):
    with pytest.raises(OSError):
        probe.open_link(str(tmp_path / "absent"), probe.BAUDRATE)


# ═══════════════════════════════════════════════════════════════════
# 5. Dialogue avec un faux lien (PING, erreurs, BOOT)
# ═══════════════════════════════════════════════════════════════════

def test_probe_wait_ready_retries_then_succeeds(probe):
    link = FakeLink()
    out = []
    prb = probe.Probe(link, timeout=0.02, out=out.append)
    original = FakeLink.canned
    calls = {"n": 0}

    def flaky(command):
        """Les deux premiers PING se perdent (carte qui démarre)."""
        if command.upper() == "PING":
            calls["n"] += 1
            return "PONG 1" if calls["n"] >= 3 else None
        return original(command)

    link.canned = flaky
    assert prb.wait_ready(wait=1.0, delay=0.02) is True
    assert calls["n"] == 3
    assert link.written == ["PING", "PING", "PING"]
    assert any("essai 3" in line for line in out)


def test_probe_wait_ready_gives_up(probe):
    link = FakeLink(default="")            # MCU muet
    out = []
    prb = probe.Probe(link, timeout=0.01, out=out.append)
    assert prb.wait_ready(wait=0.05, delay=0.01) is False
    assert len(link.written) >= 2
    assert any("aucune réponse" in line for line in out)


def test_probe_records_boot_lines_and_errors(probe):
    link = FakeLink()
    out = []
    prb = probe.Probe(link, timeout=0.05, out=out.append)
    link._pending.append("BOOT 1.0.0")
    result = prb.send("PING")
    assert result["ok"] is True
    assert prb.boot_lines == ["BOOT 1.0.0"]
    assert any("BOOT 1.0.0" in line for line in out)

    link.replies["CH 9 MODE fire"] = "ERR BAD_CH"
    bad = prb.send("CH 9 MODE fire")
    assert bad["ok"] is False and bad["code"] == "BAD_CH"
    assert "CH 9 MODE fire" in prb.errors
    assert any("BAD_CH" in line and "canal hors 1..6" in line for line in out)


def test_probe_rejects_overlong_line(probe):
    link = FakeLink()
    prb = probe.Probe(link, timeout=0.01, out=lambda line="": None)
    result = prb.send("CH 1 COLOR " + "9" * 200)
    assert result["ok"] is False
    assert "95" in result["error"]
    assert link.written == []


# ═══════════════════════════════════════════════════════════════════
# 6. Modes sans matériel : --parse-only
# ═══════════════════════════════════════════════════════════════════

def test_parse_only_recognises_all_replies(probe):
    import io

    lines = [
        "PONG 1",
        "VERSION 1.0.0",
        "BOOT 1.0.0",
        "STATE 1:18,fire,255,80,0,50,60;6:0,off,255,80,0,50,60;FPS=25",
        "OK APPLY",
        "ERR BAD_VALUE",
    ]
    out = []
    code = probe.parse_only(stream=io.StringIO("\n".join(lines)),
                            out=out.append)
    assert code == 0
    text = "\n".join(out)
    assert "PONG" in text and "ok=True" in text
    assert "canal 1: 18 LED, mode fire" in text
    assert "FPS : 25" in text
    assert "BAD_VALUE" in text


def test_parse_only_unknown_line_fails(probe):
    import io

    out = []
    code = probe.parse_only(stream=io.StringIO("PONG 1\nBLARB\n"),
                            out=out.append)
    assert code == 1
    assert any("INCONNU" in line for line in out)


def test_parse_only_empty_input_fails(probe):
    import io

    out = []
    assert probe.parse_only(stream=io.StringIO(""), out=out.append) == 1


# ═══════════════════════════════════════════════════════════════════
# 7. main() : flux complet avec un faux lien
# ═══════════════════════════════════════════════════════════════════

def _run_main(probe, monkeypatch, link, argv):
    monkeypatch.setattr(probe, "open_link",
                        lambda path, baudrate=0: (link, "fake"))
    return probe.main(argv)


def test_main_on_save_sends_expected_sequence(probe, monkeypatch, capsys):
    link = FakeLink()
    code = _run_main(probe, monkeypatch, link, [
        "--port", "/dev/ttyUSB0", "--on", "--save", "--settle", "0",
        "--timeout", "0.05", "--ping-wait", "1", "--ping-delay", "0.01",
    ])
    assert code == 0
    assert link.written[0] == "PING"
    assert "VERSION" in link.written
    assert "CH 1 LEDS 18" in link.written
    assert "CH 4 COLOR 255,255,255" in link.written
    assert "GLOBAL FPS 25" in link.written
    assert "APPLY" in link.written
    assert "SAVE" in link.written
    assert link.closed is True

    output = capsys.readouterr().out
    assert "canal 1:" in output                 # STATE décodé
    assert "72 LED" in output                   # avertissement alimentation
    assert "chuter l'alimentation" in output
    assert "État en RAM seulement" not in output   # --save ⇒ pas d'alerte


def test_main_on_without_save_warns_about_volatile_state(probe, monkeypatch,
                                                         capsys):
    link = FakeLink()
    code = _run_main(probe, monkeypatch, link, [
        "--port", "/dev/ttyUSB0", "--on", "--settle", "0",
        "--timeout", "0.05", "--ping-wait", "1", "--ping-delay", "0.01",
    ])
    assert code == 0
    assert "SAVE" not in link.written
    assert "État en RAM seulement" in capsys.readouterr().out


def test_main_from_config_replays_config(probe, monkeypatch, tmp_path, capsys):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"codi6": {
        "device": {"fps": 40},
        "channels": [
            {"id": 1, "wired": True, "leds": 18,
             "effect": {"mode": "rainbow", "color": [10, 20, 30],
                        "color2": [40, 50, 60], "speed": 70,
                        "brightness": 55, "direction": "rev"}},
            {"id": 5, "wired": False, "leds": 0,
             "effect": {"mode": "off"}},
        ],
    }}))
    link = FakeLink()
    code = _run_main(probe, monkeypatch, link, [
        "--port", "/dev/ttyUSB0", "--on", "--from-config", str(config),
        "--settle", "0", "--timeout", "0.05", "--ping-wait", "1",
        "--ping-delay", "0.01",
    ])
    assert code == 0
    assert "CH 1 LEDS 18" in link.written
    assert "CH 1 ANIM scroll" in link.written       # `rainbow` migré
    assert "CH 1 PALETTE arcenciel" in link.written
    assert "CH 1 COLOR 10,20,30" in link.written
    assert "CH 1 COLOR2 40,50,60" in link.written
    assert "CH 1 SPEED 70" in link.written
    assert "CH 1 BRIGHT 55" in link.written
    assert "CH 1 DIR rev" in link.written
    assert "GLOBAL FPS 40" in link.written
    assert "APPLY" in link.written
    # pas de blanc : le canal 4 n'est pas dans la config
    assert "CH 4 COLOR 255,255,255" not in link.written
    assert "Rejeu de config.json" in capsys.readouterr().out


def test_main_send_manual_command(probe, monkeypatch, capsys):
    link = FakeLink()
    code = _run_main(probe, monkeypatch, link, [
        "--port", "/dev/ttyUSB0", "--send", "CH 2 MODE static",
        "--send", "SAVE", "--settle", "0", "--timeout", "0.05",
        "--ping-wait", "1", "--ping-delay", "0.01",
    ])
    assert code == 0
    assert "CH 2 MODE static" in link.written
    assert "SAVE" in link.written
    assert "Commande manuelle" in capsys.readouterr().out


def test_main_save_alone(probe, monkeypatch):
    link = FakeLink()
    code = _run_main(probe, monkeypatch, link, [
        "--port", "/dev/ttyUSB0", "--save", "--state", "--settle", "0",
        "--timeout", "0.05", "--ping-wait", "1", "--ping-delay", "0.01",
    ])
    assert code == 0
    assert link.written.count("SAVE") == 1
    assert not any(line.startswith("CH ") for line in link.written)


def test_main_exits_1_when_mcu_is_mute(probe, monkeypatch, capsys):
    link = FakeLink(default="")
    code = _run_main(probe, monkeypatch, link, [
        "--port", "/dev/ttyUSB0", "--settle", "0", "--timeout", "0.01",
        "--ping-wait", "0.05", "--ping-delay", "0.01",
    ])
    assert code == 1
    output = capsys.readouterr().out
    assert "n'a pas répondu au PING" in output
    assert link.closed is True


def test_main_exits_1_when_port_is_busy(probe, monkeypatch, capsys):
    def busy(path, baudrate=0):
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(probe, "open_link", busy)
    code = probe.main(["--port", "/dev/ttyUSB0"])
    assert code == 1
    output = capsys.readouterr().out
    assert "EBUSY" in output and "docker stop bxrgb" in output


def test_main_reports_missing_port(probe, monkeypatch, capsys):
    monkeypatch.setattr(probe, "resolve_port", lambda explicit=None: (None, None))
    code = probe.main(["--settle", "0"])
    assert code == 1
    assert "Aucun port série CODI6" in capsys.readouterr().out


def test_main_reports_command_errors_but_keeps_exit_0(probe, monkeypatch,
                                                      capsys):
    link = FakeLink(replies={"CH 2 MODE static": "ERR BAD_VALUE"})
    code = _run_main(probe, monkeypatch, link, [
        "--port", "/dev/ttyUSB0", "--send", "CH 2 MODE static",
        "--settle", "0", "--timeout", "0.05", "--ping-wait", "1",
        "--ping-delay", "0.01",
    ])
    assert code == 0                     # le MCU a répondu (PONG)
    output = capsys.readouterr().out
    assert "BAD_VALUE" in output
    assert "refusée" in output


# ═══════════════════════════════════════════════════════════════════
# 8. Transport stdlib réel sur un pseudo-terminal (firmware simulé)
# ═══════════════════════════════════════════════════════════════════

def _fake_firmware(master_fd, received, stop):
    """Boucle « firmware » : lit des lignes et répond comme codi6.ino."""
    import tty

    try:
        tty.setraw(master_fd)
    except Exception:
        pass
    buffer = b""
    while not stop.is_set():
        try:
            ready, _, _ = select.select([master_fd], [], [], 0.1)
        except (OSError, ValueError):
            return
        if not ready:
            continue
        try:
            chunk = os.read(master_fd, 256)
        except OSError:
            return
        if not chunk:
            continue
        buffer += chunk
        while b"\n" in buffer:
            raw, _, buffer = buffer.partition(b"\n")
            command = raw.decode("ascii", "replace").strip()
            if not command:
                continue
            received.append(command)
            reply = FakeLink.canned(command)
            os.write(master_fd, (reply + "\n").encode("ascii"))


@pytest.mark.skipif(not hasattr(os, "openpty") and not hasattr(os, "ttyname"),
                    reason="pty indisponible sur cette plateforme")
def test_stdlib_transport_over_pty_end_to_end(probe, capsys):
    """Bout en bout sur un pty : ouverture exclusive, PING, --on, SAVE."""
    import pty

    try:
        master, slave = pty.openpty()
    except OSError:  # pragma: no cover - environnement sans pty
        pytest.skip("pty indisponible")
    name = os.ttyname(slave)
    received = []
    stop = threading.Event()
    worker = threading.Thread(target=_fake_firmware,
                              args=(master, received, stop), daemon=True)
    worker.start()
    try:
        code = probe.main([
            "--port", name, "--on", "--save", "--settle", "0",
            "--timeout", "0.5", "--ping-wait", "2", "--ping-delay", "0.1",
        ])
    finally:
        stop.set()
        worker.join(2.0)
        os.close(master)
        os.close(slave)

    assert code == 0
    assert received[0] == "PING"
    assert "CH 1 LEDS 18" in received
    assert "CH 4 BRIGHT 30" in received
    # STATE est relu une dernière fois pour montrer l'état après actions.
    assert received[-4:] == ["GLOBAL FPS 25", "APPLY", "SAVE", "STATE"]

    output = capsys.readouterr().out
    assert "Port série : %s (argument)" % name in output
    assert "Ouverture (stdlib)" in output
    assert "PONG 1" in output
    assert "canal 1:" in output
    assert "0 en erreur" in output
