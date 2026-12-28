#!/usr/bin/env python3
"""Substitution liquidctl → binaire natif krakenctl (et repli).

Le conteneur de test n'a NI Kraken NI liquidctl NI krakenctl dans le PATH :
on teste donc ici le contrat de sélection du binaire et les chemins de repli
(GIF animé, code 4 « non pris en charge »), sans jamais lancer de vrai
périphérique.

  1. ``_detect_tool()`` choisit krakenctl si présent, sinon liquidctl ;
  2. ``LIQUIDCTL_CMD`` (donc ``kraken_available()``) suit ce choix ;
  3. les commandes gardent la forme attendue par krakenctl ;
  4. un GIF animé passe par liquidctl même quand le binaire natif est actif ;
  5. un code de sortie 4 (non pris en charge) déclenche le repli liquidctl ;
  6. si le binaire natif est compilé dans le dépôt, son auto-test passe.

Lancement :
    python3 -m pytest tests/ -v
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from ballistix import kraken


# ═══════════════════════════════════════════════════════════════
# 1. Sélection du binaire
# ═══════════════════════════════════════════════════════════════

def test_detect_tool_prefers_the_native_binary(monkeypatch):
    monkeypatch.setattr(kraken.shutil, "which",
                        lambda name: "/usr/local/bin/krakenctl" if name == "krakenctl" else None)
    assert kraken._detect_tool() == "krakenctl"


def test_detect_tool_falls_back_to_liquidctl(monkeypatch):
    monkeypatch.setattr(kraken.shutil, "which",
                        lambda name: "/usr/bin/liquidctl" if name == "liquidctl" else None)
    assert kraken._detect_tool() == "liquidctl"


def test_detect_tool_without_any_tool(monkeypatch):
    monkeypatch.setattr(kraken.shutil, "which", lambda name: None)
    assert kraken._detect_tool() == "liquidctl"


def test_kraken_available_follows_the_selected_binary(monkeypatch):
    """kraken_available() teste bien le binaire retenu (krakenctl ou liquidctl)."""
    seen = []

    def fake_which(name):
        seen.append(name)
        return "/usr/local/bin/krakenctl" if name == "krakenctl" else None

    monkeypatch.setattr(kraken.shutil, "which", fake_which)
    monkeypatch.setattr(kraken, "LIQUIDCTL_CMD", "krakenctl")
    assert kraken.kraken_available() is True
    assert seen == ["krakenctl"]

    monkeypatch.setattr(kraken.shutil, "which", lambda name: None)
    monkeypatch.setattr(kraken, "LIQUIDCTL_CMD", "liquidctl")
    assert kraken.kraken_available() is False


def test_native_contract_constants():
    assert kraken.NATIVE_CMD == "krakenctl"
    assert kraken.NATIVE_UNSUPPORTED_CODE == 4


# ═══════════════════════════════════════════════════════════════
# 2. Forme des commandes
# ═══════════════════════════════════════════════════════════════

def test_image_command_matches_the_nine_kraken_py_usages():
    assert kraken._image_command("krakenctl", "static", "/tmp/a.png") == [
        "krakenctl", "--match", "Kraken",
        "set", "lcd", "screen", "static", "/tmp/a.png",
    ]
    assert kraken._image_command("liquidctl", "gif", "/tmp/a.gif") == [
        "liquidctl", "--match", "Kraken",
        "set", "lcd", "screen", "gif", "/tmp/a.gif",
    ]


def test_all_commands_are_still_built_with_the_selected_binary(monkeypatch):
    """Aucun appel ne code « liquidctl » en dur pour les commandes courantes."""
    calls = []

    def fake_run(args, timeout=kraken.CMD_TIMEOUT):
        calls.append(args)
        # krakenctl voit le Kraken : pas de repli déclenché par la détection.
        stdout = ("Device #0: NZXT Kraken Z (Z53, Z63 or Z73)"
                  if args[-1] == "list" else "")
        return {"ok": True, "code": 0, "stdout": stdout, "stderr": ""}

    monkeypatch.setattr(kraken, "_run_cmd", fake_run)
    monkeypatch.setattr(kraken, "LIQUIDCTL_CMD", "krakenctl")
    monkeypatch.setattr(kraken, "_active_cmd_override", None)
    monkeypatch.setattr(kraken, "kraken_available", lambda: True)
    monkeypatch.setattr(kraken, "kraken_update_settings", lambda **kw: None)

    kraken.kraken_detect()
    kraken.kraken_status()
    kraken.kraken_initialize()
    kraken.kraken_set_lcd_mode("liquid")
    kraken.kraken_set_lcd_brightness(70)
    kraken.kraken_set_lcd_orientation(90)

    assert calls, "au moins une commande"
    for args in calls:
        assert args[0] == "krakenctl", args
    assert ["krakenctl", "--match", "Kraken", "initialize", "all"] in calls
    assert ["krakenctl", "--match", "Kraken", "set", "lcd", "screen", "liquid"] in calls
    assert ["krakenctl", "--match", "Kraken", "set", "lcd", "screen", "brightness", "70"] in calls
    assert ["krakenctl", "--match", "Kraken", "set", "lcd", "screen", "orientation", "90"] in calls
    assert ["krakenctl", "list"] in calls


# ═══════════════════════════════════════════════════════════════
# 3. Replis (GIF animé, code 4)
# ═══════════════════════════════════════════════════════════════

@pytest.fixture()
def image_file(tmp_path):
    path = tmp_path / "screen.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n")  # contenu indifférent ici
    return str(path)


def test_static_uses_the_native_binary(monkeypatch, image_file):
    calls = []

    def fake_run(args, timeout=kraken.CMD_TIMEOUT):
        calls.append(args)
        return {"ok": True, "code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(kraken, "_run_cmd", fake_run)
    monkeypatch.setattr(kraken, "LIQUIDCTL_CMD", "krakenctl")
    result = kraken.kraken_set_lcd_image(image_file)
    assert result["ok"] is True
    assert calls == [["krakenctl", "--match", "Kraken",
                      "set", "lcd", "screen", "static", image_file]]


def test_animated_gif_goes_straight_to_liquidctl(monkeypatch, image_file):
    """krakenctl ne ré-encode pas les GIF : appel direct à liquidctl."""
    calls = []

    def fake_run(args, timeout=kraken.CMD_TIMEOUT):
        calls.append(args)
        return {"ok": True, "code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(kraken, "_run_cmd", fake_run)
    monkeypatch.setattr(kraken, "LIQUIDCTL_CMD", "krakenctl")
    result = kraken.kraken_set_lcd_image(image_file, animated=True)
    assert result["ok"] is True
    assert len(calls) == 1, "un seul appel, pas d'essai préalable de krakenctl"
    assert calls[0][0] == "liquidctl"
    assert calls[0][-2:] == ["gif", image_file]


def test_animated_gif_stays_on_liquidctl_when_no_native_binary(monkeypatch, image_file):
    calls = []

    def fake_run(args, timeout=kraken.CMD_TIMEOUT):
        calls.append(args)
        return {"ok": True, "code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(kraken, "_run_cmd", fake_run)
    monkeypatch.setattr(kraken, "LIQUIDCTL_CMD", "liquidctl")
    assert kraken.kraken_set_lcd_image(image_file, animated=True)["ok"] is True
    assert calls == [["liquidctl", "--match", "Kraken",
                      "set", "lcd", "screen", "gif", image_file]]


def test_unsupported_code_four_triggers_the_liquidctl_fallback(monkeypatch, image_file):
    """Code 4 (format non décodable par krakenctl) → nouvelle tentative liquidctl."""
    calls = []

    def fake_run(args, timeout=kraken.CMD_TIMEOUT):
        calls.append(args)
        if args[0] == "krakenctl":
            return {"ok": False, "code": 4, "stdout": "",
                    "stderr": "image non prise en charge"}
        return {"ok": True, "code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(kraken, "_run_cmd", fake_run)
    monkeypatch.setattr(kraken, "LIQUIDCTL_CMD", "krakenctl")
    result = kraken.kraken_set_lcd_image(image_file)
    assert result["ok"] is True
    assert [c[0] for c in calls] == ["krakenctl", "liquidctl"]


def test_other_failures_do_not_retry(monkeypatch, image_file):
    """Seul le code 4 déclenche le repli : une erreur HID (code 3) est remontée."""
    calls = []

    def fake_run(args, timeout=kraken.CMD_TIMEOUT):
        calls.append(args)
        return {"ok": False, "code": 3, "stdout": "", "stderr": "device occupé"}

    monkeypatch.setattr(kraken, "_run_cmd", fake_run)
    monkeypatch.setattr(kraken, "LIQUIDCTL_CMD", "krakenctl")
    result = kraken.kraken_set_lcd_image(image_file)
    assert result["ok"] is False
    assert result["error"] == "device occupé"
    assert len(calls) == 1


def test_missing_image_file_never_spawns_a_command(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(kraken, "_run_cmd", lambda *a, **k: calls.append(a))
    result = kraken.kraken_set_lcd_image(str(tmp_path / "absent.png"))
    assert result["ok"] is False and "introuvable" in result["error"]
    assert calls == []


# ═══════════════════════════════════════════════════════════════
# 3 bis. Repli de détection : binaire natif muet (binaire factice)
# ═══════════════════════════════════════════════════════════════

KRAKEN_LIST = ("Device #0: NZXT Kraken Z (Z53, Z63 or Z73)"
               "\nDevice #1: ASUS Aura LED Controller")


def _detect_env(monkeypatch, fake_run, cmd="krakenctl"):
    monkeypatch.setattr(kraken, "_run_cmd", fake_run)
    monkeypatch.setattr(kraken, "LIQUIDCTL_CMD", cmd)
    monkeypatch.setattr(kraken, "_active_cmd_override", None)
    monkeypatch.setattr(kraken, "kraken_available", lambda: True)


def test_mute_native_binary_falls_back_to_liquidctl(monkeypatch):
    """krakenctl muet (code 0, sortie vide) → repli liquidctl et bascule."""
    calls = []

    def fake_run(args, timeout=kraken.CMD_TIMEOUT):
        calls.append(args)
        if args[0] == "krakenctl":
            return {"ok": True, "code": 0, "stdout": "", "stderr": ""}
        return {"ok": True, "code": 0, "stdout": KRAKEN_LIST, "stderr": ""}

    _detect_env(monkeypatch, fake_run)
    result = kraken.kraken_detect()

    assert calls == [["krakenctl", "list"], ["liquidctl", "list"]]
    assert result["available"] is True
    assert result["error"] is None, "le Kraken est vu par liquidctl"
    assert len(result["devices"]) == 2
    # La bascule vaut pour la suite de la session (statut, LCD, luminosité…).
    assert kraken._active_cmd() == "liquidctl"
    monkeypatch.setattr(kraken, "kraken_update_settings", lambda **kw: None)
    calls.clear()
    kraken.kraken_initialize()
    kraken.kraken_set_lcd_brightness(70)
    assert [c[0] for c in calls] == ["liquidctl", "liquidctl"]


def test_native_binary_failure_also_triggers_the_fallback(monkeypatch):
    """Une erreur (code != 0) du binaire natif déclenche aussi le repli."""
    calls = []

    def fake_run(args, timeout=kraken.CMD_TIMEOUT):
        calls.append(args)
        if args[0] == "krakenctl":
            return {"ok": False, "code": 3, "stdout": "",
                    "stderr": "device occupé"}
        return {"ok": True, "code": 0, "stdout": KRAKEN_LIST, "stderr": ""}

    _detect_env(monkeypatch, fake_run)
    result = kraken.kraken_detect()
    assert result["error"] is None
    assert kraken._active_cmd() == "liquidctl"


def test_no_switch_when_liquidctl_sees_no_kraken(monkeypatch):
    """liquidctl voit un device non-NZXT : pas de bascule, message habituel."""
    def fake_run(args, timeout=kraken.CMD_TIMEOUT):
        if args[0] == "krakenctl":
            return {"ok": True, "code": 0, "stdout": "", "stderr": ""}
        return {"ok": True, "code": 0,
                "stdout": "Device #1: ASUS Aura LED Controller", "stderr": ""}

    _detect_env(monkeypatch, fake_run)
    result = kraken.kraken_detect()
    assert result["devices"] == ["Device #1: ASUS Aura LED Controller"]
    assert result["error"] == "Aucun périphérique NZXT détecté"
    assert kraken._active_cmd() == "krakenctl", "rien à basculer ici"


def test_detection_explains_the_silent_failure(monkeypatch):
    """Les deux outils muets : l'erreur dit « sortie vide », pas « pas de device »."""
    def fake_run(args, timeout=kraken.CMD_TIMEOUT):
        if args[0] == "krakenctl":
            return {"ok": True, "code": 0, "stdout": "", "stderr": ""}
        return {"ok": False, "code": -1, "stdout": "",
                "stderr": "liquidctl introuvable dans le PATH"}

    _detect_env(monkeypatch, fake_run)
    result = kraken.kraken_detect()
    assert result["available"] is True
    assert result["devices"] == []
    assert "sortie vide" in result["error"]
    assert "liquidctl introuvable dans le PATH" in result["error"]


