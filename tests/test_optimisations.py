#!/usr/bin/env python3
"""Tests des optimisations CPU (hors liquidctl in-process, écarté).

  OPT 4 — trame SMBus combinée ``i2c_rdwr`` (ballistix/core.py) :
          une écriture de bloc = 1 ioctl au lieu de 2 (3 ioctl par trame
          au lieu de 6), avec repli automatique sur l'ancien enchaînement.
  OPT 5 — rendu : cache de la couche statique (textes récurrents) +
          ``compress_level=1`` (ballistix/monitor.py), à pixels IDENTIQUES.

Aucun matériel requis : bus SMBus et images mockés / mesurés en local.

Lancement :
    python -m pytest tests/test_optimisations.py -v
"""

import os
import threading
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from ballistix import core, kraken, monitor
from ballistix.core import (
    CRUCIAL_REG_DIRECT_B,
    CRUCIAL_REG_DIRECT_G,
    CRUCIAL_REG_DIRECT_R,
    CrucialStick,
    bswap16,
)


# ═══════════════════════════════════════════════════════════════
# OPT 4 — trame SMBus combinée i2c_rdwr
# ═══════════════════════════════════════════════════════════════

class WireBus:
    """Bus legacy (2 ioctl) qui reconstitue le flux d'octets sur le fil."""

    def __init__(self):
        self.ioctls = []
        self._reg = None
        self.wire = []            # liste de (adresse, octets)

    def write_word_data(self, addr, cmd, val):
        # smbus2 envoie le mot en little-endian : [cmd, LSB, MSB]
        self.ioctls.append(("write_word_data", addr, cmd, val))
        self._reg = bswap16(val)      # registre réel (le stick pré-swappe)
        self.wire.append((addr, bytes([cmd, val & 0xFF, (val >> 8) & 0xFF])))

    def write_byte_data(self, addr, cmd, val):
        self.ioctls.append(("write_byte_data", addr, cmd, val))
        self.wire.append((addr, bytes([cmd, val & 0xFF])))

    def write_block_data(self, addr, cmd, data):
        self.ioctls.append(("write_block_data", addr, cmd, tuple(data)))
        self.wire.append((addr, bytes([cmd, len(data), *data])))

    def read_byte_data(self, addr, cmd):
        self.ioctls.append(("read_byte_data", addr, cmd))
        return 0


class RdwrBus(WireBus):
    """Bus moderne : expose ``i2c_rdwr`` (smbus2) comme le vrai SMBus."""

    def __init__(self, fail=False):
        super().__init__()
        self.fail = fail
        self.rdwr_calls = []

    def i2c_rdwr(self, *msgs):
        self.rdwr_calls.append(msgs)
        if self.fail:
            raise OSError("I2C_RDWR refusé par le contrôleur")
        self.ioctls.append(("i2c_rdwr", len(msgs)))
        for msg in msgs:
            self.wire.append((msg.addr, bytes(msg)))


def _make_stick(bus):
    stick = CrucialStick(bus, 0x30, 0, version="Test")
    return stick


# Message « registre » et message « bloc » attendus sur le fil.
REG_MSG = bytes([0x00, 0x83, 0x00])          # cmd 0x00 + 0x8300 big-endian
BLOCK_MSG = bytes([0x03, 0x08, *([0x11] * 8)])


def test_combined_write_block_uses_one_rdwr_with_two_messages():
    """``write_block`` combiné : 1 ioctl = 2 messages (registre + bloc)."""
    bus = RdwrBus()
    stick = _make_stick(bus)
    stick.write_block(0x8300, bytes([0x11] * 8))

    assert len(bus.rdwr_calls) == 1
    msgs = bus.rdwr_calls[0]
    assert len(msgs) == 2
    assert [m.addr for m in msgs] == [0x30, 0x30]
    assert bytes(msgs[0]) == REG_MSG
    assert bytes(msgs[1]) == BLOCK_MSG
    assert stick.ioctl_count == 1, "1 ioctl au lieu de 2"


