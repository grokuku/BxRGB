#!/usr/bin/env python3
"""Tests du backend Aura (carte mère ASUS, HID 0b05:18f3) — matériel simulé.

L'environnement de dev/CI n'a NI contrôleur Aura NI ``/dev/hidraw`` Aura.
Tout est donc injecté :

  * l'énumération sysfs passe par ``HIDRAW_SYSFS`` / ``DEV_ROOT`` (remplacés
    par une arborescence factice dans ``tmp_path``) ;
  * TOUT le matériel passe par UN seul point d'injection
    (``ballistix.aura._hidraw_request``) — un ``FakeAura`` répond ``EC 30`` /
    ``EC 02``, refuse les écritures sur la mauvaise interface HID ou reste
    muet ;
  * la config est isolée dans ``tmp_path`` (aucun fichier de l'utilisateur
    n'est touché).

On vérifie : disponibilité/détection (sysfs, sonde EC B0, élection du bon
nœud), décodage de la table (offsets 6/31/33 + garde-fous), encodage des
trames (65 octets, report id 0xEC), application par mode (effet global vs
static par canal), diff (aucune trame si rien ne change), identification
d'une zone, normalisation de la config, Save/Cancel, démarrage non bloquant
et absence de matériel (jamais d'exception), plus la cohérence de la sonde
CLI ``tools/aura_probe.py`` (lecture seule).

Lancement :
    python -m pytest tests/test_aura.py -v
"""

import importlib.util
import json
import socket
import threading
import time
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ballistix import aura, config, server


# ═══════════════════════════════════════════════════════════════
# Doubles matériels
# ═══════════════════════════════════════════════════════════════

def make_config_reply(argb=1, mainboard=10, headers=2, reply_id=0x30):
    """Réponse ``EC 30`` factice : table à partir de l'offset 4."""
    reply = bytearray(aura.PACKET_LEN)
    reply[0] = aura.REPORT_ID
    reply[1] = reply_id
    reply[2] = 0x00
    reply[3] = 0x00
    # Quelques octets de remplissage réalistes (le reste de la table).
    table = bytearray(60)
    for index in range(len(table)):
        table[index] = (0x10 + index) & 0xFF
    table[aura.CONFIG_ARGB_CHANNELS - 4] = argb
    table[aura.CONFIG_MAINBOARD_LEDS - 4] = mainboard
    table[aura.CONFIG_RGB12V_HEADERS - 4] = headers
    reply[4:64] = table
    return bytes(reply)


def make_firmware_reply(text="AULA3-6K75-0109"):
    """Réponse ``EC 02`` + 16 octets ASCII (NUL complété)."""
    reply = bytearray(aura.PACKET_LEN)
    reply[0] = aura.REPORT_ID
    reply[1] = 0x02
    raw = text.encode("ascii")[:16]
    reply[2:2 + len(raw)] = raw
    return bytes(reply)


class FakeAura:
    """Transport factice : répond aux requêtes, enregistre les trames.

    ``reject`` liste les nœuds dont l'écriture est refusée (seconde
    interface HID du contrôleur), ``silent`` simule un contrôleur muet.
    """

    def __init__(self, path="/dev/hidraw3", argb=1, mainboard=10, headers=2,
                 firmware="AULA3-6K75-0109", silent=False, reject=()):
        self.path = path
        self.argb = argb
        self.mainboard = mainboard
        self.headers = headers
        self.firmware = firmware
        self.silent = silent
        self.reject = set(reject)
        self.calls = []          # [(path, frame)]
        self.frames = []         # trames acceptées (hors requêtes)

    # ── API de _hidraw_request ────────────────────────────────────
    def __call__(self, path, frame, expect_reply=False, timeout=0.4):
        assert len(frame) == aura.PACKET_LEN, "toute trame fait 65 octets"
        self.calls.append((path, bytes(frame)))
        if self.silent:
            return {"ok": False, "reply": b"",
                    "error": f"aucune réponse de {path} (timeout 400 ms)"}
        if path in self.reject:
            return {"ok": False, "reply": b"",
                    "error": f"écriture refusée sur {path} : EIO"}
        if path != self.path:
            return {"ok": False, "reply": b"",
                    "error": f"aucune réponse de {path} (timeout 400 ms)"}
        opcode = frame[1]
        if opcode == aura.OP_CONFIG:
            return {"ok": True,
                    "reply": make_config_reply(self.argb, self.mainboard,
                                               self.headers),
                    "error": None}
        if opcode == aura.OP_FIRMWARE:
            return {"ok": True, "reply": make_firmware_reply(self.firmware),
                    "error": None}
        # Trame d'état : le contrôleur n'acquitte rien.
        self.frames.append(bytes(frame))
        return {"ok": True, "reply": b"", "error": None}

    # ── Lecture des trames enregistrées ───────────────────────────
    def state_frames(self):
        """Trames d'état seules (sans l'init gen1 ni les requêtes)."""
        return [f for f in self.frames
                if f[1] in (aura.OP_EFFECT, aura.OP_COLOR, aura.OP_COMMIT)]


class FakeSysfs:
    """Arborescence sysfs factice : ``/sys/class/hidraw/hidrawN/device/uevent``."""

    def __init__(self, root: Path, dev: Path):
        self.root = root
        self.dev = dev

    def add(self, name, vid="00000B05", pid="000018F3", hid_name="ASUS AURA LED Controller",
            phys="usb-0000:05:00.3-4/input2", bus="0003", create_node=True):
        device = self.root / name / "device"
        device.mkdir(parents=True, exist_ok=True)
        (device / "uevent").write_text(
            "DRIVER=hid-generic\n"
            f"HID_ID={bus}:{vid}:{pid}\n"
            f"HID_NAME={hid_name}\n"
            f"HID_PHYS={phys}\n"
            "HID_UNIQ=\n", encoding="utf-8")
        if create_node:
            (self.dev / name).write_text("", encoding="utf-8")
        return str(self.dev / name)


@pytest.fixture(autouse=True)
def reset_aura():
    """État module remis à zéro avant ET après chaque test."""
    def _reset():
        aura._cancel_identify_timer()
        aura.aura_invalidate_cache()
        with aura._state_lock:
            aura._settings = None
        with aura._lock:
            aura._init_done.clear()
            aura._last_push = None

    _reset()
    yield
    _reset()


@pytest.fixture()
def cfgdir(tmp_path, monkeypatch):
    """Config isolée dans ``tmp_path``."""
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "cfg" / "config.json")
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path / "cfg" / "backups")
    return tmp_path / "cfg" / "config.json"


