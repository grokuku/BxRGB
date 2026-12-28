#!/usr/bin/env python3
"""Tests de non-régression des 4 bugs corrigés (audit → correctifs).

Chaque test échoue sur le code d'AVANT le correctif et passe après :

  BUG 1 — LCD Kraken figé : ``kraken_display_reconfigure`` ne relançait le
          thread que s'il était déjà vivant ; boucles sans try/except ;
          retour de ``kraken_set_lcd_image`` jeté ; pas de plancher d'attente.
  BUG 2 — Sélection impossible : canvas inerte en mode matrice, tuiles DnD
          reconstruites à chaque frame (côté front → harnais E2E).
  BUG 3 — Animation qui s'arrête : ``render()`` hors protection, erreur du
          moteur invisible, diffusion WS non bornée, routes bloquantes.
  BUG 4 — Couleur unie non uniforme : écritures SMBus non atomiques,
          ``_static_mode_set`` jamais réarmé.

Lancement :
    python -m pytest tests/test_bugfixes.py -v
"""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ballistix import config, effects, kraken, monitor, server
from ballistix.core import (
    CRUCIAL_REG_BRIGHTNESS_CTL,
    CRUCIAL_REG_BRIGHTNESS_END,
    CRUCIAL_REG_BRIGHTNESS_VAL,
    CRUCIAL_REG_DIRECT_B,
    CRUCIAL_REG_DIRECT_G,
    CRUCIAL_REG_DIRECT_R,
    CrucialStick,
    bswap16,
)
from ballistix.runner import EffectRunner


# ═══════════════════════════════════════════════════════════════
# Doubles de test
# ═══════════════════════════════════════════════════════════════

class VirtualClock:
    """Horloge déterministe : ``sleep()`` avance le temps (aucune attente réelle)."""

    def __init__(self, start: float = 1000.0):
        self._t = float(start)
        self._cv = threading.Condition()

    def now(self) -> float:
        with self._cv:
            return self._t

    def sleep(self, seconds: float) -> None:
        with self._cv:
            self._t += max(0.0, float(seconds))
            self._cv.notify_all()
        time.sleep(0.0005)


class FakeBus:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeStick:
    """Stick factice : distingue frames transitoires et couleurs de base."""

    def __init__(self, bus_num, address, num_leds=8):
        self.bus = FakeBus()
        self.bus_num = bus_num
        self.address = address
        self.num_leds = num_leds
        self.colors = [(0, 0, 0)] * num_leds
        self._brightness = 255
        self._version = "Test"
        self.frame_writes = []
        self.base_writes = 0

    def write_colors(self, colors):
        self.frame_writes.append([tuple(int(c) for c in px) for px in colors])

    def send_direct_colors(self, colors=None):
        if colors is not None:
            self.colors = list(colors)
        self.base_writes += 1

    def set_led(self, idx, r, g, b):
        if 0 <= idx < self.num_leds:
            self.colors[idx] = (r & 0xFF, g & 0xFF, b & 0xFF)

    def set_all_leds(self, r, g, b):
        color = (r & 0xFF, g & 0xFF, b & 0xFF)
        for i in range(self.num_leds):
            self.colors[i] = color

    def set_brightness(self, level):
        self._brightness = max(0, min(255, int(level)))

    def get_brightness(self):
        return self._brightness

    def get_version(self):
        return self._version

    @property
    def label(self):
        return f"i2c-{self.bus_num} @ 0x{self.address:02X}"


def _ok_run_cmd(args, timeout=kraken.CMD_TIMEOUT):
    return {"ok": True, "code": 0, "stdout": "ok", "stderr": ""}


