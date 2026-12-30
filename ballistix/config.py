#!/usr/bin/env python3
"""
ballistix/config.py — Configuration persistante pour Ballistix RGB Controller.

Stocke les devices manuels, couleurs, luminosité et préférences UI
dans ~/.config/ballistix/config.json (format JSON).
La configuration survit aux redémarrages du service.
"""

import copy
import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .effects import MODE_IDS, normalize_params
from .monitor import normalize_timezone
from .runner import clamp_framerate, clamp_refresh, clamp_speed

CONFIG_DIR = Path.home() / ".config" / "ballistix"
CONFIG_FILE = CONFIG_DIR / "config.json"
BACKUP_DIR = CONFIG_DIR / "backups"
MAX_BACKUPS = 5

# ── Référence persistée (sémantique Save / Cancel) ───────────────────
# config.json représente la RÉFÉRENCE : le dernier état figé par
# « Enregistrer » (POST /api/save). Les modifications appliquées au
# matériel en temps réel ne touchent JAMAIS ce fichier tant qu'un Save
# n'a pas été demandé.
DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 5,
    "metadata": {
        "created": None,  # Set on first save
        "updated": None,  # Set on each save
    },
    "sticks": [],
    "stick_order": [],  # ["bus:0xaddr", ...] ordre des sticks
    "manual_devices": [],  # [{"bus": int, "addr": int}, ...] pour --add-device
    "colors": {},          # {"stick_id": [[R,G,B], ...], ...}
    "brightness": 255,
    # ── Section LUMIÈRE (canonique, schéma ≥ 4) ──────────────────
    # Couche persistable de l'état d'éclairage : mode ("static" ou id
    # d'effet), état marche/arrêt, réglages et paramètres d'effet. Les
    # frames d'animation ne sont JAMAIS écrites ici (couche transitoire).
    "lighting": {
        "mode": "static",   # "static" | "incandescence" | "rainbow"
        "running": False,    # moteur d'animation actif ?
        "speed": 1.0,        # 0.1–10.0
        "framerate": 30,     # 1–30 fps de rendu
        "refresh": 20,       # 1–30 écritures SMBus/sec
        "params": {},        # paramètres spécifiques à l'effet
    },
    # Ancienne section, conservée en MIROIR de rétrocompatibilité
    # (schéma ≤ 3). La lecture est migrée vers `lighting` au chargement.
    "animation": {
        "type": "static",
        "enabled": False,
        "speed": 1.0,
        "framerate": 30,
        "refresh": 20,   # taux d'écriture SMBus en animation (Hz)
    },
    # Réglages Kraken (aucun readback liquidctl : l'état de référence est
    # ici, l'état « courant » vit en mémoire dans ballistix/kraken.py).
    "kraken": {
        "lcd": {
            "brightness": 80,     # 0-100
            "orientation": 0,      # 0/90/180/270
            "mode": "liquid",      # mode d'écran (liquid)
        },
        "display": {
            "mode": None,          # None | "monitor" | "gallery" (thread actif)
            # Rendu = palette × disposition × capteurs.
            # `theme` est conservé comme MIROIR historique de `palette`
            # (rétrocompatibilité) ; la source de vérité est `palette`.
            "theme": "data_center",  # data_center | overclock | fluid_flow | graphite | amber
            "palette": "data_center",
            # Disposition par défaut : « duo » (grand format 2 colonnes).
            "layout": "duo",        # classic | duo | rings
            # Fuseau horaire de l'horloge affichée : nom IANA ("Europe/Paris")
            # ou décalage fixe ("UTC+02:00"). None = heure locale du
            # processus (comportement historique, aucune migration requise).
            "timezone": None,
            "options": ["cpu", "gpu", "ram", "vram", "disks", "liquid"],
            "interval": 10.0,      # secondes entre deux mises à jour (ou "asap")
        },
    },
    # ── Contrôleur ARGB Gelid CODI6 (Arduino UNO CH340) ──────────
    # 6 canaux : 4 câblés (broches Arduino 6, 5, 3, 9 = connecteurs 1 à 4) +
    # 2 connecteurs libres (broches 10, 11 du firmware), ``wired: false`` et
    # prêts à être activés.
    #
    # ``label`` est un libellé PUREMENT « interface » : il est affiché dans
    # l'onglet Boîtier et modifiable depuis l'UI (POST /api/codi6/apply ou
    # /api/codi6/channels), mais il n'existe PAS dans le protocole série —
    # aucun changement de libellé n'envoie quoi que ce soit au MCU.
    # Les libellés par défaut sont NEUTRES (« Connecteur N ») : à l'utilisateur
    # de nommer ses connecteurs selon son câblage réel.
    #
    # MODÈLE MÉMOIRE : QUOTA DE LED TOTAL PARTAGÉ. Il n'y a PAS 48 LEDs
    # réservées par canal : les canaux se partagent ``max_total_leds``
    # (192 par défaut, ``leds[MAX_TOTAL_LEDS]`` du firmware) et chacun
    # possède une tranche DYNAMIQUE (offset = somme des leds précédentes).
    # ``max_leds_per_channel`` (90) est la borne matérielle d'UN canal.
    #
    # Comme pour le Kraken, cette section est la RÉFÉRENCE persistée et
    # l'état « courant » vit en mémoire dans ballistix/codi6.py. Depuis le
    # firmware 2.0.0 le MCU RELIT son état (``STATE``) : le daemon compare
    # l'état réel du boîtier à cette référence et réémet les canaux
    # divergents.
    #
    # MODÈLE D'EFFET : « PALETTE × ANIMATION » (firmware 2.0.0). Un canal
    # n'a plus un `mode` monolithique mais un couple `anim` × `palette`,
    # deux couleurs (``colors``), une vitesse, une luminosité, une
    # direction de défilement et une profondeur ``depth``.
    "codi6": {
        "enabled": True,
        "port": None,          # None = détection auto (VID:PID 1a86:7523)
        "baudrate": 115200,
        "device": {
            "max_channels": 6,
            "max_total_leds": 192,          # quota de LED partagé
            "max_leds_per_channel": 90,     # borne matérielle d'un canal
            "fps": 25,
        },
        "channels": [
            {"id": 1, "label": "Connecteur 1", "pin": 6, "wired": True,
             "leds": 18,
             "effect": {"anim": "incandescence", "palette": "uni",
                        "colors": [[255, 80, 0], [255, 0, 0]],
                        "speed": 50, "brightness": 60,
                        "direction": "fwd", "depth": 30}},
            {"id": 2, "label": "Connecteur 2", "pin": 5, "wired": True,
             "leds": 18,
             "effect": {"anim": "incandescence", "palette": "uni",
                        "colors": [[255, 80, 0], [255, 0, 0]],
                        "speed": 50, "brightness": 60,
                        "direction": "fwd", "depth": 30}},
            {"id": 3, "label": "Connecteur 3", "pin": 3, "wired": True,
             "leds": 18,
             "effect": {"anim": "incandescence", "palette": "uni",
                        "colors": [[255, 80, 0], [255, 0, 0]],
                        "speed": 50, "brightness": 60,
                        "direction": "fwd", "depth": 30}},
            {"id": 4, "label": "Connecteur 4", "pin": 9,
             "wired": True, "leds": 18,
             "effect": {"anim": "incandescence", "palette": "uni",
                        "colors": [[255, 80, 0], [255, 0, 0]],
                        "speed": 50, "brightness": 60,
                        "direction": "fwd", "depth": 30}},
            {"id": 5, "label": "Connecteur 5", "pin": None,
             "wired": False, "leds": 0,
             "effect": {"anim": "off", "palette": "uni",
                        "colors": [[255, 80, 0], [255, 0, 0]],
                        "speed": 50, "brightness": 60,
                        "direction": "fwd", "depth": 30}},
            {"id": 6, "label": "Connecteur 6", "pin": None,
             "wired": False, "leds": 0,
             "effect": {"anim": "off", "palette": "uni",
                        "colors": [[255, 80, 0], [255, 0, 0]],
                        "speed": 50, "brightness": 60,
                        "direction": "fwd", "depth": 30}},
        ],
    },
    # ── Contrôleur ASUS Aura de la carte mère (HID 0b05:18f3) ────
    # Le contrôleur ne renvoie AUCUN état courant : cette section est la
    # RÉFÉRENCE persistée (l'état « courant » vit en mémoire dans
    # ballistix/aura.py). ``mode`` est GLOBAL : en mode dynamique
    # (breathing/cycle/rainbow) il s'applique à TOUS les canaux ; seul
    # ``static`` est ciblable canal par canal.
    #
    # LIMITE STRUCTURANTE : en mode effet, les LED soudées de la carte et
    # les headers RGB 12 V sont UN SEUL canal (canal 0). Les zones ci-dessous
    # reflètent cette réalité : ``kind: board`` (id 0) couvre les deux.
    #
    # ``topology`` n'est JAMAIS promise : elle vaut None tant que le
    # contrôleur ne l'a pas dite (sonde EC B0 → réponse EC 30), puis elle
    # est figée par « Enregistrer ».
    "aura": {
        "enabled": True,
        "device": {"vid": "0b05", "pid": "18f3", "hidraw": None},
        "board": "ASUS TUF Gaming X570-PLUS",
        "firmware": None,               # lu au runtime (EC 82)
        "mode": "static",               # off|static|breathing|cycle|rainbow (GLOBAL)
        "color": [255, 0, 0],
        "speed": 50,
        "brightness": 100,
        "zones": [
            {"id": 0, "key": "mb-board", "kind": "board",
             "label": "LED soudées (+ headers RGB 12V)",
             "on": True, "color": [255, 0, 0]},
            {"id": 1, "key": "mb-argb1", "kind": "argb",
             "label": "Header ARGB Gen2",
             "on": False, "color": [0, 0, 0], "leds": 0},
        ],
        "topology": None,               # {"argb_channels", "onboard_leds", ...}
        "commit_nvram": False,           # EC 3F : option EXPLICITE seulement
    },
    "ui": {
        "orientation": "vertical",
        "theme": "dark",
    },
}