@pytest.fixture()
def sysfs(tmp_path, monkeypatch):
    """Sysfs hidraw factice + ``/dev`` factice (aucun nœud par défaut)."""
    root = tmp_path / "sys" / "class" / "hidraw"
    dev = tmp_path / "dev"
    root.mkdir(parents=True, exist_ok=True)
    dev.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(aura, "HIDRAW_SYSFS", root)
    monkeypatch.setattr(aura, "DEV_ROOT", dev)
    return FakeSysfs(root, dev)


@pytest.fixture()
def device(monkeypatch, cfgdir, sysfs):
    """Deux interfaces HID : seule la seconde (``hidraw4``) répond EC 30."""
    rejected = sysfs.add("hidraw3", phys="usb-0000:05:00.3-4/input2")
    elected = sysfs.add("hidraw4", phys="usb-0000:05:00.3-4/input3")
    fake = FakeAura(path=elected, reject=(rejected,))
    fake.rejected = rejected
    monkeypatch.setattr(aura, "_hidraw_request", fake)
    return fake


@pytest.fixture()
def attached(monkeypatch, cfgdir, sysfs):
    """Un seul nœud, élu : transport factice prêt à enregistrer les trames."""
    node = sysfs.add("hidraw3")
    fake = FakeAura(path=node)
    monkeypatch.setattr(aura, "_hidraw_request", fake)
    # La trame d'init gen1 est déjà « envoyée » : les tests comptent les
    # trames d'état (un test dédié couvre la trame d'init).
    with aura._lock:
        aura._init_done.add(node)
    return fake


# ═══════════════════════════════════════════════════════════════
# 1. Disponibilité / absence de matériel (jamais d'exception)
# ═══════════════════════════════════════════════════════════════

def test_no_hidraw_node_is_reported_honestly(cfgdir, sysfs):
    """Sans aucun /dev/hidraw : statut honnête, aucune exception."""
    assert aura.aura_available() is False
    status = aura.aura_status(probe=True)
    assert status["available"] is False
    assert status["detected"] is False
    assert status["hidraw"] is None
    assert status["topology"] is None
    assert status["topology_source"] is None
    assert "hidraw" in status["error"]
    # La topologie n'est JAMAIS inventée.
    assert status["zones"][0]["kind"] == "board"


def test_available_true_when_node_exists(sysfs):
    sysfs.add("hidraw0", vid="00000557", pid="00002419")   # autre périphérique
    assert aura.aura_available() is True


def test_status_without_material_never_raises(cfgdir, sysfs):
    """Config seule, aucun candidat : tout répond sans lever."""
    detect = aura.aura_detect(force=True)
    assert detect["detected"] is False
    assert detect["candidates"] == []
    result = aura.aura_apply_state(aura.aura_get_settings(), force=True)
    assert result["ok"] is False
    assert "aucun contrôleur Aura" in result["errors"][0]
    assert result["acknowledged"] is False
    # Sans changement, aucune trame n'est calculée : c'est « unchanged »,
    # jamais un faux « ok » d'écriture.
    same = aura.aura_apply_state(aura.aura_get_settings())
    assert same["unchanged"] is True
    assert same["written"] == 0


# ═══════════════════════════════════════════════════════════════
# 2. Énumération sysfs
# ═══════════════════════════════════════════════════════════════

def test_candidates_filter_on_hid_id(sysfs):
    sysfs.add("hidraw0", vid="00000B05", pid="000019AF")     # autre Aura
    sysfs.add("hidraw1", vid="00000557", pid="00002419")     # autre marque
    node = sysfs.add("hidraw2", phys="usb-0000:05:00.3-4/input2")
    entries = aura.aura_candidates()
    assert [e["node"] for e in entries] == [node]
    assert entries[0]["hid_id"] == "0003:00000B05:000018F3"
    assert entries[0]["interface"] == "input2"
    assert entries[0]["name"] == "ASUS AURA LED Controller"


def test_candidates_without_sysfs_is_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(aura, "HIDRAW_SYSFS", tmp_path / "absent")
    monkeypatch.setattr(aura, "DEV_ROOT", tmp_path / "dev")
    assert aura.aura_candidates() == []


def test_candidates_tolerates_broken_uevent(sysfs):
    sysfs.add("hidraw9", vid="00000B05", pid="000018F3")
    (sysfs.root / "hidraw9" / "device" / "uevent").write_text("n'importe quoi\n")
    assert aura.aura_candidates() == []


# ═══════════════════════════════════════════════════════════════
# 3. Décodage de la table de configuration (EC 30)
# ═══════════════════════════════════════════════════════════════

def test_decode_config_offsets_6_31_33():
    decoded = aura.aura_decode_config(make_config_reply(1, 10, 2))
    assert decoded["ok"] is True
    assert decoded["argb_channels"] == 1      # reply[6]
    assert decoded["mainboard_leds"] == 10    # reply[31]
    assert decoded["rgb12v_headers"] == 2     # reply[33]
    assert decoded["onboard_leds"] == 8       # 10 − 2 (LED soudées)
    assert decoded["topology"] == {
        "argb_channels": 1, "onboard_leds": 8,
        "rgb12v_headers": 2, "mainboard_leds": 10,
    }
    assert decoded["table_hex"].startswith("1011")   # table[0..] en hex
    assert len(decoded["table"]) == 60


def test_decode_config_ignores_absurd_header_count():
    """headers > total → headers ignorés (règle OpenRGB)."""
    decoded = aura.aura_decode_config(make_config_reply(3, 2, 4))
    assert decoded["ok"] is True
    assert decoded["rgb12v_headers"] == 0
    assert decoded["onboard_leds"] == 2
    assert decoded["argb_channels"] == 3


def test_decode_config_rejects_malformed_channel_count():
    decoded = aura.aura_decode_config(make_config_reply(9, 10, 2))
    assert decoded["ok"] is False
    assert decoded["topology"] is None
    assert "malformée" in decoded["error"]


def test_decode_config_rejects_wrong_reply_id():
    decoded = aura.aura_decode_config(make_config_reply(1, 10, 2, reply_id=0x99))
    assert decoded["ok"] is False
    assert "0x99" in decoded["error"]
    assert decoded["table_hex"] == ""


def test_decode_config_rejects_short_reply():
    for reply in (b"", b"\xec\x30\x00", b"\xec\x30" + b"\x00" * 30):
        decoded = aura.aura_decode_config(reply)
        assert decoded["ok"] is False
        assert "trop courte" in decoded["error"]