def _wait_until(predicate, timeout=5.0, step=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Environnement isolé : config/kraken dans tmp_path, 2 sticks, horloge virtuelle."""
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "cfg" / "config.json")
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path / "cfg" / "backups")

    def fake_store_dir():
        d = tmp_path / "kraken"
        d.mkdir(parents=True, exist_ok=True)
        return d

    monkeypatch.setattr(kraken, "_store_dir", fake_store_dir)
    monkeypatch.setattr(kraken, "_run_cmd", _ok_run_cmd)

    vc = VirtualClock()
    smbus = server.smbus
    smbus.cleanup()
    sticks = [FakeStick(0, 0x30), FakeStick(0, 0x31)]
    smbus._sticks = sticks
    smbus._bus_map = {f"stick_{i}": s for i, s in enumerate(sticks)}
    smbus._last_brightness = 255
    smbus._anim_speed = 1.0
    smbus._anim_framerate = 30
    smbus._smbus_refresh_rate = 20.0
    smbus._lighting_mode = "static"
    smbus._lighting_params = {}
    smbus._last_anim_error = None
    smbus._clock = vc.now
    smbus._sleep = vc.sleep

    kraken.kraken_update_settings(
        lcd={"brightness": 80, "orientation": 0, "mode": "liquid"},
        display={"mode": None, "theme": "data_center", "palette": "data_center",
                 "layout": "duo", "timezone": None,
                 "options": ["cpu", "gpu", "ram", "vram", "disks", "liquid"],
                 "interval": 10.0},
    )
    # Compat : ces helpers n'existent que depuis les correctifs (le test doit
    # pouvoir s'exécuter sur le code d'AVANT pour prouver la non-régression).
    reset_health = getattr(kraken, "_reset_display_health", None)
    if reset_health is not None:
        reset_health()

    client = TestClient(server.app)
    yield SimpleNamespace(client=client, smbus=smbus, vc=vc,
                          sticks=sticks, tmp=tmp_path, monkeypatch=monkeypatch)

    try:
        kraken.kraken_stop_display()
    except Exception:
        pass
    smbus.cleanup()
    smbus._lighting_mode = "static"
    smbus._lighting_params = {}
    smbus._last_anim_error = None
    smbus._anim_speed = 1.0
    smbus._anim_framerate = 30
    smbus._smbus_refresh_rate = 20.0


def _fast_monitor(monkeypatch, *, collect=None, render=True, push=None):
    """Rend la boucle monitoring instantanée (pas de PIL, pas de liquidctl)."""
    if collect is None:
        collect = lambda: {"cpu_percent": 1, "ram": {"percent": 2}}  # noqa: E731
    if push is None:
        push = lambda path, animated=False: {"ok": True, "message": "ok",  # noqa: E731
                                            "error": None}
    monkeypatch.setattr(monitor, "collect_system_stats", collect)
    monkeypatch.setattr(kraken, "_render_monitor_frame",
                        lambda *a, **kw: render if not callable(render) else render())
    monkeypatch.setattr(kraken, "kraken_status",
                        lambda: {"ok": False, "data": {}, "raw": "",
                                 "missing": [], "source": "test", "error": None})
    monkeypatch.setattr(kraken, "kraken_set_lcd_image", push)


# ═══════════════════════════════════════════════════════════════
# BUG 1 — LCD Kraken : relance, robustesse, erreurs, plancher
# ═══════════════════════════════════════════════════════════════

def test_reconfigure_revives_a_dead_display_thread(env, monkeypatch):
    """mode mémoire = "monitor" + thread MORT → un réglage relance le thread.

    AVANT : ``kraken_display_reconfigure`` n'appelait ``kraken_monitor_start``
    que si ``_display_thread_status().running`` était vrai → rien ne se
    passait, le LCD restait figé jusqu'à un clic manuel sur « Monitor ».
    """
    _fast_monitor(monkeypatch)
    assert kraken._display_thread_status()["running"] is False

    # L'utilisateur avait demandé « monitor » : c'est l'état MÉMORISÉ.
    kraken.kraken_update_settings(display={"mode": "monitor"})
    assert kraken._display_thread_status()["running"] is False

    status = kraken.kraken_display_reconfigure(
        interval=2.0, palette="overclock", layout="duo",
        options=["cpu", "gpu", "ram", "vram", "liquid"])

    assert status["restarted"] is True, "le réglage doit RANIMER le thread mort"
    assert status["running"] is True
    assert status["mode"] == "monitor"
    assert status["error"] is None
    assert _wait_until(lambda: kraken._display_thread_status()["running"])


def test_reconfigure_does_not_start_anything_when_mode_is_none(env, monkeypatch):
    """mode mémoire = None → aucun thread (un réglage ne démarre pas un mode)."""
    _fast_monitor(monkeypatch)
    kraken.kraken_update_settings(display={"mode": None})
    status = kraken.kraken_display_reconfigure(interval=5.0, palette="amber")
    assert status["restarted"] is False
    assert status["running"] is False
    assert status["mode"] is None
    assert status["palette"] == "amber"


def test_reconfigure_revives_a_dead_gallery_thread(env, monkeypatch):
    """mode mémoire = "gallery" + thread mort → relance du diaporama."""
    _fast_monitor(monkeypatch)
    monkeypatch.setattr(
        kraken, "kraken_gallery_list",
        lambda: {"files": [{"name": "a.png", "is_gif": False}],
                 "count": 1, "deleted": [], "error": None})
    kraken.kraken_update_settings(display={"mode": "gallery"})
    assert kraken._display_thread_status()["running"] is False

    status = kraken.kraken_display_reconfigure(interval=15.0)
    assert status["restarted"] is True
    assert status["running"] is True
    assert status["mode"] == "gallery"


def test_monitor_loop_survives_a_cycle_exception(env, monkeypatch):
    """Une exception de cycle est journalisée, le thread SURVIT (avant : mort)."""
    calls = {"n": 0}

    def flaky_collect():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RuntimeError("collecte boom")
        return {"cpu_percent": 1, "ram": {"percent": 2}}

    _fast_monitor(monkeypatch, collect=flaky_collect)
    # Boucle rapide (attente réelle de 10 ms) : 4 cycles instantanément.
    monkeypatch.setattr(kraken, "_loop_wait",
                        lambda stop_event, interval, elapsed: stop_event.wait(0.01))
    res = kraken.kraken_monitor_start(interval=2.0)
    assert res["ok"] is True
    try:
        assert _wait_until(lambda: calls["n"] >= 4, timeout=6.0), \
            "la boucle doit continuer après 2 exceptions"
        status = kraken.kraken_display_status()
        assert status["running"] is True, "le thread ne doit PAS mourir"
        assert status["cycles"] >= 4
        assert status["last_error"] and "collecte boom" in status["last_error"]
    finally:
        kraken.kraken_stop_display()


def test_monitor_loop_exposes_liquidctl_failure(env, monkeypatch):
    """Le retour de ``kraken_set_lcd_image`` n'est plus jeté : échec exposé."""
    calls = {"n": 0}

    def failing_push(path, animated=False):
        calls["n"] += 1
        return {"ok": False, "error": "device busy (liquidctl)"}

    _fast_monitor(monkeypatch, push=failing_push)
    res = kraken.kraken_monitor_start(interval=2.0)
    assert res["ok"] is True
    try:
        assert _wait_until(lambda: calls["n"] >= 1, timeout=6.0)
        assert _wait_until(
            lambda: kraken.kraken_display_status().get("failures", 0) >= 1)
        status = kraken.kraken_display_status()
        assert "device busy" in status["last_error"]
        assert status["healthy"] is False
        assert status["running"] is True
    finally:
        kraken.kraken_stop_display()


def test_monitor_loop_records_render_failure(env, monkeypatch):
    """``_render_monitor_frame`` → False : l'échec est compté (avant : muet)."""
    _fast_monitor(monkeypatch, render=False)
    res = kraken.kraken_monitor_start(interval=2.0)
    assert res["ok"] is True
    try:
        assert _wait_until(
            lambda: kraken.kraken_display_status().get("failures", 0) >= 1,
            timeout=6.0)
        status = kraken.kraken_display_status()
        assert "rendu" in (status["last_error"] or "")
    finally:
        kraken.kraken_stop_display()


def test_render_monitoring_image_logs_save_failure(tmp_path, caplog):
    """``render_monitoring_image`` ne renvoie plus False en silence."""
    if not monitor.monitor_available():
        pytest.skip("Pillow/psutil indisponibles")
    stats = monitor.collect_system_stats()
    # Chemin impossible (répertoire inexistant) → img.save() échoue.
    target = tmp_path / "nope" / "deeper" / "monitor.png"
    with caplog.at_level("ERROR", logger="ballistix.monitor"):
        ok = monitor.render_monitoring_image(stats, str(target))
    assert ok is False
    assert any("écriture de l'image impossible" in rec.message
               for rec in caplog.records), \
        "l'échec d'écriture doit être journalisé (avant : retour False muet)"


def test_display_loop_wait_has_a_floor(env, monkeypatch):
    """Un cycle plus long que la cadence (ou « asap ») n'enchaîne pas à vide."""
    assert kraken.MIN_LOOP_WAIT >= 0.25
    assert kraken.next_wait_seconds(2.0, 99.0) == 0.0  # cas pathologique

    class FakeEvent:
        def __init__(self):
            self.waits = []

        def wait(self, seconds):
            self.waits.append(seconds)

    ev = FakeEvent()
    kraken._loop_wait(ev, 2.0, 99.0)      # next_wait = 0 → plancher
    kraken._loop_wait(ev, "asap", 0.0)    # asap → plancher
    kraken._loop_wait(ev, 10.0, 1.0)      # 9 s > plancher → cadence respectée
    assert ev.waits[0] == pytest.approx(kraken.MIN_LOOP_WAIT)
    assert ev.waits[1] == pytest.approx(kraken.MIN_LOOP_WAIT)
    assert ev.waits[2] == pytest.approx(9.0)


def test_monitor_loop_asap_does_not_spin(env, monkeypatch):
    """interval="asap" : la boucle attend quand même (pas de martèlement)."""
    calls = {"n": 0}

    def counting_collect():
        calls["n"] += 1
        return {"cpu_percent": 1, "ram": {"percent": 2}}

    _fast_monitor(monkeypatch, collect=counting_collect)
    res = kraken.kraken_monitor_start(interval="asap")
    assert res["ok"] is True
    try:
        time.sleep(0.8)
        cycles = kraken.kraken_display_status()["cycles"]
        # Avec un plancher >= 0.5 s : au plus ~2 cycles en 0,8 s.
        # Sans plancher (avant) : boucle serrée → des milliers de cycles.
        assert 1 <= cycles <= 4, f"boucle non bornée : {cycles} cycles en 0,8 s"
    finally:
        kraken.kraken_stop_display()


# ── Optimisation CPU : cache de la température du liquide ────────────
#
# Décision utilisateur : l'intervalle de monitoring RESTE à 2 s ; SEULE la
# température du liquide (relevé liquidctl = sous-processus coûteux) est
# mise en cache (grandeur lente). CPU/GPU/RAM/VRAM/disques restent relus à
# CHAQUE cycle (psutil / /sys, aucun sous-processus).

def test_liquid_temp_poll_interval_is_derived_from_interval(env):
    """N cycles entre deux relevés liquidctl, dérivé de l'intervalle."""
    assert kraken.LIQUID_TEMP_TTL_SECONDS == 10.0
    # Intervalle par défaut (2 s, celui de l'utilisateur) → 1 relevé / 5 cycles.
    assert kraken.liquid_temp_poll_interval(2.0) == 5
    assert kraken.liquid_temp_poll_interval(10.0) == 1
    assert kraken.liquid_temp_poll_interval(60.0) == 1
    assert kraken.liquid_temp_poll_interval("asap") == 5
    # Jamais zéro (division par zéro dans la boucle) ni négatif.
    for value in (None, "", "boom", 0, -3):
        assert kraken.liquid_temp_poll_interval(value) >= 1


def test_monitor_loop_polls_liquidctl_every_n_cycles(env, monkeypatch):
    """liquidctl n'est plus lancé à chaque cycle ; les autres métriques si."""
    counters = {"liquidctl": 0, "collect": 0}
    rendered = []

    def counting_collect():
        counters["collect"] += 1
        # Les AUTRES métriques changent à chaque cycle (relues à 2 s).
        return {"cpu_percent": counters["collect"],
                "ram": {"percent": counters["collect"]}}

    def counting_status():
        counters["liquidctl"] += 1
        return {"ok": True, "data": {"liquid_temperature": 26.5},
                "raw": "", "missing": [], "source": "test", "error": None}

    def capture_render(stats, *args, **kwargs):
        rendered.append(dict(stats))
        return True

    monkeypatch.setattr(monitor, "collect_system_stats", counting_collect)
    monkeypatch.setattr(kraken, "kraken_status", counting_status)
    monkeypatch.setattr(kraken, "_render_monitor_frame", capture_render)
    monkeypatch.setattr(kraken, "kraken_set_lcd_image",
                        lambda path, animated=False: {"ok": True})
    # Boucle rapide (attente réelle de 10 ms au lieu de 2 s) : N reste calculé
    # sur l'intervalle configuré (2 s → 5 cycles).
    monkeypatch.setattr(kraken, "_loop_wait",
                        lambda stop_event, interval, elapsed: stop_event.wait(0.01))

    res = kraken.kraken_monitor_start(interval=2.0)
    assert res["ok"] is True
    try:
        assert _wait_until(lambda: counters["collect"] >= 12, timeout=6.0)
        cycles = counters["collect"]
        assert counters["liquidctl"] <= cycles // 5 + 1, (
            f"liquidctl relevé {counters['liquidctl']}× pour {cycles} cycles "
            "(attendu ~1 relevé / 5 cycles)")
        assert counters["liquidctl"] >= 1, "le 1er cycle doit sonder"

        # Les autres métriques sont relues à CHAQUE cycle (aucun cache).
        cpu_values = [r["cpu_percent"] for r in rendered[:10]]
        assert len(set(cpu_values)) == len(cpu_values), \
            "CPU/RAM doivent être relus à chaque cycle"

        # La valeur sondée est réutilisée (cache) dès le 1er cycle.
        assert all(r.get("liquid_temp") == 26.5 for r in rendered), \
            "liquid_temp doit être présent (cache) à chaque rendu"
    finally:
        kraken.kraken_stop_display()


