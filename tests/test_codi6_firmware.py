#!/usr/bin/env python3
"""Tests du firmware CODI6 — le VRAI code, exécuté sur l'hôte.

Il n'y a ni CODI6 ni avr-gcc ici, mais ``g++`` suffit : le harnais
``tests/firmware/host_main.cpp`` compile **le sketch réel**
(``firmware/codi6/codi6.ino`` + ``state.h`` + ``effects.h``) contre les stubs
``tests/firmware/stubs/*.h`` (Arduino/FastLED/EEPROM) et l'expose en ligne de
commande :

  * ``--parse``  : le chemin complet ``readSerial()`` → ``handle_line()``,
    donc le PARSEUR réel (et pas un miroir Python qui pourrait diverger) ;
  * ``--render`` : le RENDU réel, trame par trame — on mesure la cadence
    réelle des animations au lieu de la relire dans un commentaire ;
  * ``--eeprom`` : ``stateSaveEeprom()`` / ``stateLoadEeprom()``.

Ce que ces tests couvrent (défauts relevés sur le boîtier) :

  1. **tous les champs du protocole v2 sont acceptés par le parseur** —
     en particulier ``CH 2 BRIGHT 41``, la ligne qui répondait
     ``ERR UNKNOWN_CMD`` (le parseur l'acceptait déjà : c'était le LIEN qui
     perdait des octets pendant un ``show()``, cf.
     ``firmware/codi6/codi6.ino:CODI6_QUIET_MS`` et
     ``ballistix/codi6.py:_run_commands``) ;
  2. **la cadence de l'incandescence** : aucune composante à la cadence des
     trames (le scintillement piloté par un compteur de trames clignotait à
     12,5 Hz à 25 i/s, indépendamment de ``speed``), périodes de l'ordre de
     la seconde, image figée à ``speed = 0`` ;
  3. **``depth`` est bien le plancher** de luminosité (``depth = 100`` →
     image constante, ``depth = 0`` → pleine amplitude).

Lancement :
    python -m pytest tests/test_codi6_firmware.py -v
"""

import math
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIRMWARE_DIR = ROOT / "firmware" / "codi6"
STUBS_DIR = Path(__file__).resolve().parent / "firmware" / "stubs"
HOST_MAIN = Path(__file__).resolve().parent / "firmware" / "host_main.cpp"

FPS = 25.0                      # cadence par défaut du firmware
FRAME = 1.0 / FPS               # 40 ms


# ═══════════════════════════════════════════════════════════════
# Harnais : compilation du sketch réel
# ═══════════════════════════════════════════════════════════════

@pytest.fixture(scope="session")
def codi6host(tmp_path_factory):
    """Compile ``tests/firmware/host_main.cpp`` (une fois par session)."""
    if shutil.which("g++") is None:
        pytest.skip("g++ absent : le harnais hôte du firmware n'est pas compilable")
    assert (FIRMWARE_DIR / "codi6.ino").is_file()
    exe = tmp_path_factory.mktemp("codi6host") / "codi6host"
    proc = subprocess.run(
        ["g++", "-std=c++11", "-I", str(STUBS_DIR), str(HOST_MAIN),
         "-o", str(exe)],
        capture_output=True, text=True)
    assert proc.returncode == 0, (
        "compilation du harnais hôte échouée :\n"
        + proc.stdout + proc.stderr)
    return exe