# ── Constantes CODI6 (miroir du firmware, firmware/codi6/state.h) ──
CODI6_CHANNELS_TOTAL = 6            # canaux pilotables (ids 1..6)
CODI6_CHANNELS_BOARD = 6            # canaux RÉELLEMENT pilotés par le MCU
CODI6_MAX_TOTAL_LEDS = 192          # MAX_TOTAL_LEDS : quota de LED partagé
CODI6_MAX_LEDS_PER_CHANNEL = 90     # MAX_LEDS_PER_CHANNEL : borne d'un canal
# Modèle « PALETTE × ANIMATION » (firmware 2.0.0) — miroir de
# firmware/codi6/state.h (EffectAnim / EffectPalette / EffectDir).
CODI6_ANIMS = ("off", "static", "pulse", "incandescence", "scroll")
CODI6_PALETTES = ("uni", "deux", "degrade", "arcenciel", "feu")
CODI6_DIRECTIONS = ("fwd", "rev", "bounce")
# Table de MIGRATION des anciens effets monolithiques (firmware 1.x) :
# `mode` → (anim, palette). Miroir de stateLegacyMode() côté firmware et de
# CODI6_LEGACY_EFFECTS côté front.
CODI6_LEGACY_EFFECTS = {
    "off": ("off", "uni"),
    "static": ("static", "uni"),
    "rainbow": ("scroll", "arcenciel"),
    "breathe": ("pulse", "uni"),
    "chase": ("scroll", "deux"),
    "fire": ("incandescence", "uni"),
}
CODI6_FPS_RANGE = (1, 60)
CODI6_BAUDRATE_DEFAULT = 115200
CODI6_LABEL_MAX = 48