def test_monitor_loop_keeps_cached_liquid_temp_when_liquidctl_fails(
        env, monkeypatch):
    """Échec/absence de liquidctl : dernière valeur connue conservée."""
    replies = [
        {"ok": True, "data": {"liquid_temperature": 25.0}, "raw": "",
         "missing": [], "source": "test", "error": None},
        {"ok": True, "data": {}, "raw": "", "missing": [],
         "source": "test", "error": None},
        RuntimeError("liquidctl boom"),
        {"ok": True, "data": {"liquid_temperature": 30.0}, "raw": "",
         "missing": [], "source": "test", "error": None},
    ]
    index = {"n": 0}
    rendered = []

    def status_seq():
        item = replies[min(index["n"], len(replies) - 1)]
        index["n"] += 1
        if isinstance(item, Exception):
            raise item
        return item

    def capture_render(stats, *args, **kwargs):
        rendered.append(dict(stats))
        return True

    monkeypatch.setattr(monitor, "collect_system_stats",
                        lambda: {"cpu_percent": 1})
    monkeypatch.setattr(kraken, "kraken_status", status_seq)
    monkeypatch.setattr(kraken, "_render_monitor_frame", capture_render)
    monkeypatch.setattr(kraken, "kraken_set_lcd_image",
                        lambda path, animated=False: {"ok": True})
    # Un relevé par cycle : les 4 réponses défilent en 4 cycles.
    monkeypatch.setattr(kraken, "liquid_temp_poll_interval", lambda iv: 1)
    monkeypatch.setattr(kraken, "_loop_wait",
                        lambda stop_event, interval, elapsed: stop_event.wait(0.01))

    res = kraken.kraken_monitor_start(interval=2.0)
    assert res["ok"] is True
    try:
        assert _wait_until(lambda: len(rendered) >= 5, timeout=6.0)
        assert index["n"] >= 4
        values = [r.get("liquid_temp") for r in rendered[:5]]
        assert values[0] == 25.0
        assert values[1] == 25.0, "valeur cache conservée si liquidctl ne renvoie rien"
        assert values[2] == 25.0, "valeur cache conservée si liquidctl échoue"
        assert values[3] == 30.0, "le relevé suivant remplace la valeur"
        status = kraken.kraken_display_status()
        assert status["running"] is True, "un échec de relevé ne tue pas la boucle"
    finally:
        kraken.kraken_stop_display()