def test_decode_firmware():
    assert aura.aura_decode_firmware(make_firmware_reply("AULA3-6K75-0109")) \
        == "AULA3-6K75-0109"
    assert aura.aura_decode_firmware(make_firmware_reply("")) is None
    assert aura.aura_decode_firmware(b"") is None
    assert aura.aura_decode_firmware(make_config_reply()) is None


# ═══════════════════════════════════════════════════════════════
# 4. Encodage des trames (65 octets, report id 0xEC)
# ═══════════════════════════════════════════════════════════════

def test_query_frames():
    cfg = aura.aura_config_frame()
    fw = aura.aura_firmware_frame()
    for frame, opcode in ((cfg, 0xB0), (fw, 0x82)):
        assert len(frame) == 65
        assert frame[0] == 0xEC
        assert frame[1] == opcode
        assert frame[2:] == b"\x00" * 63


def test_effect_frame_offsets():
    frame = aura.aura_effect_frame(1, aura.MODE_IDS["static"])
    assert len(frame) == 65
    assert frame[0] == 0xEC          # report id
    assert frame[1] == 0x35          # opcode mode
    assert frame[2] == 1             # canal d'effet
    assert frame[3] == 0x00
    assert frame[4] == 0x00          # drapeau « hors tension »
    assert frame[5] == 0x01          # mode static
    assert frame[6:] == b"\x00" * 59


def test_effect_frame_shutdown_flag_and_direct_unused():
    frame = aura.aura_effect_frame(0, aura.MODE_IDS["cycle"], shutdown=1)
    assert frame[4] == 0x01
    assert frame[5] == 0x04
    # Le mode direct existe dans le protocole mais n'est pas exposé : on
    # reste en mode effet (aucune boucle, aucun flux par LED).
    assert "direct" not in aura.AURA_MODES
    assert aura.MODE_ID_DIRECT == 0xFF


def test_color_frame_mask_and_rgb():
    frame = aura.aura_color_frame({0: [17, 34, 51], 9: [255, 0, 128]})
    assert len(frame) == 65
    assert frame[0] == 0xEC
    assert frame[1] == 0x36
    mask = (frame[2] << 8) | frame[3]
    assert mask == (1 << 0) | (1 << 9)
    assert frame[4] == 0x00
    assert list(frame[5:8]) == [17, 34, 51]        # slot 0 → offset 5
    assert list(frame[5 + 27:5 + 30]) == [255, 0, 128]   # slot 9
    # Les slots non renseignés restent noirs.
    assert list(frame[8:11]) == [0, 0, 0]


def test_color_frame_ignores_out_of_range_slots():
    frame = aura.aura_color_frame({16: [255, 255, 255], -1: [1, 2, 3],
                                   999: [9, 9, 9]})
    assert (frame[2] << 8) | frame[3] == 0
    assert frame[5:] == b"\x00" * 60
    assert aura.aura_color_frame({})[2:4] == b"\x00\x00"


def test_color_frame_clamps_colors():
    frame = aura.aura_color_frame({3: [999, -5, 12]})
    assert list(frame[5 + 9:5 + 12]) == [255, 0, 12]
    # Une couleur inexploitable devient noire (jamais d'exception).
    black = aura.aura_color_frame({3: ["x", None, object()]})
    assert list(black[5 + 9:5 + 12]) == [0, 0, 0]


def test_commit_and_init_frames():
    commit = aura.aura_commit_frame()
    assert commit[0] == 0xEC and commit[1] == 0x3F and commit[2] == 0x55
    init = aura.aura_init_frame()
    assert list(init[:5]) == [0xEC, 0x52, 0x53, 0x00, 0x01]
    assert init[5:] == b"\x00" * 60


# ═══════════════════════════════════════════════════════════════
# 5. Élection du bon nœud par la sonde EC B0
# ═══════════════════════════════════════════════════════════════

def test_election_picks_the_node_answering_ec30(device):
    """Deux interfaces HID : seule celle qui répond EC 30 est élue."""
    detect = aura.aura_detect(force=True)
    assert detect["detected"] is True
    assert detect["elected"] == device.path
    assert detect["source"] == "probe"
    assert detect["topology"]["argb_channels"] == 1
    assert detect["topology"]["onboard_leds"] == 8
    assert detect["topology"]["rgb12v_headers"] == 2
    assert detect["firmware"] == "AULA3-6K75-0109"
    # Les DEUX nœuds ont été sondés (aucune confiance au seul VID:PID).
    probed = {entry["node"]: entry for entry in detect["probed"]}
    assert set(probed) == {device.rejected, device.path}
    assert probed[device.rejected]["is_aura"] is False
    assert "écriture refusée" in probed[device.rejected]["error"]
    assert probed[device.path]["is_aura"] is True


def test_election_reports_no_answer_for_silent_controller(sysfs, monkeypatch, cfgdir):
    sysfs.add("hidraw5")
    monkeypatch.setattr(aura, "_hidraw_request", FakeAura(silent=True))
    detect = aura.aura_detect(force=True)
    assert detect["detected"] is False
    assert detect["elected"] is None
    assert "aucune réponse EC 30" in detect["error"]


def test_detection_is_cached(device):
    first = aura.aura_detect()
    calls_after_first = len(device.calls)
    second = aura.aura_detect()
    assert second["elected"] == first["elected"]
    assert len(device.calls) == calls_after_first    # aucun I/O en plus
    aura.aura_detect(force=True)
    assert len(device.calls) > calls_after_first


def test_config_hidraw_override_wins(sysfs, monkeypatch, cfgdir):
    sysfs.add("hidraw3")
    monkeypatch.setattr(aura, "_hidraw_request", FakeAura(silent=True))
    section = config.normalize_aura({"device": {"hidraw": "/dev/hidraw7"}})
    aura.aura_update_settings(section=section, push=False)
    detect = aura.aura_detect(force=True)
    assert detect["elected"] == "/dev/hidraw7"
    assert detect["source"] == "config"
    assert "imposé par la config" in detect["error"]


def test_detection_adopts_topology_and_firmware_into_memory(device):
    aura.aura_detect(force=True)
    settings = aura.aura_get_settings()
    assert settings["firmware"] == "AULA3-6K75-0109"
    assert settings["topology"]["onboard_leds"] == 8