def test_liquidctl_is_never_retried_against_itself(monkeypatch):
    calls = []

    def fake_run(args, timeout=kraken.CMD_TIMEOUT):
        calls.append(args)
        return {"ok": True, "code": 0, "stdout": "", "stderr": ""}

    _detect_env(monkeypatch, fake_run, cmd="liquidctl")
    result = kraken.kraken_detect()
    assert calls == [["liquidctl", "list"]]
    assert "sortie vide" in result["error"]


# ═══════════════════════════════════════════════════════════════
# 4. Binaire natif réel (s'il est compilé dans le dépôt)
# ═══════════════════════════════════════════════════════════════

def _native_binary():
    candidate = Path(kraken.__file__).resolve().parent.parent / \
        "krakenctl" / "target" / "release" / "krakenctl"
    if candidate.is_file():
        return str(candidate)
    return shutil.which(kraken.NATIVE_CMD)


@pytest.mark.skipif(_native_binary() is None,
                    reason="krakenctl non compilé dans cet environnement")
def test_native_binary_self_test_passes():
    binary = _native_binary()
    proc = subprocess.run([binary, "--self-test"], capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "self-test: OK" in proc.stdout


@pytest.mark.skipif(_native_binary() is None,
                    reason="krakenctl non compilé dans cet environnement")
def test_native_binary_speaks_the_liquidctl_contract():
    binary = _native_binary()
    # Sans device Kraken sur la machine : code 1 (device absent), pas de crash.
    proc = subprocess.run([binary, "--match", "Kraken", "status", "--json"],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 1, proc.stderr
    assert proc.stdout == ""
    # Argument invalide → code 2 ; GIF → code 4 (repli liquidctl).
    bad = subprocess.run([binary, "set", "lcd", "screen", "brightness", "101"],
                         capture_output=True, text=True, timeout=30)
    assert bad.returncode == 2