def test_monitor_loop_no_stale_liquid_temp_when_never_read(env, monkeypatch):
    """Jamais lu (ok=False) → aucune valeur périmée inventée dans le rendu."""
    rendered = []

    def capture_render(stats, *args, **kwargs):
        rendered.append(dict(stats))
        return True

    monkeypatch.setattr(monitor, "collect_system_stats",
                        lambda: {"cpu_percent": 1})
    monkeypatch.setattr(kraken, "kraken_status",
                        lambda: {"ok": False, "data": {}, "raw": "boom",
                                 "missing": [], "source": None,
                                 "error": "liquidctl indisponible"})
    monkeypatch.setattr(kraken, "_render_monitor_frame", capture_render)
    monkeypatch.setattr(kraken, "kraken_set_lcd_image",
                        lambda path, animated=False: {"ok": True})
    monkeypatch.setattr(kraken, "_loop_wait",
                        lambda stop_event, interval, elapsed: stop_event.wait(0.01))

    res = kraken.kraken_monitor_start(interval=2.0)
    assert res["ok"] is True
    try:
        assert _wait_until(lambda: len(rendered) >= 7, timeout=6.0)
        for stats in rendered:
            assert "liquid_temp" not in stats, \
                "aucune valeur liquid_temp ne doit être inventée"
        assert kraken.kraken_display_status()["running"] is True
    finally:
        kraken.kraken_stop_display()