def test_probe_report_is_read_only(cfgdir, sysfs, monkeypatch):
    """aura_probe() n'émet que EC B0 / EC 82 — aucun opcode d'état."""
    node = sysfs.add("hidraw3")
    fake = FakeAura(path=node)
    monkeypatch.setattr(aura, "_hidraw_request", fake)
    report = aura.aura_probe()
    assert report["elected"] == node
    assert fake.state_frames() == []
    assert {frame[1] for _path, frame in fake.calls} <= {aura.OP_CONFIG,
                                                         aura.OP_FIRMWARE}


# ═══════════════════════════════════════════════════════════════
# 6. Zones / découpage en canaux (topologie lue)
# ═══════════════════════════════════════════════════════════════

def _section(**overrides):
    base = config.normalize_aura(config.DEFAULT_CONFIG["aura"])
    base["topology"] = config.normalize_aura_topology({
        "argb_channels": 1, "onboard_leds": 8,
        "rgb12v_headers": 2, "mainboard_leds": 10})
    for key, value in overrides.items():
        base[key] = value
    return config.normalize_aura(base)


def test_wire_zones_from_topology():
    """Canal 0 = LED soudées + headers 12 V ; canal 1 = header ARGB."""
    wire = aura._wire_zones(_section())
    assert [z["kind"] for z in wire] == ["board", "argb"]
    board, argb = wire
    assert board["slots"] == 10 and board["slot_start"] == 0
    assert board["effect_channel"] == 0
    assert argb["slots"] == 1 and argb["slot_start"] == 10
    assert argb["effect_channel"] == 1


def test_wire_zones_ar32_numbering():
    """Firmware AULA3-AR32… : ARGB i = canal i, carte = canal argb."""
    section = _section(firmware="AULA3-AR32-0309")
    section["topology"] = config.normalize_aura_topology({
        "argb_channels": 3, "onboard_leds": 2, "rgb12v_headers": 0,
        "mainboard_leds": 2})
    wire = aura._wire_zones(config.normalize_aura(section))
    assert [z["effect_channel"] for z in wire] == [3, 0, 1, 2]


def test_wire_zones_without_topology_is_degraded_not_invented():
    section = config.normalize_aura(config.DEFAULT_CONFIG["aura"])
    assert section["topology"] is None
    wire = aura._wire_zones(section)
    assert [z["slots"] for z in wire] == [1, 1]
    assert [z["effect_channel"] for z in wire] == [0, 1]


def test_aura_zones_exposes_material_address_and_12v_note():
    zones = aura.aura_zones(_section())
    assert zones[0]["address"] == "Aura 0b05:18f3 · canal 0"
    assert zones[0]["includes_12v_headers"] == 2
    assert zones[0]["onboard_leds"] == 8
    assert zones[1]["address"] == "Aura 0b05:18f3 · canal 1"
    assert zones[1]["includes_12v_headers"] == 0


# ═══════════════════════════════════════════════════════════════
# 7. Trames d'état par mode (effet global vs static par canal)
# ═══════════════════════════════════════════════════════════════

def test_static_mode_targets_each_channel_and_one_color_frame():
    section = _section(mode="static")
    section["zones"][0]["on"] = True
    section["zones"][0]["color"] = [255, 0, 0]
    section["zones"][1]["on"] = False
    frames = aura._state_frames(config.normalize_aura(section))
    assert [f[1] for f in frames] == [0x35, 0x35, 0x36]
    assert frames[0][2] == 0 and frames[0][5] == 0x01    # canal 0 en static
    assert frames[1][2] == 1 and frames[1][5] == 0x00    # canal 1 éteint
    mask = (frames[2][2] << 8) | frames[2][3]
    assert mask == 0x3FF                                 # slots 0..9 (canal 0)
    assert list(frames[2][5:8]) == [255, 0, 0]


def test_static_mode_per_zone_color():
    section = _section(mode="static")
    section["zones"][0]["on"] = True
    section["zones"][0]["color"] = [10, 20, 30]
    section["zones"][1]["on"] = True
    section["zones"][1]["color"] = [40, 50, 60]
    frames = aura._state_frames(config.normalize_aura(section))
    assert [f[1] for f in frames] == [0x35, 0x35, 0x36]
    color = frames[2]
    mask = (color[2] << 8) | color[3]
    assert mask == (1 << 11) - 1                        # slots 0..10
    assert list(color[5:8]) == [10, 20, 30]             # slot 0 (carte)
    assert list(color[5 + 30:5 + 33]) == [40, 50, 60]   # slot 10 (ARGB 1)


def test_off_mode_extinguishes_every_channel():
    frames = aura._state_frames(_section(mode="off"))
    assert [f[1] for f in frames] == [0x35, 0x35]
    assert [f[2] for f in frames] == [0, 1]
    assert [f[5] for f in frames] == [0x00, 0x00]


def test_dynamic_mode_is_global():
    """Un mode dynamique s'applique à TOUS les canaux (limite du protocole)."""
    section = _section(mode="rainbow")
    section["zones"][1]["on"] = False      # ignoré : le mode est global
    frames = aura._state_frames(config.normalize_aura(section))
    assert [f[1] for f in frames] == [0x35, 0x35]
    assert [f[5] for f in frames] == [0x05, 0x05]
    # « rainbow » ne prend pas de couleur : aucune trame EC 36.
    assert all(f[1] != 0x36 for f in frames)


def test_breathing_sends_the_global_color():
    section = _section(mode="breathing")
    section["color"] = [1, 2, 3]
    frames = aura._state_frames(config.normalize_aura(section))
    assert [f[1] for f in frames] == [0x35, 0x35, 0x36]
    mask = (frames[2][2] << 8) | frames[2][3]
    assert mask == (1 << 11) - 1
    assert list(frames[2][5:8]) == [1, 2, 3]


def test_commit_appends_shutdown_pair_and_commit_frame():
    frames = aura._state_frames(_section(mode="static"), commit=True)
    assert frames[-1][1] == 0x3F and frames[-1][2] == 0x55
    assert frames[-3][1] == 0x35 and frames[-3][4] == 0x01   # drapeau shutdown
    assert frames[-2][1] == 0x36 and frames[-2][4] == 0x01
    # Par défaut : AUCUN commit (la flash du contrôleur n'est pas usée).
    assert all(f[1] != 0x3F for f in aura._state_frames(_section()))


# ═══════════════════════════════════════════════════════════════
# 8. Transport réel (_hidraw_request) sur une socket factice
# ═══════════════════════════════════════════════════════════════