def test_legacy_write_block_still_uses_two_ioctls_without_i2c_rdwr():
    """Bus sans ``i2c_rdwr`` (ou smbus2 absent) : ancien chemin inchangé."""
    bus = WireBus()
    stick = _make_stick(bus)
    stick.write_block(0x8300, bytes([0x11] * 8))

    assert [op[0] for op in bus.ioctls] == ["write_word_data",
                                            "write_block_data"]
    assert stick.ioctl_count == 2
    # Même flux d'octets sur le fil que le chemin combiné.
    assert [data for _addr, data in bus.wire] == [REG_MSG, BLOCK_MSG]


def test_combined_frame_costs_three_ioctls_instead_of_six():
    """Preuve du gain : une trame de couleurs = 3 ioctl (6 avant)."""
    legacy_bus = WireBus()
    legacy = _make_stick(legacy_bus)
    legacy.write_colors([(1, 2, 3)] * 8)      # amorce le mode statique
    legacy_bus.ioctls.clear()
    legacy.ioctl_count = 0
    legacy.write_colors([(10, 20, 30)] * 8)

    modern_bus = RdwrBus()
    modern = _make_stick(modern_bus)
    modern.write_colors([(1, 2, 3)] * 8)
    modern_bus.rdwr_calls.clear()
    modern.ioctl_count = 0
    modern.write_colors([(10, 20, 30)] * 8)

    assert len(legacy_bus.ioctls) == 6, "chemin historique : 2 ioctl × 3 canaux"
    assert len(modern_bus.rdwr_calls) == 3, "chemin combiné : 1 ioctl × 3 canaux"
    assert modern.ioctl_count == 3
    assert legacy.ioctl_count == 6
    # Même contenu de blocs sur le fil (R, G, B) dans les deux chemins.
    legacy_blocks = [d for _a, d in legacy_bus.wire]
    modern_blocks = [d for _a, d in modern_bus.wire]
    assert legacy_blocks == modern_blocks


def test_combined_write_falls_back_on_error_and_disables_after_failures():
    """Échec de la transaction combinée → repli, puis désactivation définitive."""
    bus = RdwrBus(fail=True)
    stick = _make_stick(bus)
    stick.write_block(0x8300, bytes([0x11] * 8))

    # 1er échec : la trame part quand même par l'ancien chemin.
    assert stick._combined_ok is True
    assert [op[0] for op in bus.ioctls] == ["write_word_data",
                                            "write_block_data"]
    assert [d for _a, d in bus.wire] == [REG_MSG, BLOCK_MSG]
    assert stick.ioctl_count == 2

    # 2e échec : le chemin combiné est abandonné (plus d'essai inutile).
    stick.write_block(0x8300, bytes([0x11] * 8))
    assert stick._combined_ok is False
    attempts = len(bus.rdwr_calls)

    bus.ioctls.clear()
    bus.wire.clear()
    stick.write_block(0x8300, bytes([0x11] * 8))
    assert len(bus.rdwr_calls) == attempts, "plus aucune tentative combinée"
    assert [d for _a, d in bus.wire] == [REG_MSG, BLOCK_MSG]


def test_combined_can_be_disabled_by_env(monkeypatch):
    """Interrupteur d'exploitation : BXRGB_SMBUS_COMBINED=0 → chemin historique."""
    monkeypatch.setenv("BXRGB_SMBUS_COMBINED", "0")
    assert core._combined_enabled() is False
    monkeypatch.setenv("BXRGB_SMBUS_COMBINED", "1")
    assert core._combined_enabled() is True
    monkeypatch.delenv("BXRGB_SMBUS_COMBINED", raising=False)
    assert core._combined_enabled() is True