def test_stop_display_join_is_bounded(env, monkeypatch):
    """``kraken_stop_display`` ne bloque plus 20 s (join borné)."""
    assert kraken.DISPLAY_JOIN_TIMEOUT <= 5.0
    _fast_monitor(monkeypatch)
    kraken.kraken_monitor_start(interval=2.0)
    started = time.monotonic()
    kraken.kraken_stop_display()
    elapsed = time.monotonic() - started
    assert elapsed < 5.0, f"arrêt trop long : {elapsed:.2f}s"


# ═══════════════════════════════════════════════════════════════
# BUG 3 — Animation : survie, erreur exposée, WS borné, routes
# ═══════════════════════════════════════════════════════════════

def test_runner_survives_a_render_exception():
    """``render()``/lecture des couleurs protégés : une frame ratée ≠ mort."""
    vc = VirtualClock()
    writes = []
    attempts = {"n": 0}

    def flaky_base():
        attempts["n"] += 1
        if attempts["n"] == 2:
            raise ValueError("couleur de base corrompue")
        return [[10, 20, 30]] * 4

    runner = EffectRunner("rainbow", None, flaky_base,
                          lambda frame: writes.append(frame),
                          speed=1.0, framerate=30, refresh=30.0,
                          clock=vc.now, sleep=vc.sleep)
    runner.start()
    try:
        assert _wait_until(lambda: runner.stats()["frames"] >= 30)
        assert runner.is_running, "une frame ratée ne doit pas tuer le moteur"
        assert runner.stats()["failures"] >= 1
        assert "couleur de base corrompue" in runner.stats()["error"]
    finally:
        runner.stop()
    assert len(writes) >= 10


def test_runner_reports_fatal_error_through_callback():
    """Une panne RÉELLE de la boucle est notifiée (``on_fatal``)."""
    vc = VirtualClock()
    seen = []
    calls = {"n": 0}

    def broken_sleep(seconds):
        calls["n"] += 1
        if calls["n"] >= 3:
            raise RuntimeError("horloge cassée")
        vc.sleep(seconds)

    runner = EffectRunner("rainbow", None, [[1, 2, 3]] * 8,
                          lambda frame: None,
                          speed=1.0, framerate=30, refresh=30.0,
                          clock=vc.now, sleep=broken_sleep,
                          on_fatal=lambda exc: seen.append(exc))
    runner.start()
    try:
        assert _wait_until(lambda: len(seen) >= 1)
        assert runner.fatal is True
        assert runner.is_running is False
        assert "horloge cassée" in str(seen[0])
    finally:
        runner.stop()