def test_hidraw_request_writes_65_bytes_and_reads_reply(monkeypatch):
    left, right = socket.socketpair()
    fd = left.detach()
    monkeypatch.setattr(aura, "_open_fd", lambda path: fd)
    reply = make_config_reply(1, 10, 2)
    received = {}

    def responder():
        received["frame"] = right.recv(aura.PACKET_LEN)
        right.sendall(reply)

    thread = threading.Thread(target=responder, daemon=True)
    thread.start()
    try:
        result = aura._hidraw_request("/dev/hidraw9", aura.aura_config_frame(),
                                      expect_reply=True, timeout=1.0)
        thread.join(2.0)
    finally:
        right.close()
    assert result["ok"] is True
    assert result["reply"] == reply
    assert received["frame"] == aura.aura_config_frame()


def test_hidraw_request_without_reply_times_out(monkeypatch):
    left, right = socket.socketpair()
    fd = left.detach()
    monkeypatch.setattr(aura, "_open_fd", lambda path: fd)
    try:
        result = aura._hidraw_request("/dev/hidraw9", aura.aura_config_frame(),
                                      expect_reply=True, timeout=0.05)
    finally:
        right.close()
    assert result["ok"] is False
    assert "aucune réponse" in result["error"]


def test_hidraw_request_open_errors_are_explicit(monkeypatch):
    def missing(path):
        raise FileNotFoundError(path)

    def denied(path):
        raise PermissionError("EPERM")

    monkeypatch.setattr(aura, "_open_fd", missing)
    assert "introuvable" in aura._hidraw_request(
        "/dev/hidraw9", aura.aura_config_frame())["error"]
    monkeypatch.setattr(aura, "_open_fd", denied)
    assert "permission refusée" in aura._hidraw_request(
        "/dev/hidraw9", aura.aura_config_frame())["error"]


def test_hidraw_request_follows_device_reply():
    """Sur le vrai /dev/hidraw du bac à sable : aucune exception, honnête."""
    result = aura._hidraw_request("/dev/hidraw_absent_bxrgb",
                                  aura.aura_config_frame(), expect_reply=True,
                                  timeout=0.05)
    assert result["ok"] is False
    assert result["error"]


def test_hidraw_request_rejects_wrong_frame_size():
    result = aura._hidraw_request("/dev/hidraw9", b"\xec\xb0")
    assert result["ok"] is False
    assert "65" in result["error"]


# ═══════════════════════════════════════════════════════════════
# 9. Application d'un état (diff, verrou, non-bloquant)
# ═══════════════════════════════════════════════════════════════

def test_apply_state_sends_frames_to_elected_node(attached):
    section = _section(mode="static")
    result = aura.aura_apply_state(section, force=True)
    assert result["ok"] is True
    assert result["acknowledged"] is False       # rien n'est acquitté
    assert result["written"] == len(attached.state_frames()) == 3
    assert {frame[1] for frame in attached.state_frames()} == {0x35, 0x36}
    assert attached.calls[-1][0] == attached.path


def test_apply_state_same_state_sends_nothing(attached):
    section = _section(mode="static")
    aura.aura_apply_state(section, force=True)
    before = len(attached.state_frames())
    result = aura.aura_apply_state(section)
    assert result["ok"] is True
    assert result["unchanged"] is True
    assert len(attached.state_frames()) == before


def test_apply_state_mode_change_sends_frames(attached):
    aura.aura_apply_state(_section(mode="static"), force=True)
    before = len(attached.state_frames())
    result = aura.aura_apply_state(_section(mode="rainbow"))
    assert result["unchanged"] is False
    assert len(attached.state_frames()) > before
    assert attached.state_frames()[-2][5] == 0x05      # rainbow sur canal 0


def test_apply_state_stops_at_first_write_error(sysfs, monkeypatch, cfgdir):
    node = sysfs.add("hidraw3")
    fake = FakeAura(path=node)
    original = fake.__call__

    def failing(path, frame, expect_reply=False, timeout=0.4):
        if frame[1] == aura.OP_COLOR:
            return {"ok": False, "reply": b"",
                    "error": "écriture refusée sur " + node + " : EIO"}
        return original(path, frame, expect_reply, timeout)

    monkeypatch.setattr(aura, "_hidraw_request", failing)
    result = aura.aura_apply_state(_section(mode="static"), force=True)
    assert result["ok"] is False
    assert result["written"] == 2                 # s'arrête avant la couleur
    assert "EIO" in result["errors"][0]


def test_apply_state_non_blocking_returns_immediately(attached, monkeypatch):
    gate = threading.Event()
    done = threading.Event()
    original = attached.__call__

    def slow(path, frame, expect_reply=False, timeout=0.4):
        gate.wait(1.0)
        result = original(path, frame, expect_reply, timeout)
        done.set()
        return result

    monkeypatch.setattr(aura, "_hidraw_request", slow)
    started = time.monotonic()
    result = aura.aura_apply_state(_section(mode="off"), non_blocking=True,
                                   force=True)
    elapsed = time.monotonic() - started
    gate.set()
    assert elapsed < 0.5
    assert result["async"] is True
    assert result["ok"] is True and result["written"] == 0
    # On attend la fin du thread daemon : sinon il polluerait le cache de
    # détection du test suivant (course hors production).
    assert done.wait(2.0) is True
    assert len(attached.state_frames()) == 2


def test_apply_state_commit_sends_nvram_frame(attached):
    result = aura.aura_apply_state(_section(mode="static"), force=True,
                                   commit=True)
    assert result["ok"] is True
    assert attached.state_frames()[-1][1] == 0x3F
    assert 0x3F in [frame[1] for frame in attached.state_frames()]


def test_gen1_init_frame_sent_once(sysfs, monkeypatch, cfgdir):
    node = sysfs.add("hidraw3")
    fake = FakeAura(path=node)
    monkeypatch.setattr(aura, "_hidraw_request", fake)
    aura.aura_apply_state(_section(mode="static"), force=True)
    inits = [f for f in fake.frames if f[1] == 0x52]
    assert len(inits) == 1
    assert list(inits[0][:5]) == [0xEC, 0x52, 0x53, 0x00, 0x01]
    aura.aura_apply_state(_section(mode="off"), force=True)
    assert len([f for f in fake.frames if f[1] == 0x52]) == 1


def test_update_settings_pushes_only_the_patch(attached):
    aura.aura_apply_state(_section(mode="static"), force=True)
    before = len(attached.state_frames())
    result = aura.aura_update_settings(section={"mode": "cycle"})
    assert result["settings"]["mode"] == "cycle"
    assert result["push"]["ok"] is True
    assert result["push"]["unchanged"] is False
    assert len(attached.state_frames()) > before