def parse(codi6host, *lines):
    """Passe des lignes au parseur RÉEL ; retourne ``{ligne: réponse}``."""
    proc = subprocess.run(
        [str(codi6host), "--parse"],
        input="\n".join(lines) + "\n",
        capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    replies = {}
    for row in proc.stdout.splitlines():
        sent, _, reply = row.partition("\t")
        replies[sent] = reply
    return replies


def parse_one(codi6host, line):
    """Réponse du parseur réel à UNE ligne."""
    return parse(codi6host, line)[line]


def state_of(codi6host, line, *before):
    """Envoie ``before`` puis ``line``, et décode le ``STATE`` final."""
    replies = parse(codi6host, *(list(before) + [line, "STATE"]))
    state = replies["STATE"]
    assert state.startswith("STATE "), state
    return state, replies[line]


def render(codi6host, *, anim=3, palette=0, speed=50, depth=30, bright=60,
           leds=18, frames=250, watch="0,1,2,5,9,17"):
    """Rend ``frames`` trames du canal 1 ; retourne ``[trame][LED]``."""
    proc = subprocess.run(
        [str(codi6host), "--render",
         "--anim", str(anim), "--palette", str(palette),
         "--speed", str(speed), "--depth", str(depth),
         "--bright", str(bright), "--leds", str(leds),
         "--frames", str(frames), "--leds-out", str(watch)],
        capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    rows = []
    for row in proc.stdout.splitlines():
        values = [int(v) for v in row.split()]
        rows.append(values[1:])          # on jette le numéro de trame
    assert len(rows) == frames
    return rows


def columns(rows):
    """``[[trame…] par LED]`` — transposée de ``render()``."""
    return [list(col) for col in zip(*rows)]


def nyquist(series):
    """Amplitude crête-à-crête de la composante à la CADENCE DES TRAMES.

    Une suite qui alterne d'une trame à l'autre (le clignotement à 12,5 Hz
    du scintillement piloté par le compteur de trames) donne ici une valeur
    égale à sa pleine alternance ; une suite lisse donne ~0.
    """
    n = len(series)
    mean = sum(series) / n
    acc = sum(((-1) ** i) * (value - mean) for i, value in enumerate(series))
    return abs(acc) * 2.0 / n


def dominant_periods(series, top=3):
    """Périodes (s) des principales composantes, par transformée de Fourier."""
    n = len(series)
    mean = sum(series) / n
    centered = [v - mean for v in series]
    spectrum = []
    for k in range(1, n // 2):
        re = sum(centered[i] * math.cos(2 * math.pi * k * i / n)
                 for i in range(n))
        im = sum(centered[i] * math.sin(2 * math.pi * k * i / n)
                 for i in range(n))
        amplitude = math.hypot(re, im) * 2.0 / n
        frequency = k * FPS / n
        if frequency > 0:
            spectrum.append((amplitude, frequency))
    spectrum.sort(reverse=True)
    picked = []
    for amplitude, frequency in spectrum:
        if any(abs(frequency - f) < 0.15 for _, f in picked):
            continue
        picked.append((amplitude, frequency))
        if len(picked) == top:
            break
    return [(amplitude, 1.0 / frequency) for amplitude, frequency in picked]


# ═══════════════════════════════════════════════════════════════
# 1. Le parseur réel accepte TOUS les champs du protocole v2
# ═══════════════════════════════════════════════════════════════

def test_bright_41_est_accepte_par_le_parseur(codi6host):
    """La ligne du rapport de terrain : ``CH 2 BRIGHT 41``.

    Le parseur répond ``OK CH 2 BRIGHT 41`` (et non ``ERR UNKNOWN_CMD``) :
    le défaut n'était donc PAS dans la table de parsing — il était dans la
    lecture série (octets perdus pendant un ``show()``, voir
    ``test_la_fenetre_de_rendu_est_interdite_pendant_une_rafale``).
    """
    reply = parse_one(codi6host, "CH 2 BRIGHT 41")
    assert reply == "OK CH 2 BRIGHT 41"
    assert not reply.startswith("ERR")


@pytest.mark.parametrize("field,value,expected", [
    ("LEDS", "18", "OK CH 2 LEDS 18"),
    ("ANIM", "incandescence", "OK CH 2 ANIM 3"),
    ("ANIM", "3", "OK CH 2 ANIM 3"),
    ("ANIM", "scroll", "OK CH 2 ANIM 4"),
    ("PALETTE", "feu", "OK CH 2 PALETTE 4"),
    ("PALETTE", "2", "OK CH 2 PALETTE 2"),
    ("DEPTH", "30", "OK CH 2 DEPTH 30"),
    ("COLOR", "255,80,0", "OK CH 2 COLOR"),
    ("COLOR2", "255,0,0", "OK CH 2 COLOR2"),
    ("SPEED", "50", "OK CH 2 SPEED 50"),
    ("BRIGHT", "41", "OK CH 2 BRIGHT 41"),
    ("BRIGHT", "0", "OK CH 2 BRIGHT 0"),
    ("BRIGHT", "100", "OK CH 2 BRIGHT 100"),
    ("DIR", "fwd", "OK CH 2 DIR fwd"),
    ("DIR", "rev", "OK CH 2 DIR rev"),
    ("DIR", "bounce", "OK CH 2 DIR bounce"),
    ("MODE", "fire", "OK CH 2 MODE 5"),
])
def test_tous_les_champs_du_protocole_sont_acceptes(codi6host, field, value,
                                                    expected):
    """Chaque champ du protocole v2 : réponse ``OK`` ET état relisible."""
    reply = parse_one(codi6host, f"CH 2 {field} {value}")
    assert reply == expected, f"CH 2 {field} {value} → {reply}"
    assert not reply.startswith("ERR"), f"CH 2 {field} {value} → {reply}"


def test_aucun_champ_du_protocole_ne_repond_unknown_cmd(codi6host):
    """Balayage exhaustif : aucun champ connu ne doit tomber en ERR."""
    fields = [
        ("LEDS", "18"), ("ANIM", "pulse"), ("PALETTE", "arcenciel"),
        ("DEPTH", "30"), ("COLOR", "255,80,0"), ("COLOR2", "0,255,0"),
        ("SPEED", "50"), ("BRIGHT", "41"), ("DIR", "bounce"),
        ("MODE", "rainbow"),
    ]
    lines = [f"CH 1 {name} {value}" for name, value in fields]
    replies = parse(codi6host, *lines)
    for line in lines:
        reply = replies[line]
        assert reply.startswith("OK "), f"{line} → {reply}"


def test_le_protocole_est_insensible_a_la_casse_et_aux_espaces(codi6host):
    """``ch 2 bright 41`` et les espaces multiples valent la majuscule."""
    assert parse_one(codi6host, "ch 2 bright 41") == "OK CH 2 BRIGHT 41"
    assert parse_one(codi6host, "CH   2   BRIGHT   41") == "OK CH 2 BRIGHT 41"
    assert parse_one(codi6host, "  CH 2 Anim InCandEscence  ") == \
        "OK CH 2 ANIM 3"


def test_state_relit_tout_ce_que_le_daemon_ecrit(codi6host):
    """Le readback : chaque champ écrit revient dans ``STATE`` (format v2)."""
    lines = [
        "CH 2 LEDS 18", "CH 2 ANIM incandescence", "CH 2 PALETTE feu",
        "CH 2 COLOR 10,20,30", "CH 2 COLOR2 40,50,60",
        "CH 2 SPEED 50", "CH 2 BRIGHT 41", "CH 2 DIR bounce",
        "CH 2 DEPTH 12", "GLOBAL FPS 30",
    ]
    replies = parse(codi6host, *(lines + ["STATE"]))
    for line in lines:
        assert replies[line].startswith("OK "), f"{line} → {replies[line]}"
    state = replies["STATE"]
    assert state.endswith("FPS=30")
    body = state[len("STATE "):-len("FPS=30")]
    channels = dict(part.split(":", 1) for part in body.split(";") if part)
    assert channels["2"] == ("18,incandescence,feu,10,20,30,40,50,60,"
                            "50,41,bounce,12")
    # 13 champs par canal, 6 canaux : le format que decode parse_state_line().
    assert len(channels) == 6
    assert all(len(ch.split(",")) == 13 for ch in channels.values())


def test_champs_inconnus_et_valeurs_hors_bornes(codi6host):
    """Les refus restent des refus (aucune régression du parseur)."""
    assert parse_one(codi6host, "CH 2 BRIGHTNESS 41") == "ERR UNKNOWN_CMD"
    assert parse_one(codi6host, "CH 2 FOO 1") == "ERR UNKNOWN_CMD"
    assert parse_one(codi6host, "FOO") == "ERR UNKNOWN_CMD"
    assert parse_one(codi6host, "CH 9 BRIGHT 41") == "ERR BAD_CH"
    assert parse_one(codi6host, "CH 0 BRIGHT 41") == "ERR BAD_CH"
    assert parse_one(codi6host, "CH X BRIGHT 41") == "ERR BAD_CH"
    assert parse_one(codi6host, "CH 2 BRIGHT 101") == "ERR BAD_VALUE"
    assert parse_one(codi6host, "CH 2 BRIGHT") == "ERR BAD_VALUE"
    assert parse_one(codi6host, "CH 2 DIR sideways") == "ERR BAD_VALUE"
    assert parse_one(codi6host, "CH 2 COLOR 1,2") == "ERR BAD_VALUE"
    assert parse_one(codi6host, "GLOBAL FPS 99") == "ERR BAD_VALUE"
    assert parse_one(codi6host, "X" * 96) == "ERR TOO_LONG"


def test_quota_de_leds_partage_est_applique(codi6host):
    """La somme des canaux ne dépasse jamais le quota (192).

    Les canaux 1..4 déclarent 18 LED par défaut (72) : les connecteurs
    libres 5 et 6 se partagent les 120 restantes.
    """
    replies = parse(codi6host, "CH 5 LEDS 90", "CH 6 LEDS 30",
                    "CH 6 LEDS 31", "CH 5 LEDS 91")
    assert replies["CH 5 LEDS 90"] == "OK CH 5 LEDS 90"
    assert replies["CH 6 LEDS 30"] == "OK CH 6 LEDS 30"   # 72+90+30 = 192
    assert replies["CH 6 LEDS 31"] == "ERR BAD_VALUE"     # 193 > 192
    assert replies["CH 5 LEDS 91"] == "ERR BAD_VALUE"     # borne d'UN canal (90)


def test_eeprom_aller_retour(codi6host):
    """``stateSaveEeprom``/``stateLoadEeprom`` : 13 champs + fps relus."""
    proc = subprocess.run([str(codi6host), "--eeprom"],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == (
        "saved=1 loaded=1 anim=3 bright=41 depth=12 palette=4 speed=50 fps=30"), \
        proc.stdout


# ═══════════════════════════════════════════════════════════════
# 2. Cadence de l'incandescence : jamais la cadence des trames
# ═══════════════════════════════════════════════════════════════

@pytest.mark.parametrize("speed,depth", [(50, 30), (50, 0), (0, 0), (0, 30),
                                         (100, 0)])
def test_incandescence_sans_composante_a_la_cadence_des_trames(codi6host,
                                                               speed, depth):
    """Aucune alternance trame à trame (le clignotement à 12,5 Hz).

    Avant correction, le scintillement était piloté par le compteur de
    trames : ``sin8((fxFrame << 7) + h3)`` vaut ``sin8(h3)`` une trame sur
    deux et son complément l'autre ⇒ une onde carrée à la moitié de la
    cadence des trames, d'amplitude ~20 % de la plage, Y COMPRIS à
    ``speed = 0``. On mesure ici la composante de Nyquist des niveaux
    réellement rendus.
    """
    rows = render(codi6host, speed=speed, depth=depth,
                  watch="2,6,10,17", frames=250)
    for index, series in enumerate(columns(rows)):
        span = max(series) - min(series)
        assert nyquist(series) <= max(1.0, 0.02 * span), (
            f"LED {index}: alternance trame à trame "
            f"{nyquist(series):.2f} sur une plage de {span} "
            f"(speed={speed}, depth={depth})")


def test_incandescence_est_lente_et_organique(codi6host):
    """Périodes mesurées à ``speed = 50`` : ~2,3 s et ~4,6 s (registre RAM)."""
    rows = render(codi6host, speed=50, depth=0, watch="17", frames=750)
    series = columns(rows)[0]
    peaks = dominant_periods(series, top=3)
    leading = peaks[0][1]
    assert 1.5 <= leading <= 3.5, f"période dominante {leading:.2f} s — {peaks}"
    # Le second temps est plus lent encore (deux ondes désynchronisées).
    assert peaks[1][1] >= 3.0, f"second temps {peaks[1][1]:.2f} s — {peaks}"
    # Aucune composante rapide : au-delà de 1,5 Hz, l'énergie doit être
    # marginale (c'est là que se trouvait le clignotement).
    n = len(series)
    mean = sum(series) / n
    centered = [v - mean for v in series]
    total = 0.0
    fast = 0.0
    for k in range(1, n // 2):
        re = sum(centered[i] * math.cos(2 * math.pi * k * i / n)
                 for i in range(n))
        im = sum(centered[i] * math.sin(2 * math.pi * k * i / n)
                 for i in range(n))
        power = (re * re + im * im)
        total += power
        if k * FPS / n > 1.5:
            fast += power
    assert total > 0
    assert fast / total < 0.05, f"{100 * fast / total:.1f} % de l'énergie > 1,5 Hz"


def test_incandescence_est_figee_a_vitesse_zero(codi6host):
    """``speed = 0`` = image FIGÉE (l'incrément de phase est nul).

    C'est la seconde moitié du symptôme : même sans scintillement,
    l'incrément plancher ``16 + speed·112/100`` faisait tourner l'onde en
    ~10 s alors que l'utilisateur avait réglé la vitesse à 0.
    """
    rows = render(codi6host, speed=0, depth=30, watch="0,1,5,17", frames=125)
    for index, series in enumerate(columns(rows)):
        assert len(set(series)) == 1, (
            f"LED {index} bouge encore à speed=0 : {sorted(set(series))}")


def test_incandescence_garde_une_phase_par_led(codi6host):
    """Doctrine : chaque LED a sa propre phase/amplitude (jamais uniforme)."""
    rows = render(codi6host, speed=0, depth=30, palette=0,
                  watch=",".join(str(i) for i in range(18)), frames=5)
    levels = rows[0]
    assert len(set(levels)) >= 8, f"niveaux trop uniformes : {levels}"
    # … et aucune LED n'est éteinte (plancher `depth`).
    assert min(levels) > 0, f"une LED est noire : {levels}"


def test_les_autres_animations_ne_sont_pas_cassees(codi6host):
    """``static`` ne bouge pas, ``pulse`` respire, ``scroll`` défile."""
    still = render(codi6host, anim=1, palette=3, speed=50, frames=40,
                   watch="0,9,17")
    for series in columns(still):
        assert len(set(series)) == 1, series

    pulse = render(codi6host, anim=2, palette=3, speed=50, frames=250,
                   watch="9")
    series = columns(pulse)[0]
    assert max(series) - min(series) > 10, series[:10]
    assert nyquist(series) <= 2.0, nyquist(series)

    scroll = render(codi6host, anim=4, palette=3, speed=50, frames=40,
                    watch="0,9,17")
    first = [row[0] for row in scroll]
    assert len(set(first)) > 5, first[:10]


# ═══════════════════════════════════════════════════════════════
# 3. `depth` = plancher de luminosité (ni inversé, ni décoratif)
# ═══════════════════════════════════════════════════════════════

def test_depth_100_fige_la_luminosite(codi6host):
    """``depth = 100`` → ``low = 255`` → plus aucune amplitude."""
    rows = render(codi6host, speed=50, depth=100, watch="0,1,17", frames=125)
    for index, series in enumerate(columns(rows)):
        assert len(set(series)) == 1, f"LED {index} varie encore : {series[:8]}"


def test_depth_0_donne_toute_l_amplitude(codi6host):
    """``depth = 0`` → plancher nul → la plage la plus large."""
    large = columns(render(codi6host, speed=50, depth=0, watch="17",
                           frames=250))[0]
    small = columns(render(codi6host, speed=50, depth=60, watch="17",
                           frames=250))[0]
    assert max(large) - min(large) > max(small) - min(small)


def test_depth_est_le_plancher_de_luminosite(codi6host):
    """Le minimum observé monte avec ``depth`` (jamais l'inverse)."""
    mins = []
    for depth in (0, 30, 60):
        series = columns(render(codi6host, speed=50, depth=depth,
                                watch="9", frames=250))[0]
        mins.append(min(series))
    assert mins == sorted(mins), f"plancher non croissant : {mins}"
    assert mins[0] < mins[1] < mins[2], mins


# ═══════════════════════════════════════════════════════════════
# 4. Le lien série ne peut plus garbler une commande (défaut 1)
# ═══════════════════════════════════════════════════════════════

def test_la_fenetre_de_rendu_est_interdite_pendant_une_rafale():
    """Le firmware refuse de rendre tant que le lien vient de parler.

    FastLED (AVR) coupe les interruptions pendant TOUT le bit-bang d'une
    bande (~30 µs/LED) : ~2,2 ms pour les 4 canaux câblés, alors que
    l'ATmega328P n'a qu'un tampon RX de 2 octets et qu'un octet arrive
    toutes les 87 µs à 115200 bauds. Sans cette fenêtre de silence, la
    ligne en vol est tronquée et le firmware répond ``ERR UNKNOWN_CMD`` à
    une commande valide. On vérifie ici que la garde est bien présente
    dans le sketch (le reste est du temps réel, non simulable sur l'hôte).
    """
    source = (FIRMWARE_DIR / "codi6.ino").read_text(encoding="utf-8")
    assert "CODI6_QUIET_MS" in source
    assert "lastSerialAt" in source
    # L'horodatage est bien mis à jour à CHAQUE octet reçu…
    read_serial = source.split("void readSerial()", 1)[1]
    assert "lastSerialAt = millis();" in read_serial.split("void setup()", 1)[0]
    # … et la boucle de rendu le consulte avant de lancer un `show()`.
    loop_body = source.split("void loop()", 1)[1]
    assert "millis() - lastSerialAt" in loop_body
    assert "CODI6_QUIET_MS" in loop_body
    # Le compteur de trames (qui injectait la cadence dans la lumière) a
    # disparu du CODE du modèle d'effet (les commentaires, eux, expliquent
    # le défaut corrigé).
    effects = (FIRMWARE_DIR / "effects.h").read_text(encoding="utf-8")
    code = "\n".join(line.split("//", 1)[0]
                     for line in effects.splitlines())
    assert "fxFrame" not in code
    assert "effectsTick" not in source