def test_animation_status_exposes_error_and_counters(env):
    """``GET /api/animation/status`` expose error/failures/frames/writes."""
    env.smbus.start_animation("rainbow", {})
    try:
        assert _wait_until(
            lambda: env.smbus.animation_status()["frames"] >= 5)
        status = env.client.get("/api/animation/status").json()
        for key in ("error", "failures", "frames", "writes", "fatal"):
            assert key in status, f"champ {key} absent du status"
        assert status["frames"] >= 5
        assert status["writes"] >= 1
        assert status["error"] is None
        assert status["fatal"] is False
    finally:
        env.smbus.stop_animation()


def test_runner_death_is_exposed_and_resets_state(env, monkeypatch):
    """Un moteur mort (panne) remet l'état en repos et expose l'erreur."""
    smbus = env.smbus
    smbus.start_animation("rainbow", {})
    runner = smbus.animation_runner
    assert runner is not None

    # Simule une panne fatale du thread (exception de boucle).
    def boom(exc):
        smbus._on_runner_fatal(exc)

    boom(RuntimeError("panne simulée"))
    status = smbus.animation_status()
    assert status["running"] is False
    assert status["mode"] == "static"
    assert "panne simulée" in (status["error"] or "")

    # Le nouveau status est bien exposé par l'API.
    api_status = env.client.get("/api/animation/status").json()
    assert api_status["running"] is False
    assert "panne simulée" in (api_status["error"] or "")
    smbus.stop_animation()


def test_matrix_base_colors_tolerates_malformed_colors(env):
    """Couleurs malformées venues de config.json → noir, jamais d'exception."""
    smbus = env.smbus
    smbus._sticks[0].colors = [None, "abc", [1, 2], [300, -5, 10],
                               (9, 9, 9), [1, 2, 3], [4, 5, 6], [7, 8, 9]]
    colors = smbus._matrix_base_colors()
    assert len(colors) == 32
    for px in colors:
        assert len(px) == 3
        assert all(isinstance(c, int) and 0 <= c <= 255 for c in px)
    assert colors[0] == [0, 0, 0]        # None → noir
    assert colors[1] == [0, 0, 0]        # chaîne → noir
    assert colors[2] == [0, 0, 0]        # trop court → noir
    assert colors[3] == [255, 0, 10]     # borné
    assert colors[4] == [9, 9, 9]


def test_animation_survives_malformed_config_colors(env):
    """Preuve de bout en bout : une base corrompue n'arrête plus l'animation."""
    smbus = env.smbus
    smbus._sticks[0].colors = [None, [1, 2], "x", None, None, None, None, None]
    smbus.start_animation("incandescence", {})
    try:
        assert _wait_until(
            lambda: smbus.animation_status()["frames"] >= 5)
        assert smbus.animation_running is True
        assert smbus.animation_status()["error"] is None
    finally:
        smbus.stop_animation()


def test_ws_frame_broadcast_is_bounded(env, monkeypatch):
    """Une seule diffusion de frame en vol : pas d'empilement 30×/s."""
    smbus = env.smbus
    submitted = []
    callbacks = []

    class FakeFuture:
        def __init__(self):
            self.done = []

        def add_done_callback(self, cb):
            callbacks.append(cb)

    def fake_submit(coro, loop):
        submitted.append(coro)
        coro.close()          # jamais exécutée : simule un client LENT
        return FakeFuture()

    monkeypatch.setattr(server.asyncio, "run_coroutine_threadsafe", fake_submit)
    monkeypatch.setattr(server, "loop", object())
    monkeypatch.setattr(server.ws_manager, "connections", [object()])

    frame = [[10, 20, 30]] * 8
    for _ in range(50):
        smbus._write_animation_frame(frame)

    assert len(submitted) == 1, \
        f"{len(submitted)} diffusions soumises (une seule doit être en vol)"
    assert smbus._ws_frames_dropped == 49

    # La fin de la diffusion libère le créneau.
    callbacks[0](None)
    smbus._write_animation_frame(frame)
    assert len(submitted) == 2


def test_ws_frame_broadcast_skips_when_no_client(env, monkeypatch):
    """Aucun client connecté → aucun payload construit, aucune soumission."""
    smbus = env.smbus
    calls = {"n": 0}

    def fake_submit(coro, loop):  # pragma: no cover - ne doit pas être appelé
        calls["n"] += 1
        coro.close()
        raise AssertionError("aucune diffusion sans client")

    monkeypatch.setattr(server.asyncio, "run_coroutine_threadsafe", fake_submit)
    monkeypatch.setattr(server, "loop", object())
    monkeypatch.setattr(server.ws_manager, "connections", [])

    smbus._write_animation_frame([[1, 2, 3]] * 8)
    assert calls["n"] == 0