def test_update_settings_speed_only_is_unchanged_on_the_wire(attached):
    aura.aura_apply_state(_section(mode="static"), force=True)
    before = len(attached.state_frames())
    result = aura.aura_update_settings(section={"speed": 90})
    assert result["settings"]["speed"] == 90
    # Ni vitesse ni luminosité n'existent dans le protocole d'effet : rien
    # n'est écrit, et on le dit (unchanged) au lieu d'inventer un envoi.
    assert result["push"]["unchanged"] is True
    assert len(attached.state_frames()) == before


# ═══════════════════════════════════════════════════════════════
# 10. Test d'identification d'une zone
# ═══════════════════════════════════════════════════════════════

def test_identify_turns_zone_red_then_restores_reference(attached):
    aura.aura_update_settings(section=_section(mode="off"), push=False)
    result = aura.aura_identify(0, seconds=0.05)
    assert result["ok"] is True
    assert result["zone_id"] == 0
    assert result["written"] == 2
    frames = attached.state_frames()
    assert frames[0][1] == 0x35 and frames[0][5] == 0x01   # static
    assert frames[1][1] == 0x36
    assert list(frames[1][5:8]) == [255, 0, 0]             # rouge
    mask = (frames[1][2] << 8) | frames[1][3]
    assert mask == 0x3FF                                   # zone carte seule

    # Après le délai, la référence (config.json) est ré-appliquée.
    reference_frames = aura._state_frames(
        config.normalize_aura(config.load().get("aura")))
    expected = [frame[1] for frame in reference_frames]
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        tail = [frame[1] for frame in attached.state_frames()[2:]]
        if tail[:len(expected)] == expected:
            break
        time.sleep(0.02)
    tail = [frame[1] for frame in attached.state_frames()[2:]]
    assert tail[:len(expected)] == expected


def test_identify_unknown_zone_is_refused(attached):
    result = aura.aura_identify(7)
    assert result["ok"] is False
    assert "inconnue" in result["error"]
    assert attached.state_frames() == []


def test_identify_invalid_zone_id(attached):
    assert aura.aura_identify("pas un numéro")["ok"] is False


def test_identify_without_hardware(cfgdir, sysfs):
    result = aura.aura_identify(0)
    assert result["ok"] is False
    assert result["zone_id"] == 0
    assert "aucun contrôleur Aura" in result["error"]


# ═══════════════════════════════════════════════════════════════
# 11. Normalisation de la config (section `aura`)
# ═══════════════════════════════════════════════════════════════

def test_default_aura_section_is_honest():
    section = config.normalize_aura(config.DEFAULT_CONFIG["aura"])
    assert section["mode"] == "static"
    assert section["commit_nvram"] is False
    assert section["topology"] is None            # jamais promise
    assert section["firmware"] is None
    assert section["device"] == {"vid": "0b05", "pid": "18f3", "hidraw": None}
    assert [z["id"] for z in section["zones"]] == [0, 1]
    assert section["zones"][0]["kind"] == "board"
    assert section["zones"][1]["kind"] == "argb"


def test_normalize_aura_bounds_and_defaults():
    section = config.normalize_aura({
        "mode": "stroboscope",
        "color": [999, -3, "x"],
        "speed": 500,
        "brightness": "beaucoup",
        "commit_nvram": "oui",
        "board": "   ",
        "firmware": 42,
        "device": {"vid": "0b05", "pid": "18f3", "hidraw": "pas un chemin"},
        "zones": [{"id": 0, "on": "vrai", "color": [1, 2, 3]},
                  {"id": 1, "kind": "board", "on": True, "leds": 9999}],
    })
    assert section["mode"] == "static"
    assert section["color"] == [0, 0, 0]          # couleur inexploitable
    assert config.normalize_aura({"color": [999, -3, 12]})["color"] == [255, 0, 12]
    assert section["speed"] == 100
    assert section["brightness"] == 100
    assert section["commit_nvram"] is True
    assert section["board"] == "ASUS TUF Gaming X570-PLUS"
    assert section["firmware"] is None
    assert section["device"]["hidraw"] is None
    assert section["zones"][0]["on"] is True
    assert section["zones"][0]["color"] == [1, 2, 3]
    # L'id 1 est TOUJOURS un header ARGB (kind imposé par l'id).
    assert section["zones"][1]["kind"] == "argb"
    assert section["zones"][1]["leds"] == 500


def test_normalize_aura_creates_arGB_zones_from_topology():
    section = config.normalize_aura({
        "topology": {"argb_channels": 3, "onboard_leds": 2,
                     "rgb12v_headers": 0, "mainboard_leds": 2},
        "zones": [{"id": 0, "on": True}],
    })
    assert [z["id"] for z in section["zones"]] == [0, 1, 2, 3]
    assert section["topology"]["argb_channels"] == 3


def test_normalize_aura_topology_guards():
    assert config.normalize_aura_topology(None) is None
    assert config.normalize_aura_topology({}) is None
    assert config.normalize_aura_topology({"argb_channels": 9}) is None
    assert config.normalize_aura_topology({"argb_channels": "x"}) is None
    topo = config.normalize_aura_topology({
        "argb_channels": 1, "onboard_leds": 2,
        "rgb12v_headers": 4, "mainboard_leds": 2})
    assert topo["rgb12v_headers"] == 0        # headers > total → ignorés
    assert topo["onboard_leds"] == 2


def test_config_load_normalizes_aura_section(cfgdir):
    cfgdir.parent.mkdir(parents=True, exist_ok=True)
    cfgdir.write_text(json.dumps({
        "version": 4,
        "aura": {"mode": "n'importe quoi",
                 "zones": "pas une liste",
                 "topology": {"argb_channels": 99},
                 "speed": "vite"},
    }), encoding="utf-8")
    loaded = config.load()
    assert loaded["aura"]["mode"] == "static"
    assert loaded["aura"]["speed"] == 50
    assert loaded["aura"]["topology"] is None
    assert isinstance(loaded["aura"]["zones"], list)


def test_save_aura_roundtrip(cfgdir):
    section = config.normalize_aura({"mode": "breathing", "speed": 70})
    config.save_aura(section)
    reloaded = config.load()["aura"]
    assert reloaded["mode"] == "breathing"
    assert reloaded["speed"] == 70


# ═══════════════════════════════════════════════════════════════
# 12. Intégration Save / Cancel
# ═══════════════════════════════════════════════════════════════

@pytest.fixture()
def bx(monkeypatch, cfgdir):
    """Environnement isolé : config + SMBus sans stick (miroir test_codi6)."""
    smbus = server.smbus
    smbus.cleanup()
    smbus._save_timer = None
    smbus._sticks = []
    smbus._bus_map = {}
    return smbus