def test_combined_frame_keeps_atomicity_under_concurrent_writer():
    """Le verrou d'E/S protège aussi la trame combinée (3 canaux d'affilée)."""
    bus = RdwrBus()
    stick = _make_stick(bus)
    stick.write_colors([(1, 1, 1)] * 8)
    bus.rdwr_calls.clear()

    stop = threading.Event()

    def brightness_writer():
        while not stop.is_set():
            stick.set_brightness(120)

    writer = threading.Thread(target=brightness_writer)
    writer.start()
    try:
        for _ in range(15):
            stick.write_colors([(10, 20, 30)] * 8)
    finally:
        stop.set()
        writer.join(timeout=2.0)

    # La séquence des blocs R/G/B est ininterrompue (aucune écriture
    # « registre » d'une autre opération entre deux canaux d'une même trame).
    blocks = []
    for msgs in bus.rdwr_calls:
        # msg 1 = [cmd=0x00, reg_hi, reg_lo] (registre big-endian sur le fil)
        blocks.append(int.from_bytes(bytes(msgs[0])[1:3], "big"))
    expected = [CRUCIAL_REG_DIRECT_R, CRUCIAL_REG_DIRECT_G,
                CRUCIAL_REG_DIRECT_B]
    assert len(blocks) >= 45
    assert blocks == expected * (len(blocks) // 3), \
        "trame combinée entrecoupée par une autre écriture SMBus"


# ═══════════════════════════════════════════════════════════════
# OPT 5 — rendu : cache de la couche statique + compress_level=1
# ═══════════════════════════════════════════════════════════════

OPTION_SETS = [
    ["cpu", "gpu", "ram", "vram", "disks", "liquid"],
    ["cpu", "ram", "liquid"],
    ["gpu", "vram", "disks"],
    ["liquid"],
    [],
]
LAYOUTS = ("classic", "duo", "rings")
PALETTES = ("data_center", "overclock", "fluid_flow", "graphite", "amber")


def _pixels(layout, palette, options, use_cache, stats=None, now="12:34"):
    """Pixels d'un rendu, avec ou sans la couche de cache de textes."""
    stats = stats if stats is not None else monitor.THEME_SAMPLE_STATS
    pal = monitor.PALETTES[palette]
    img = Image.new("RGB", monitor.SCREEN_SIZE, pal.bg)
    raw = ImageDraw.Draw(img)
    draw = monitor._CachedDraw(raw) if use_cache else raw
    monitor.RENDERERS[layout](draw, pal, stats, list(options),
                              monitor._time_text(now, None))
    return img.tobytes()


def test_text_cache_render_is_pixel_identical_all_combos():
    """Le cache de textes ne change AUCUN pixel (toutes combinaisons)."""
    for layout in LAYOUTS:
        for palette in PALETTES:
            for options in OPTION_SETS:
                monitor._text_cache_clear()
                for _ in range(3):        # promeut les textes récurrents
                    cached = _pixels(layout, palette, options, use_cache=True)
                direct = _pixels(layout, palette, options, use_cache=False)
                assert cached == direct, f"pixels différents : {layout}/{palette}/{options}"


def test_render_monitoring_image_pixels_match_direct_and_use_compress_level_1(
        tmp_path, monkeypatch):
    """L'image enregistrée reste identique au pixel, écrite en ``compress_level=1``."""
    if not monitor.monitor_available():
        pytest.skip("Pillow/psutil indisponibles")
    saved_kwargs = []
    real_save = Image.Image.save

    def spy_save(self, fp, format=None, **kwargs):
        saved_kwargs.append(dict(kwargs))
        return real_save(self, fp, format=format, **kwargs)

    monkeypatch.setattr(Image.Image, "save", spy_save)

    out = tmp_path / "frame.png"
    assert monitor.render_monitoring_image(
        monitor.THEME_SAMPLE_STATS, str(out), palette="overclock",
        layout="duo", options=["cpu", "ram", "liquid"],
        now=monitor.THUMB_NOW)

    assert saved_kwargs and saved_kwargs[-1].get("compress_level") == 1, \
        "la sauvegarde PNG doit utiliser compress_level=1"

    # Pixels identiques au rendu direct (sans cache) enregistré sans option.
    reference = tmp_path / "reference.png"
    monitor._text_cache_clear()
    img = Image.new("RGB", monitor.SCREEN_SIZE, monitor.PALETTES["overclock"].bg)
    monitor.RENDERERS["duo"](
        ImageDraw.Draw(img), monitor.PALETTES["overclock"],
        monitor.THEME_SAMPLE_STATS, ["cpu", "ram", "liquid"],
        monitor._time_text(monitor.THUMB_NOW, None))
    real_save(img, str(reference), "PNG")

    with Image.open(out) as got, Image.open(reference) as exp:
        assert got.convert("RGB").tobytes() == exp.convert("RGB").tobytes()


def test_text_cache_avoids_re_rasterising_static_labels(monkeypatch):
    """Preuve d'usage du cache : 2ᵉ rendu sans rastérisation des libellés fixes."""
    from PIL import ImageFont

    counter = {"n": 0}
    real = ImageFont.FreeTypeFont.getmask2

    def counting(self, *args, **kwargs):
        counter["n"] += 1
        return real(self, *args, **kwargs)

    monkeypatch.setattr(ImageFont.FreeTypeFont, "getmask2", counting)
    monitor._text_cache_clear()

    # 1er rendu : rastérise tout ; 2e : promeut les textes récurrents ;
    # 3e : ne rastérise plus que les valeurs dynamiques.
    _pixels("duo", "overclock", ["cpu", "ram", "liquid"], use_cache=True)
    first = counter["n"]
    _pixels("duo", "overclock", ["cpu", "ram", "liquid"], use_cache=True)
    _pixels("duo", "overclock", ["cpu", "ram", "liquid"], use_cache=True)
    mark = counter["n"]
    _pixels("duo", "overclock", ["cpu", "ram", "liquid"], use_cache=True)
    warm = counter["n"] - mark

    direct_mark = counter["n"]
    _pixels("duo", "overclock", ["cpu", "ram", "liquid"], use_cache=False)
    direct = counter["n"] - direct_mark

    assert first > 0
    assert warm < first, "le 3ᵉ rendu doit réutiliser les sprites en cache"
    assert warm <= first // 2
    assert direct == first, "sans cache, chaque rendu rastérise tout"


def test_text_cache_stays_bounded_with_dynamic_values():
    """Les valeurs dynamiques ne remplissent pas le cache indéfiniment."""
    monitor._text_cache_clear()
    base = dict(monitor.THEME_SAMPLE_STATS)
    for i in range(120):
        stats = dict(base)
        stats["cpu_temp"] = 30.0 + i * 0.7
        stats["cpu_percent"] = (i % 100) + 0.5
        _pixels("duo", "overclock", ["cpu", "ram"], use_cache=True, stats=stats)
        assert len(monitor._TEXT_RASTER_CACHE) <= monitor._TEXT_CACHE_MAX
        assert len(monitor._TEXT_METRIC_CACHE) <= monitor._TEXT_CACHE_MAX
        assert len(monitor._TEXT_SEEN) <= monitor._TEXT_SEEN_MAX
    # Les libellés fixes (titre, « CPU », « RAM »…) sont bien en cache, mais
    # pas les 120 valeurs qui n'apparaissent qu'une fois.
    assert 1 <= len(monitor._TEXT_RASTER_CACHE) <= 80, \
        f"cache pollué par les valeurs : {len(monitor._TEXT_RASTER_CACHE)}"


def test_render_is_deterministic_with_cache(tmp_path):
    """Deux rendus successifs (cache chaud) produisent le même PNG au pixel."""
    if not monitor.monitor_available():
        pytest.skip("Pillow/psutil indisponibles")
    monitor._text_cache_clear()
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    for path in (a, b):
        assert monitor.render_monitoring_image(
            monitor.THEME_SAMPLE_STATS, str(path), palette="graphite",
            layout="rings", options=["cpu", "gpu", "liquid"],
            now=monitor.THUMB_NOW)
    with Image.open(a) as ia, Image.open(b) as ib:
        assert ia.convert("RGB").tobytes() == ib.convert("RGB").tobytes()


# ═══════════════════════════════════════════════════════════════
# Point d'injection liquidctl (préparation du futur binaire Rust)
# ═══════════════════════════════════════════════════════════════

def test_liquidctl_subprocess_is_isolated_in_run_cmd():
    """Tous les appels liquidctl passent par ``_run_cmd`` (point d'injection unique).

    Le remplacement futur par un binaire natif doit être une simple
    substitution : aucun appel ``subprocess`` ne doit exister ailleurs.
    """
    source = Path(kraken.__file__).read_text(encoding="utf-8")
    assert source.count("subprocess.run(") == 1, \
        "un seul subprocess.run, dans _run_cmd"
    assert 'def _run_cmd(args, timeout=CMD_TIMEOUT):' in source
    # Toutes les commandes liquidctl sont construites avec LIQUIDCTL_CMD et
    # exécutées via _run_cmd.
    assert source.count("_run_cmd(") >= 7