def test_kraken_status_route_does_not_block_event_loop(env, monkeypatch):
    """Une route lente (liquidctl simulé) ne gèle plus la boucle asyncio."""
    import httpx

    def slow_status():
        time.sleep(0.5)
        return {"ok": True, "data": {}, "missing": [], "source": "test",
                "raw": "", "error": None}

    monkeypatch.setattr(server, "kraken_available", lambda: True)
    monkeypatch.setattr(server, "kraken_detect", lambda: {"devices": [],
                                                          "error": None})
    monkeypatch.setattr(server, "kraken_status", slow_status)

    async def scenario():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as client:
            started = time.monotonic()
            slow = asyncio.create_task(client.get("/api/kraken/status"))
            await asyncio.sleep(0.05)
            fast = await client.get("/api/status")
            # Temps écoulé depuis le DÉBUT de la requête lente : si la boucle
            # a été gelée, la requête rapide ne peut aboutir qu'APRÈS elle.
            elapsed = time.monotonic() - started
            await slow
            return fast.status_code, elapsed

    code, elapsed = asyncio.run(scenario())
    assert code == 200
    assert elapsed < 0.3, (
        f"la boucle asyncio a été gelée {elapsed:.2f}s par une route bloquante")


def test_rescan_route_does_not_block_event_loop(env, monkeypatch):
    """``POST /api/rescan`` (verrou SMBus tenu) s'exécute hors boucle."""
    import httpx

    def slow_scan():
        time.sleep(0.5)
        return []

    monkeypatch.setattr(env.smbus, "scan", slow_scan)

    async def scenario():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as client:
            started = time.monotonic()
            slow = asyncio.create_task(client.post("/api/rescan"))
            await asyncio.sleep(0.05)
            fast = await client.get("/api/status")
            elapsed = time.monotonic() - started
            await slow
            return fast.status_code, elapsed

    code, elapsed = asyncio.run(scenario())
    assert code == 200
    assert elapsed < 0.3


# ═══════════════════════════════════════════════════════════════
# BUG 4 — Couleur unie : atomicité SMBus, cohérence, incandescence
# ═══════════════════════════════════════════════════════════════

class RecordingBus:
    """Bus SMBus factice : enregistre la trame d'opérations (ordre global)."""

    def __init__(self, slow_block_reg=None, slow_delay=0.001):
        self.ops = []
        self._reg = None
        self.slow_block_reg = slow_block_reg
        self.slow_delay = slow_delay

    def write_word_data(self, addr, cmd, val):
        # val = registre big-endian pré-swappé → on retrouve le registre
        reg = bswap16(val)
        self.ops.append(("reg", reg))
        self._reg = reg

    def write_byte_data(self, addr, cmd, val):
        self.ops.append(("byte", self._reg, val))

    def write_block_data(self, addr, cmd, data):
        self.ops.append(("block", self._reg, bytes(data)))
        if self.slow_block_reg is not None and self._reg == self.slow_block_reg:
            time.sleep(self.slow_delay)

    def read_byte_data(self, addr, cmd):
        return 0


def test_write_colors_frame_is_atomic_under_concurrent_writer():
    """Les 3 blocs R/V/B d'une trame ne peuvent PAS être entrecoupés.

    AVANT : ``CrucialStick`` n'avait aucun verrou — un ``set_brightness``
    concurrent s'insérait entre le bloc rouge et le bloc vert → trame
    déchirée (une LED sur deux à jour).
    """
    bus = RecordingBus(slow_block_reg=CRUCIAL_REG_DIRECT_R, slow_delay=0.002)
    stick = CrucialStick(bus, 0x30, 0, version="Test")
    stick.write_colors([(1, 2, 3)] * 8)   # amorce le mode statique
    bus.ops.clear()

    stop = threading.Event()

    def brightness_writer():
        while not stop.is_set():
            stick.set_brightness(120)

    writer = threading.Thread(target=brightness_writer)
    writer.start()
    try:
        for _ in range(20):
            stick.write_colors([(10, 20, 30)] * 8)
    finally:
        stop.set()
        writer.join(timeout=2.0)

    # Chaque bloc R doit être suivi IMMÉDIATEMENT du bloc G puis du bloc B :
    # aucune autre écriture (séquence de luminosité, autre trame) ne s'insère
    # entre deux blocs d'une même trame.
    blocks = [(i, op) for i, op in enumerate(bus.ops) if op[0] == "block"]
    assert len(blocks) >= 60, "les trames ont bien toutes été écrites"
    for position, (index, op) in enumerate(blocks):
        assert op[1] == [CRUCIAL_REG_DIRECT_R, CRUCIAL_REG_DIRECT_G,
                         CRUCIAL_REG_DIRECT_B][position % 3], (
            f"trame déchirée : bloc {position} sur {op[1]:#x}")
        if op[1] != CRUCIAL_REG_DIRECT_R:
            continue
        tail = bus.ops[index + 1:index + 5]
        assert tail == [("reg", CRUCIAL_REG_DIRECT_G),
                        ("block", CRUCIAL_REG_DIRECT_G, bytes([20] * 8)),
                        ("reg", CRUCIAL_REG_DIRECT_B),
                        ("block", CRUCIAL_REG_DIRECT_B, bytes([30] * 8))], \
            f"écriture intercalée entre les canaux : {tail}"