def test_reference_payload_exposes_aura(bx):
    payload = server._reference_payload(config.load())
    assert "aura" in payload
    assert payload["aura"]["mode"] == "static"
    assert payload["aura"]["zones"][0]["kind"] == "board"
    assert payload["aura"]["commit_nvram"] is False


def test_save_current_freezes_aura(bx):
    aura.aura_update_settings(
        section={"mode": "breathing", "speed": 20}, push=False)
    reference = bx.save_current()
    assert reference["aura"]["mode"] == "breathing"
    assert reference["aura"]["speed"] == 20
    on_disk = config.load()["aura"]
    assert on_disk["mode"] == "breathing"


def test_save_current_does_not_commit_nvram_by_default(monkeypatch, bx):
    commits = []
    monkeypatch.setattr(server, "aura_apply_state",
                        lambda section, **kwargs: commits.append(kwargs))
    bx.save_current()
    assert commits == []


def test_save_current_commits_nvram_when_explicitly_asked(monkeypatch, bx):
    commits = []
    monkeypatch.setattr(server, "aura_apply_state",
                        lambda section, **kwargs: commits.append(kwargs))
    aura.aura_update_settings(section={"commit_nvram": True}, push=False)
    bx.save_current()
    assert len(commits) == 1
    assert commits[0]["commit"] is True
    assert commits[0]["non_blocking"] is True


def test_restore_reference_applies_aura_non_blocking(monkeypatch, bx):
    calls = []
    monkeypatch.setattr(server, "aura_apply_state",
                        lambda section, non_blocking=False, force=False,
                               commit=False: calls.append((section, non_blocking)))
    ref = bx.restore_reference()
    assert calls and calls[0][1] is True
    assert calls[0][0] == ref["aura"]


def test_restore_reference_never_raises_without_hardware(bx):
    ref = bx.restore_reference()
    assert ref["aura"]["zones"][0]["kind"] == "board"


# ═══════════════════════════════════════════════════════════════
# 13. Démarrage non bloquant (contrainte CI : /api/status ≤ 15 s)
# ═══════════════════════════════════════════════════════════════

def test_lifespan_does_not_wait_for_aura(monkeypatch, cfgdir):
    def slow_detect(*args, **kwargs):
        time.sleep(3.0)
        return {"detected": False, "elected": None, "error": "lent",
                "available": False, "candidates": [], "probed": [],
                "source": None, "firmware": None, "topology": None}

    monkeypatch.setattr(server, "aura_detect", slow_detect)
    started = time.monotonic()
    with TestClient(server.app) as client:
        assert client.get("/api/status").json()["status"] == "running"
    assert time.monotonic() - started < 1.5


def test_lifespan_aligns_memory_state_without_io(cfgdir, monkeypatch):
    config.save_aura(config.normalize_aura({"mode": "cycle", "speed": 33}))
    monkeypatch.setattr(server, "aura_detect",
                        lambda *a, **k: {"detected": False, "elected": None,
                                         "error": "absent", "available": False,
                                         "candidates": [], "probed": [],
                                         "source": None, "firmware": None,
                                         "topology": None})
    with TestClient(server.app) as client:
        body = client.get("/api/aura/settings").json()
    assert body["mode"] == "cycle"
    assert body["speed"] == 33


def test_resume_worker_reapplies_reference_without_hardware(cfgdir, sysfs):
    """La reprise au démarrage ne lève jamais, même sans contrôleur."""
    server._aura_resume_worker()          # sonde + application : échec honnête
    assert aura.aura_get_settings()["mode"] == "static"


# ═══════════════════════════════════════════════════════════════
# 14. Routes HTTP
# ═══════════════════════════════════════════════════════════════

def test_route_status_answers_fast_without_device(cfgdir, sysfs):
    started = time.monotonic()
    with TestClient(server.app) as client:
        response = client.get("/api/aura/status")
    assert response.status_code == 200
    assert time.monotonic() - started < 1.5
    body = response.json()
    assert body["detected"] is False
    assert body["available"] is False
    assert body["topology"] is None
    assert body["limits"] == {"dynamic_modes_are_global": True,
                             "no_readback": True}
    assert body["zones"][0]["address"] == "Aura 0b05:18f3 · canal 0"


def test_route_settings_returns_memory_state(cfgdir, sysfs):
    with TestClient(server.app) as client:
        body = client.get("/api/aura/settings").json()
    assert body["mode"] == "static"
    assert body["commit_nvram"] is False
    assert [z["id"] for z in body["zones"]] == [0, 1]


def test_route_apply_patches_memory_without_device(cfgdir, sysfs):
    with TestClient(server.app) as client:
        response = client.post("/api/aura/apply", json={
            "mode": "breathing",
            "speed": 12,
            "zones": [{"id": 0, "on": False, "color": [0, 0, 255]}],
        })
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["settings"]["mode"] == "breathing"
    assert body["settings"]["speed"] == 12
    assert body["settings"]["zones"][0]["on"] is False
    assert body["settings"]["zones"][0]["color"] == [0, 0, 255]
    # Contrôleur absent : échec explicite, jamais un faux « ok ».
    assert body["push"]["ok"] is False
    assert "aucun contrôleur Aura" in body["push"]["errors"][0]
    assert body["push"]["acknowledged"] is False


def test_route_apply_sends_frames_when_controller_present(attached):
    before = len(attached.state_frames())
    with TestClient(server.app) as client:
        response = client.post("/api/aura/apply", json={"mode": "off"})
    assert response.status_code == 200
    body = response.json()
    assert body["settings"]["mode"] == "off"
    assert body["push"]["ok"] is True
    assert body["push"]["acknowledged"] is False
    assert body["push"]["hidraw"] == attached.path
    assert body["push"]["written"] >= 1
    assert len(attached.state_frames()) > before


def test_route_identify_requires_zone_id(cfgdir, sysfs):
    with TestClient(server.app) as client:
        response = client.post("/api/aura/identify", json={})
    assert response.status_code == 400


def test_route_identify_unknown_zone_is_400(attached):
    with TestClient(server.app) as client:
        response = client.post("/api/aura/identify", json={"zone_id": 5})
    assert response.status_code == 400
    assert "inconnue" in response.json()["detail"]


def test_route_identify_without_hardware_is_honest(cfgdir, sysfs):
    with TestClient(server.app) as client:
        response = client.post("/api/aura/identify", json={"zone_id": 0})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert "aucun contrôleur Aura" in body["error"]