# ── Constantes Aura (miroir du contrôleur, ballistix/aura.py) ───────
AURA_MODES = ("off", "static", "breathing", "cycle", "rainbow")
AURA_MAX_ARGB_CHANNELS = 8          # au-delà : réponse EC 30 malformée
AURA_MAX_ZONES = 1 + AURA_MAX_ARGB_CHANNELS
AURA_MAX_LEDS_PER_CHANNEL = 500      # borne du driver de référence
AURA_LABEL_MAX = 48
AURA_BOARD_MAX = 64
AURA_FIRMWARE_MAX = 32
AURA_VID_DEFAULT = "0b05"
AURA_PID_DEFAULT = "18f3"



# ═══════════════════════════════════════════════════════════════
# Utilitaires de dossier
# ═══════════════════════════════════════════════════════════════

def ensure_dirs() -> None:
    """Crée les dossiers de configuration et de backup si inexistants."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)


# ═══════════════════════════════════════════════════════════════
# Chargement / Sauvegarde
# ═══════════════════════════════════════════════════════════════

def load() -> dict:
    """Charge la configuration depuis le fichier JSON.

    Si le fichier n'existe pas, retourne la configuration par défaut
    avec le champ ``created`` initialisé.
    Si le fichier est corrompu, retourne la config par défaut après
    avoir affiché un avertissement.

    Returns:
        Dictionnaire de configuration complet (toujours avec toutes les
        clés de DEFAULT_CONFIG).
    """
    ensure_dirs()
    if not CONFIG_FILE.exists():
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["metadata"]["created"] = datetime.now().isoformat()
        return config

    try:
        with open(CONFIG_FILE, "r") as f:
            config = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"⚠ Erreur lecture config: {e}")
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["metadata"]["created"] = datetime.now().isoformat()
        return config

    # Migration de schéma AVANT la fusion avec les défauts : un ancien
    # `theme` devient `palette` (à l'identique) + `layout="classic"`,
    # pour ne PAS changer le rendu d'une installation existante.
    _migrate_config(config)

    # Fusionner avec les clés par défaut (pour conserver les nouvelles clés
    # introduites dans des versions ultérieures du schéma). La copie est
    # profonde : DEFAULT_CONFIG ne doit jamais être muté par un appelant.
    merged = copy.deepcopy(DEFAULT_CONFIG)
    _merge_into(merged, config)

    # Garantir les types des collections (le fichier peut être ancien/corrompu)
    if not isinstance(merged.get("manual_devices"), list):
        merged["manual_devices"] = []
    if not isinstance(merged.get("colors"), dict):
        merged["colors"] = {}
    if not isinstance(merged.get("stick_order"), list):
        merged["stick_order"] = []

    # Valider/borner la section lumière (défauts sains si absente/corrompue).
    merged["lighting"] = normalize_lighting(merged.get("lighting"))

    # Valider/borner la section CODI6 : exactement 6 canaux (ids 1..6),
    # longueurs bornées, ``wired: false`` ⇒ ``leds = 0``.
    merged["codi6"] = normalize_codi6(merged.get("codi6"))

    # Valider/borner la section Aura (carte mère) : modes/couleurs/réglages
    # bornés, zones cohérentes (id 0 = carte, ids 1.. = headers ARGB),
    # topologie conservée telle quelle (None = jamais sondée).
    merged["aura"] = normalize_aura(merged.get("aura"))

    # Fuseau horaire de l'horloge LCD : clé absente, vide, "local" ou de type
    # invalide → None = heure locale du processus (comportement historique).
    kraken_merged = merged.get("kraken")
    if isinstance(kraken_merged, dict):
        display_merged = kraken_merged.get("display")
        if isinstance(display_merged, dict):
            display_merged["timezone"] = normalize_timezone(
                display_merged.get("timezone"))

    return merged


def lighting_from_animation(animation: Any) -> dict:
    """Applique la RÈGLE DE MIGRATION ``animation`` → ``lighting`` (schéma ≤ 3 → 4).

    Correspondances :
      - ``type``      → ``mode``      (inconnu/absent → ``"static"``) ;
      - ``enabled``   → ``running``   (forcé à False si le mode est ``static``,
        qui n'a pas de moteur) ;
      - ``speed``     → ``speed``     (défaut 1.0, borné 0.1–10.0) ;
      - ``framerate`` → ``framerate`` (défaut 30, borné 1–30) ;
      - ``refresh``   → ``refresh``   (défaut 20, borné 1–30) ;
      - ``params``    → ``params``    (dict, défaut {}).

    La section ``animation`` d'origine n'est PAS supprimée : elle reste un
    miroir de rétrocompatibilité (le temps de migration du front).
    """
    src = animation if isinstance(animation, dict) else {}
    mode = src.get("type", "static")
    if not isinstance(mode, str) or mode not in MODE_IDS:
        mode = "static"
    running = bool(src.get("enabled", False)) and mode != "static"
    params = src.get("params") if isinstance(src.get("params"), dict) else {}
    return {
        "mode": mode,
        "running": running,
        "speed": clamp_speed(src.get("speed", 1.0)),
        "framerate": clamp_framerate(src.get("framerate", 30)),
        "refresh": clamp_refresh(src.get("refresh", 20)),
        "params": dict(params),
    }


def normalize_lighting(section: Any) -> dict:
    """Valide/borne une section ``lighting`` (ne lève jamais).

    Garantit les clés et types du schéma courant : mode connu (sinon
    ``"static"``), ``running`` forcé à False pour ``static``, réglages
    bornés et paramètres d'effet complétés par leurs défauts.
    """
    src = section if isinstance(section, dict) else {}
    mode = src.get("mode", "static")
    if not isinstance(mode, str) or mode not in MODE_IDS:
        mode = "static"
    running = bool(src.get("running", False)) and mode != "static"
    params = src.get("params") if isinstance(src.get("params"), dict) else {}
    params = {} if mode == "static" else normalize_params(mode, params)
    return {
        "mode": mode,
        "running": running,
        "speed": clamp_speed(src.get("speed", 1.0)),
        "framerate": clamp_framerate(src.get("framerate", 30)),
        "refresh": clamp_refresh(src.get("refresh", 20)),
        "params": params,
    }


def sanitize_color(color: Any) -> List[int]:
    """Couleur ``[R, G, B]`` bornée 0-255 ; forme invalide → noir.

    SOURCE UNIQUE de la validation des couleurs (``server._sanitize_color``
    et ``normalize_codi6`` s'appuient dessus) : une couleur malformée venue
    de ``config.json`` ne doit jamais lever — elle devient ``[0, 0, 0]``.
    """
    try:
        if not isinstance(color, (list, tuple)) or len(color) < 3:
            return [0, 0, 0]
        return [max(0, min(255, int(color[0]))),
                max(0, min(255, int(color[1]))),
                max(0, min(255, int(color[2])))]
    except (TypeError, ValueError):
        return [0, 0, 0]


def compute_offsets(leds_list: Any, max_total_leds: Optional[int] = None) -> List[int]:
    """Offsets des tranches de LED (miroir de ``stateComputeOffsets``).

    Modèle « quota total partagé » : ``offsets[i]`` est la somme des ``leds``
    des canaux PRÉCÉDENTS — le canal *i* commence donc immédiatement après
    le dernier LED du canal *i-1*. Un canal qui déclare 18 LEDs n'en consomme
    que 18 (aucune réservation fixe par canal).

    Le cumul est plafonné à ``max_total_leds`` (quota) : un offset ne peut
    jamais pointer hors du tampon ``leds[MAX_TOTAL_LEDS]`` du firmware.

    Args:
        leds_list: liste des nombres de LEDs déclarés, dans l'ordre des canaux.
        max_total_leds: quota (défaut : ``CODI6_MAX_TOTAL_LEDS``).

    Returns:
        La liste des offsets, de même longueur que ``leds_list``.
    """
    cap = (CODI6_MAX_TOTAL_LEDS if max_total_leds is None
           else max(0, int(max_total_leds)))
    offsets: List[int] = []
    running = 0
    for value in leds_list:
        offsets.append(min(running, cap))
        try:
            running += max(0, int(value))
        except (TypeError, ValueError):
            pass
    return offsets


def apply_led_quota(leds_list: Any,
                    max_total_leds: Optional[int] = None) -> List[int]:
    """Applique le quota total : ``min(déclaré, reste)``, canal par canal.

    Règle retenue (déterministe, documentée) : on parcourt les canaux DANS
    L'ORDRE DE LEUR ID et on alloue à chacun ``min(déclaré, reste)``. Dès
    que le quota est épuisé, les canaux suivants tombent à 0. Les canaux
    câblés (ids 1..4) passent donc en premier : le surplus éventuel est
    toujours pris sur les derniers canaux, jamais sur les premiers.

    Returns:
        La liste des ``leds`` après troncature.
    """
    cap = (CODI6_MAX_TOTAL_LEDS if max_total_leds is None
           else max(0, int(max_total_leds)))
    remaining = cap
    result: List[int] = []
    for value in leds_list:
        try:
            declared = max(0, int(value))
        except (TypeError, ValueError):
            declared = 0
        granted = min(declared, remaining)
        result.append(granted)
        remaining -= granted
    return result


def _clamp_int(value: Any, lo: int, hi: int, default: int) -> int:
    """Entier borné dans ``[lo, hi]`` ; valeur non convertible → ``default``."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


def normalize_codi6_label(value: Any, fallback: str = "") -> str:
    """Normalise un libellé de connecteur CODI6 (SOURCE UNIQUE, ne lève jamais).

    Règles :

      - chaîne uniquement (tout autre type retombe sur ``fallback``) ;
      - retours à la ligne, tabulations et espaces multiples réduits à UN
        seul espace, espaces de bord retirés ;
      - longueur bornée à ``CODI6_LABEL_MAX`` (48) ;
      - résultat vide ⇒ ``fallback`` (le libellé par défaut du canal).

    Ce libellé est purement « interface » : il n'entre PAS dans le protocole
    série du firmware, un changement de libellé n'émet aucune commande.
    """
    if isinstance(value, str):
        text = " ".join(value.split())          # \n, \t, espaces multiples
        if text:
            return text[:CODI6_LABEL_MAX].rstrip() or fallback
    return fallback


def normalize_codi6_effect(section: Any) -> dict:
    """Valide/borne l'effet d'un canal CODI6 (ne lève jamais).

    Schéma courant (firmware 2.0.0) — « PALETTE × ANIMATION » :

      ``{"anim", "palette", "colors": [[r,g,b], [r,g,b]], "speed",
      "brightness", "direction", "depth"}``

    ``colors`` porte TOUJOURS deux triplets (la palette ``uni`` n'en lit
    qu'un, ``deux``/``degrade`` en lisent deux) : pas d'ambiguïté au diff.

    MIGRATION : si ``anim`` est absent (config d'un firmware 1.x, qui ne
    connaît que ``mode``), la table :data:`CODI6_LEGACY_EFFECTS` donne le
    couple (anim, palette) et les anciennes clés ``color``/``color2``
    alimentent ``colors``. La migration est IDEMPOTENTE (un effet déjà au
    format courant traverse la fonction inchangé) et ``mode`` n'est JAMAIS
    ré-émis : le schéma n'a qu'une seule vérité.
    """
    src = section if isinstance(section, dict) else {}
    anim = src.get("anim")
    palette = src.get("palette")
    if not isinstance(anim, str) or anim not in CODI6_ANIMS:
        legacy = src.get("mode")
        if isinstance(legacy, str) and legacy in CODI6_LEGACY_EFFECTS:
            migrated_anim, migrated_palette = CODI6_LEGACY_EFFECTS[legacy]
            anim = migrated_anim
            if not isinstance(palette, str) or palette not in CODI6_PALETTES:
                palette = migrated_palette
        else:
            anim = "off"
    if not isinstance(palette, str) or palette not in CODI6_PALETTES:
        palette = "uni"

    # Couleurs : ``colors`` (nouveau) sinon color/color2 (legacy) sinon défauts.
    raw_colors = src.get("colors")
    if isinstance(raw_colors, (list, tuple)) and raw_colors:
        first = sanitize_color(raw_colors[0])
        second = (sanitize_color(raw_colors[1])
                  if len(raw_colors) > 1 else sanitize_color([255, 0, 0]))
    else:
        first = sanitize_color(src.get("color", [255, 80, 0]))
        second = sanitize_color(src.get("color2", [255, 0, 0]))

    direction = src.get("direction", "fwd")
    if not isinstance(direction, str) or direction not in CODI6_DIRECTIONS:
        direction = "fwd"
    return {
        "anim": anim,
        "palette": palette,
        "colors": [first, second],
        "speed": _clamp_int(src.get("speed", 50), 0, 100, 50),
        "brightness": _clamp_int(src.get("brightness", 60), 0, 100, 60),
        "direction": direction,
        "depth": _clamp_int(src.get("depth", 30), 0, 100, 30),
    }


def normalize_codi6(section: Any) -> dict:
    """Valide/borne la section ``codi6`` (miroir de :func:`normalize_lighting`).

    Garantit exactement ``CODI6_CHANNELS_TOTAL`` (6) canaux d'identifiants
    1..6 — complétés par les défauts, tronqués s'il y en a davantage.
    Règles :

      - ``leds`` borné ``0..max_leds_per_channel`` (90), PUIS la **somme**
        des ``leds`` est plafonnée à ``max_total_leds`` (192) : on alloue
        canal par canal dans l'ordre des ids, ``min(déclaré, reste)``, et
        les canaux suivants tombent à 0 quand le quota est épuisé (voir
        :func:`apply_led_quota`) ;
      - ``wired: false`` ⇒ ``leds = 0`` (et ``pin = None``) ;
      - ``pin`` : ``None`` ou 2..13 (retombe sur la broche par défaut du
        canal, ou ``None``, si la valeur reçue est hors bornes) ;
      - ``anim`` ∈ {"off","static","pulse","incandescence","scroll"}
        (un ancien ``mode`` est migré par :func:`normalize_codi6_effect`) ;
      - ``palette`` ∈ {"uni","deux","degrade","arcenciel","feu"} ;
      - ``colors`` : deux triplets 0..255 (:func:`sanitize_color`) ;
      - ``speed``/``brightness``/``depth`` : 0..100 ;
        ``direction`` : ``fwd``/``rev``/``bounce`` ;
      - ``label`` : chaîne non vide, espaces normalisés, bornée à
        ``CODI6_LABEL_MAX`` (48), repli sur le libellé par défaut du canal
        (voir :func:`normalize_codi6_label`) — libellé PUREMENT « interface »,
        jamais envoyé au firmware ;
      - ``port`` : ``None`` ou une chaîne commençant par ``/dev/``.
    """
    defaults = DEFAULT_CONFIG["codi6"]
    src = section if isinstance(section, dict) else {}

    # ── device ────────────────────────────────────────────────────
    dev_src = src.get("device") if isinstance(src.get("device"), dict) else {}
    fps_lo, fps_hi = CODI6_FPS_RANGE
    device = {
        "max_channels": _clamp_int(dev_src.get("max_channels"), 1,
                                   CODI6_CHANNELS_BOARD, CODI6_CHANNELS_BOARD),
        # Quota de LED PARTAGÉ (``leds[MAX_TOTAL_LEDS]`` du firmware).
        "max_total_leds": _clamp_int(dev_src.get("max_total_leds"), 1,
                                     CODI6_MAX_TOTAL_LEDS,
                                     CODI6_MAX_TOTAL_LEDS),
        # Borne matérielle d'UN canal (``MAX_LEDS_PER_CHANNEL``).
        "max_leds_per_channel": _clamp_int(
            dev_src.get("max_leds_per_channel"), 1,
            CODI6_MAX_LEDS_PER_CHANNEL, CODI6_MAX_LEDS_PER_CHANNEL),
        "fps": _clamp_int(dev_src.get("fps"), fps_lo, fps_hi,
                          defaults["device"]["fps"]),
    }
    max_leds = device["max_leds_per_channel"]

    # ── port ──────────────────────────────────────────────────────
    port = src.get("port")
    if not isinstance(port, str) or not port.startswith("/dev/"):
        port = None

    # ── canaux ────────────────────────────────────────────────────
    default_channels = {ch["id"]: ch for ch in defaults["channels"]}
    incoming: Dict[int, dict] = {}
    raw_channels = src.get("channels")
    if isinstance(raw_channels, list):
        for index, entry in enumerate(raw_channels):
            if not isinstance(entry, dict):
                continue
            ch_id = entry.get("id", index + 1)
            try:
                ch_id = int(ch_id)
            except (TypeError, ValueError):
                continue
            if 1 <= ch_id <= CODI6_CHANNELS_TOTAL and ch_id not in incoming:
                incoming[ch_id] = entry

    channels: List[dict] = []
    for ch_id in range(1, CODI6_CHANNELS_TOTAL + 1):
        fallback = default_channels[ch_id]
        entry = incoming.get(ch_id, {})

        wired = entry.get("wired", fallback["wired"])
        wired = bool(wired)

        led_default = fallback["leds"] if wired else 0
        leds = _clamp_int(entry.get("leds", led_default), 0, max_leds,
                          led_default)
        if not wired:
            leds = 0

        pin = entry.get("pin", fallback["pin"])
        if isinstance(pin, bool) or not isinstance(pin, (int, float)):
            pin = None
        else:
            pin = int(pin)
            if not 2 <= pin <= 13:
                pin = None
        if wired and pin is None:
            pin = fallback["pin"] if fallback["wired"] else None
        if not wired:
            pin = None

        label = normalize_codi6_label(entry.get("label", fallback["label"]),
                                      fallback["label"])

        channels.append({
            "id": ch_id,
            "label": label,
            "pin": pin,
            "wired": wired,
            "leds": leds,
            "effect": normalize_codi6_effect(entry.get("effect",
                                                       fallback["effect"])),
        })

    # Quota TOTAL : la somme des ``leds`` ne doit jamais dépasser
    # ``device.max_total_leds``. On alloue canal par canal dans l'ordre des
    # ids ; le surplus est pris sur les derniers canaux (les 4 canaux câblés
    # passent donc avant les connecteurs libres).
    granted = apply_led_quota([ch["leds"] for ch in channels],
                              device["max_total_leds"])
    for channel, value in zip(channels, granted):
        channel["leds"] = value

    return {
        "enabled": bool(src.get("enabled", defaults["enabled"])),
        "port": port,
        "baudrate": _clamp_int(src.get("baudrate", CODI6_BAUDRATE_DEFAULT),
                               1200, 1000000, CODI6_BAUDRATE_DEFAULT),
        "device": device,
        "channels": channels,
    }


def normalize_aura_topology(section: Any) -> Optional[dict]:
    """Valide la topologie Aura LUE sur le contrôleur (jamais inventée).

    Champs : ``argb_channels`` (canaux ARGB 0..8), ``onboard_leds`` (LED
    **soudées** de la carte), ``rgb12v_headers`` (headers RGB 12 V),
    ``mainboard_leds`` (total brut du canal carte, headers compris).

    Règles (miroir de ballistix/aura.py:aura_decode_config) :
      * dict absent/vide → ``None`` (« topologie non sondée ») ;
      * ``argb_channels`` > 8 → réponse malformée → ``None`` ;
      * ``rgb12v_headers`` > ``mainboard_leds`` → headers ignorés (0) ;
      * ``onboard_leds`` = ``mainboard_leds`` − ``rgb12v_headers``.
    """
    if not isinstance(section, dict) or not section:
        return None
    raw_argb = section.get("argb_channels")
    if raw_argb is None or isinstance(raw_argb, bool):
        return None
    try:
        argb = int(raw_argb)
    except (TypeError, ValueError):
        return None
    if not 0 <= argb <= AURA_MAX_ARGB_CHANNELS:
        return None          # > 8 canaux = réponse EC 30 malformée
    if "mainboard_leds" in section and section.get("mainboard_leds") is not None:
        mainboard = _clamp_int(section.get("mainboard_leds"), 0, 1024, 0)
    else:
        mainboard = _clamp_int(section.get("onboard_leds"), 0, 1024, 0) \
            + _clamp_int(section.get("rgb12v_headers"), 0, 1024, 0)
    headers = _clamp_int(section.get("rgb12v_headers"), 0, 1024, 0)
    if headers > mainboard:
        headers = 0
    return {
        "argb_channels": argb,
        "onboard_leds": max(0, mainboard - headers),
        "rgb12v_headers": headers,
        "mainboard_leds": mainboard,
    }


def normalize_aura(section: Any) -> dict:
    """Valide/borne la section ``aura`` (contrôleur ASUS Aura carte mère).

    Garantit les clés et types du schéma : ``enabled``, ``device``
    (``vid``/``pid`` hexadécimaux, ``hidraw`` = surcharge manuelle d'un
    ``/dev/hidrawN``), ``board``, ``firmware``, ``mode`` (GLOBAL ∈
    off|static|breathing|cycle|rainbow), ``color``, ``speed``/``brightness``
    (0..100), ``zones`` (id 0 = carte, ids 1.. = headers ARGB, ``on``,
    ``color``, ``leds``), ``topology`` (``None`` tant que non sondée) et
    ``commit_nvram`` (``False`` par défaut : la flash du contrôleur n'est
    écrite que sur demande explicite).
    """
    defaults = DEFAULT_CONFIG["aura"]
    src = section if isinstance(section, dict) else {}

    # ── device ────────────────────────────────────────────────────
    dev_src = src.get("device") if isinstance(src.get("device"), dict) else {}

    hidraw = dev_src.get("hidraw")
    if not isinstance(hidraw, str) or not hidraw.startswith("/dev/"):
        hidraw = None
    device = {
        # Seul le couple 0b05:18f3 est piloté par ballistix/aura.py : les
        # valeurs sont donc FIXES (aucune découverte sauvage d'un autre
        # contrôleur si le fichier de config contient autre chose).
        "vid": AURA_VID_DEFAULT,
        "pid": AURA_PID_DEFAULT,
        "hidraw": hidraw,
    }

    # ── scalaires ─────────────────────────────────────────────────
    board = src.get("board", defaults["board"])
    if not isinstance(board, str) or not board.strip():
        board = defaults["board"]
    board = board.strip()[:AURA_BOARD_MAX]

    firmware = src.get("firmware", None)
    if not isinstance(firmware, str) or not firmware.strip():
        firmware = None
    else:
        firmware = firmware.strip()[:AURA_FIRMWARE_MAX]

    mode = src.get("mode", defaults["mode"])
    if not isinstance(mode, str) or mode not in AURA_MODES:
        mode = "static"

    topology = normalize_aura_topology(src.get("topology", None))

    # ── zones ─────────────────────────────────────────────────────
    default_zones = {zone["id"]: zone for zone in defaults["zones"]}
    incoming: Dict[int, dict] = {}
    raw_zones = src.get("zones")
    if isinstance(raw_zones, list):
        for index, entry in enumerate(raw_zones):
            if not isinstance(entry, dict):
                continue
            try:
                zone_id = int(entry.get("id", index))
            except (TypeError, ValueError):
                continue
            if 0 <= zone_id < AURA_MAX_ZONES and zone_id not in incoming:
                incoming[zone_id] = entry

    highest = max([1] + list(incoming.keys()))
    if topology:
        highest = max(highest,
                      min(topology["argb_channels"], AURA_MAX_ZONES - 1))
    zones: List[dict] = []
    for zone_id in range(0, highest + 1):
        fallback = default_zones.get(zone_id)
        if fallback is None:
            fallback = {
                "id": zone_id, "key": f"mb-argb{zone_id}", "kind": "argb",
                "label": f"Header ARGB {zone_id}", "on": False,
                "color": [0, 0, 0], "leds": 0,
            }
        entry = incoming.get(zone_id, {})
        kind = "board" if zone_id == 0 else "argb"
        key = entry.get("key", fallback.get("key"))
        if not isinstance(key, str) or not key.strip():
            key = fallback["key"]
        key = key.strip()[:AURA_LABEL_MAX]
        label = entry.get("label", fallback.get("label"))
        if not isinstance(label, str) or not label.strip():
            label = fallback["label"]
        label = label.strip()[:AURA_LABEL_MAX]
        zone = {
            "id": zone_id,
            "key": key,
            "kind": kind,
            "label": label,
            "on": bool(entry.get("on", fallback.get("on", False))),
            "color": sanitize_color(entry.get("color", fallback.get("color"))),
        }
        if kind == "argb":
            zone["leds"] = _clamp_int(entry.get("leds", fallback.get("leds", 0)),
                                      0, AURA_MAX_LEDS_PER_CHANNEL, 0)
        zones.append(zone)

    return {
        "enabled": bool(src.get("enabled", defaults["enabled"])),
        "device": device,
        "board": board,
        "firmware": firmware,
        "mode": mode,
        "color": sanitize_color(src.get("color", defaults["color"])),
        "speed": _clamp_int(src.get("speed", defaults["speed"]), 0, 100,
                             defaults["speed"]),
        "brightness": _clamp_int(src.get("brightness", defaults["brightness"]),
                                 0, 100, defaults["brightness"]),
        "zones": zones,
        "topology": topology,
        "commit_nvram": bool(src.get("commit_nvram", False)),
    }


def save_aura(settings: dict) -> dict:
    """Sauvegarde la section ``aura`` (normalisée) dans config.json."""
    config = load()
    config["aura"] = normalize_aura(settings)
    save(config)
    return config["aura"]


def _migrate_config(config: dict) -> None:
    """Migre en place un ``config.json`` ancien vers le schéma courant.

    Règles retenues (documentées) :
      - ancien ``animation`` présent et ``lighting`` absent → construction
        de ``lighting`` par :func:`lighting_from_animation` (``type``→``mode``,
        ``enabled``→``running``, bornes saines sur speed/framerate/refresh) ;
      - ancien ``kraken.display.theme`` présent et ``palette`` absent →
        ``palette = theme`` (mêmes couleurs) et ``layout = "classic"``,
        afin de préserver EXACTEMENT le rendu des installations existantes ;
      - ``palette`` présent sans ``theme`` → ``theme = palette`` (miroir de
        rétrocompatibilité) ;
      - ni l'un ni l'autre → les défauts s'appliquent (``data_center`` +
        ``layout="duo"``), c'est le cas d'une installation neuve.
    """
    if not isinstance(config, dict):
        return

    # 1. Lighting ← animation (indépendant de la présence de `kraken`).
    if not isinstance(config.get("lighting"), dict) or not config.get("lighting"):
        if isinstance(config.get("animation"), dict):
            config["lighting"] = lighting_from_animation(config["animation"])

    # 2. Kraken : theme ↔ palette.
    kraken = config.get("kraken")
    if not isinstance(kraken, dict):
        return
    display = kraken.get("display")
    if not isinstance(display, dict):
        return

    if "theme" in display and "palette" not in display:
        display["palette"] = display["theme"]
        display.setdefault("layout", "classic")
    if "palette" in display and "theme" not in display:
        display["theme"] = display["palette"]


def _merge_into(target: dict, override: dict) -> None:
    """Fusionne récursivement ``override`` dans ``target`` (en place).

    Les dictionnaires sont fusionnés clé par clé ; toute autre valeur
    (liste, scalaire, None) remplace la valeur cible par une copie.
    """
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge_into(target[key], value)
        else:
            target[key] = copy.deepcopy(value)


def save(config: dict) -> None:
    """Sauvegarde la configuration dans le fichier JSON.

    Crée automatiquement un backup de l'ancien fichier avant d'écrire
    le nouveau. Les vieux backups (au-delà de MAX_BACKUPS) sont supprimés.

    Args:
        config: Dictionnaire de configuration à sauvegarder.
    """
    ensure_dirs()
    config["metadata"]["updated"] = datetime.now().isoformat()

    # Backup de l'ancien fichier
    if CONFIG_FILE.exists():
        backup_name = f"config_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        backup_path = BACKUP_DIR / backup_name
        try:
            shutil.copy2(CONFIG_FILE, backup_path)
            # Nettoyer les vieux backups
            backups = sorted(BACKUP_DIR.glob("config_*.json"))
            while len(backups) > MAX_BACKUPS:
                backups[0].unlink()
                backups = backups[1:]
        except OSError:
            pass

    # Écrire le nouveau fichier (atomique via écriture temp + rename)
    temp_file = CONFIG_FILE.with_suffix(".tmp")
    try:
        with open(temp_file, "w") as f:
            json.dump(config, f, indent=2)
        temp_file.rename(CONFIG_FILE)
    except OSError as e:
        print(f"⚠ Erreur écriture config: {e}")
        # Nettoyer le fichier temporaire si l'écriture a échoué
        try:
            temp_file.unlink()
        except OSError:
            pass


# ═══════════════════════════════════════════════════════════════
# Helpers pour des champs spécifiques
# ═══════════════════════════════════════════════════════════════

def add_manual_device(bus: int, addr: int) -> None:
    """Ajoute un device manuel à la configuration et sauvegarde.

    Évite les doublons (même bus + même adresse).

    Args:
        bus: Numéro du bus I2C/SMBus.
        addr: Adresse I2C du device (0x08-0x77).
    """
    config = load()
    devices: list = config.get("manual_devices", [])

    # Éviter les doublons
    for dev in devices:
        if dev.get("bus") == bus and dev.get("addr") == addr:
            return

    devices.append({"bus": bus, "addr": addr})
    config["manual_devices"] = devices
    save(config)


def remove_manual_device(bus: int, addr: int) -> None:
    """Supprime un device manuel de la configuration et sauvegarde.

    Args:
        bus: Numéro du bus I2C/SMBus.
        addr: Adresse I2C du device.
    """
    config = load()
    config["manual_devices"] = [
        d for d in config.get("manual_devices", [])
        if not (d.get("bus") == bus and d.get("addr") == addr)
    ]
    save(config)


def save_colors(colors: Dict[str, list]) -> None:
    """Sauvegarde les couleurs actuelles de tous les sticks.

    Args:
        colors: Dictionnaire {stick_id: [[R,G,B], ...], ...}
    """
    config = load()
    config["colors"] = colors
    save(config)


def save_brightness(level: int) -> None:
    """Sauvegarde le niveau de luminosité global.

    Args:
        level: Niveau de luminosité (0-255).
    """
    config = load()
    config["brightness"] = max(0, min(255, int(level)))
    save(config)


def save_stick_order(order: List[str]) -> None:
    """Sauvegarde l'ordre des sticks (liste de ``"bus:0xaddr"``)."""
    config = load()
    config["stick_order"] = [str(item) for item in order]
    save(config)


def save_kraken(settings: dict) -> None:
    """Sauvegarde la section ``kraken`` (lcd/display), fusion partielle."""
    config = load()
    current = config.get("kraken") or {}
    for section in ("lcd", "display"):
        if isinstance(settings.get(section), dict):
            merged = dict(current.get(section) or {})
            merged.update(settings[section])
            current[section] = merged
    config["kraken"] = current
    save(config)


def save_codi6(settings: dict) -> dict:
    """Sauvegarde la section ``codi6`` (normalisée) dans config.json.

    Écrit la section complète (pas de fusion partielle) : un canal retiré
    du payload doit disparaître, et les 6 canaux sont toujours réémis par
    :func:`normalize_codi6`.
    """
    config = load()
    config["codi6"] = normalize_codi6(settings)
    save(config)
    return config["codi6"]


def save_ui_prefs(orientation: Optional[str] = None,
                  theme: Optional[str] = None) -> None:
    """Sauvegarde les préférences de l'interface utilisateur.

    Args:
        orientation: "vertical" ou "horizontal". Si None, inchangé.
        theme: "dark" ou "light". Si None, inchangé.
    """
    config = load()
    if orientation is not None:
        config["ui"]["orientation"] = orientation
    if theme is not None:
        config["ui"]["theme"] = theme
    save(config)


def get_config_path() -> str:
    """Retourne le chemin absolu du fichier de configuration."""
    return str(CONFIG_FILE)


# ═══════════════════════════════════════════════════════════════
# Exposition publique
# ═══════════════════════════════════════════════════════════════

__all__ = [
    "CONFIG_DIR",
    "CONFIG_FILE",
    "BACKUP_DIR",
    "DEFAULT_CONFIG",
    "ensure_dirs",
    "load",
    "save",
    "normalize_lighting",
    "lighting_from_animation",
    "sanitize_color",
    "normalize_codi6",
    "normalize_codi6_effect",
    "compute_offsets",
    "apply_led_quota",
    "add_manual_device",
    "remove_manual_device",
    "save_colors",
    "save_brightness",
    "save_stick_order",
    "save_kraken",
    "save_codi6",
    "save_ui_prefs",
    "get_config_path",
]