def test_set_brightness_rearms_static_mode():
    """Après un changement de luminosité, la trame suivante repose le mode statique.

    AVANT : ``_static_mode_set`` restait à True → la séquence de mode
    statique (0x820F/0x82EE/0x82EF/0x82F0) n'était plus jamais rejouée et
    les registres restaient dans l'état contradictoire de la luminosité.
    """
    bus = RecordingBus()
    stick = CrucialStick(bus, 0x30, 0, version="Test")
    stick.write_colors([(1, 1, 1)] * 8)   # 1re trame : mode statique posé
    bus.ops.clear()

    stick.set_brightness(120)
    assert stick._static_mode_set is False, "_static_mode_set doit être réarmé"
    # La séquence de luminosité termine sur END=0x83.
    writes = [(op[1], op[2]) for op in bus.ops if op[0] == "byte"]
    assert writes[-1] == (CRUCIAL_REG_BRIGHTNESS_END, 0x83)
    assert (CRUCIAL_REG_BRIGHTNESS_VAL, 120) in writes

    bus.ops.clear()
    stick.write_colors([(2, 2, 2)] * 8)
    byte_writes = [(op[1], op[2]) for op in bus.ops if op[0] == "byte"]
    # Ordre attendu : mode statique (0x820F=0xCF) PUIS luminosité (0x82EF=120)
    # — la luminosité de l'utilisateur est la dernière commande.
    assert byte_writes[0] == (0x820F, 0xCF), byte_writes[:4]
    assert byte_writes[-3:] == [
        (CRUCIAL_REG_BRIGHTNESS_CTL, 0xFF),
        (CRUCIAL_REG_BRIGHTNESS_VAL, 120),
        (CRUCIAL_REG_BRIGHTNESS_END, 0x83),
    ], byte_writes[-4:]
    assert stick._static_mode_set is True


def test_set_brightness_and_colors_use_the_same_io_lock():
    """Le verrou d'E/S est un RLock (opérations composées) et est réentrant."""
    bus = RecordingBus()
    stick = CrucialStick(bus, 0x30, 0, version="Test")
    assert isinstance(stick._io_lock, type(threading.RLock()))
    with stick._io_lock:                       # réentrance : pas d'interblocage
        with stick._io_lock:
            stick.write_colors([(5, 5, 5)] * 8)


def test_incandescence_is_never_uniform_even_with_one_color():
    """Le principe même de l'incandescence : ce n'est JAMAIS uni.

    Même avec une couleur de base identique pour toutes les LEDs et
    ``sparkle`` à 0, chaque LED garde sa propre phase/période : aucun cas
    particulier « couleur unie » ne doit exister.
    """
    base = [[200, 100, 50]] * 32
    params = {"sparkle": 0.0, "seed": 3, "cycle_seconds": 3.5,
              "min_brightness": 0.16, "max_brightness": 0.64}
    frames = [effects.render("incandescence", k * 0.1, params, base)
              for k in range(40)]
    for frame in frames:
        assert len(set(tuple(px) for px in frame)) > 1, \
            "couleur unie + sparkle 0 → phases par LED (jamais uni)"
    # Chaque LED respire au fil du temps (l'effet reste bien animé).
    for pixel in range(32):
        levels = {frame[pixel][0] for frame in frames}
        assert len(levels) >= 5, \
            f"la LED {pixel} doit respirer (niveaux distincts : {len(levels)})"


def test_incandescence_per_led_render_is_pure_and_deterministic():
    """Le rendu par LED reste pur (même entrée → même trame) et graine-dépendant."""
    base = [[120, 60, 30]] * 8
    p = {"sparkle": 0.0, "seed": 11}
    assert effects.render("incandescence", 1.234, p, base) == \
        effects.render("incandescence", 1.234, p, base)
    assert effects.render("incandescence", 1.234, p, base) != \
        effects.render("incandescence", 1.734, p, base)
    # Deux graines différentes → deux trames différentes (phases distinctes).
    other = effects.render("incandescence", 1.234, {"sparkle": 0.0, "seed": 12},
                           base)
    assert len(set(tuple(px) for px in other)) > 1
    assert other != effects.render("incandescence", 1.234, p, base)