def test_route_identify_ok_with_controller(attached):
    with TestClient(server.app) as client:
        response = client.post("/api/aura/identify", json={"zone_id": 1})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["zone_id"] == 1
    assert body["seconds"] == aura.IDENTIFY_SECONDS
    aura._cancel_identify_timer()


def test_route_zones(cfgdir, sysfs):
    with TestClient(server.app) as client:
        body = client.get("/api/aura/zones").json()
    assert [z["zone_id"] for z in body["zones"]] == [0, 1]
    assert body["zones"][0]["address"].startswith("Aura 0b05:18f3")


# ═══════════════════════════════════════════════════════════════
# 15. Sonde CLI tools/aura_probe.py (lecture seule)
# ═══════════════════════════════════════════════════════════════

def _load_probe_module():
    path = Path(__file__).resolve().parent.parent / "tools" / "aura_probe.py"
    spec = importlib.util.spec_from_file_location("aura_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, path


def test_probe_script_has_no_state_write_opcode():
    """Le script ne contient AUCUN opcode d'état (35/36/3F/40)."""
    _module, path = _load_probe_module()
    source = path.read_text(encoding="utf-8")
    for forbidden in ("0x35", "0x36", "0x3F", "0x3f", "0x40",
                      "OP_EFFECT", "OP_COLOR", "OP_COMMIT", "OP_DIRECT"):
        assert forbidden not in source, f"opcode d'état dans la sonde : {forbidden}"
    assert "LECTURE SEULE" in source


def test_probe_frames_match_the_module():
    probe, _path = _load_probe_module()
    assert probe.query_frame(probe.OP_CONFIG) == aura.aura_config_frame()
    assert probe.query_frame(probe.OP_FIRMWARE) == aura.aura_firmware_frame()
    assert probe.REPORT_ID == aura.REPORT_ID
    assert probe.PACKET_LEN == aura.PACKET_LEN
    assert probe.AURA_VID == aura.AURA_VID
    assert probe.AURA_PID == aura.AURA_PID


def test_probe_decode_matches_the_module():
    probe, _path = _load_probe_module()
    for reply in (make_config_reply(1, 10, 2),
                  make_config_reply(3, 2, 4),
                  make_config_reply(9, 10, 2),
                  make_config_reply(1, 10, 2, reply_id=0x99),
                  b"\xec\x30"):
        module_result = aura.aura_decode_config(reply)
        probe_result = probe.decode_config(reply)
        assert probe_result["ok"] == module_result["ok"]
        assert probe_result["table_hex"] == module_result["table_hex"]
        if module_result["ok"]:
            assert probe_result["argb_channels"] == module_result["argb_channels"]
            assert probe_result["onboard_leds"] == module_result["onboard_leds"]
            assert probe_result["rgb12v_headers"] == module_result["rgb12v_headers"]
    assert probe.decode_firmware(make_firmware_reply("AULA3-6K75-0109")) \
        == aura.aura_decode_firmware(make_firmware_reply("AULA3-6K75-0109"))


def test_probe_enumerates_and_reports(tmp_path, monkeypatch):
    probe, _path = _load_probe_module()
    root = tmp_path / "sys"
    dev = tmp_path / "dev"
    (root / "hidraw3" / "device").mkdir(parents=True)
    (root / "hidraw4" / "device").mkdir(parents=True)
    dev.mkdir(parents=True)
    for name, phys in (("hidraw3", "usb-x/input2"), ("hidraw4", "usb-x/input3")):
        (root / name / "device" / "uevent").write_text(
            f"HID_ID=0003:00000B05:000018F3\nHID_NAME=ASUS AURA LED Controller\n"
            f"HID_PHYS={phys}\n", encoding="utf-8")
    (root / "hidraw0" / "device").mkdir(parents=True)
    (root / "hidraw0" / "device" / "uevent").write_text(
        "HID_ID=0003:00000557:00002419\nHID_NAME=Autre périphérique\n",
        encoding="utf-8")

    sent = []
    node_ok = str(dev / "hidraw4")

    def fake_request(node, frame, timeout):
        sent.append((node, frame))
        if node == str(dev / "hidraw3"):
            return {"ok": False, "reply": b"", "error": "écriture refusée : EIO"}
        if node != node_ok:
            return {"ok": False, "reply": b"", "error": "absent"}
        if frame[1] == probe.OP_CONFIG:
            return {"ok": True, "reply": make_config_reply(1, 10, 2),
                    "error": None}
        return {"ok": True, "reply": make_firmware_reply("AULA3-6K75-0109"),
                "error": None}

    monkeypatch.setattr(probe, "request", fake_request)
    report = probe.build_report(root, dev, 0.4)
    assert [entry["node"] for entry in report["nodes"]] == [
        str(dev / "hidraw0"), str(dev / "hidraw3"), str(dev / "hidraw4")]
    assert report["candidates"] == [str(dev / "hidraw3"), str(dev / "hidraw4")]
    assert report["elected"] == str(dev / "hidraw4")
    assert report["topology"] == {"argb_channels": 1, "onboard_leds": 8,
                                  "rgb12v_headers": 2, "mainboard_leds": 10}
    assert report["firmware"] == "AULA3-6K75-0109"
    assert report["table_hex"] == aura.aura_decode_config(
        make_config_reply(1, 10, 2))["table_hex"]
    assert report["error"] is None
    # Aucune trame au-delà des deux requêtes d'identification.
    assert {frame[1] for _node, frame in sent} == {probe.OP_CONFIG,
                                                  probe.OP_FIRMWARE}

    text = probe.render(report)
    assert "LECTURE SEULE" in text
    assert "Nœud ÉLU" in text
    assert "1 canal(aux) ARGB · 8 LED soudées · 2 header(s) RGB 12V" in text
    assert "table brute" in text
    assert probe.main(["--sysfs", str(root), "--dev", str(dev),
                       "--timeout", "0.05"]) in (0, 1)


def test_probe_reports_nothing_found(tmp_path, monkeypatch):
    probe, _path = _load_probe_module()
    sent = []
    monkeypatch.setattr(probe, "request",
                        lambda node, frame, timeout: sent.append(node) or
                        {"ok": False, "reply": b"", "error": "absent"})
    report = probe.build_report(tmp_path / "absent", tmp_path / "dev", 0.05)
    assert report["elected"] is None
    assert report["nodes"] == []
    assert "sysfs illisible" in report["error"]
    assert probe.main(["--sysfs", str(tmp_path / "absent"),
                       "--dev", str(tmp_path / "dev")]) == 1
