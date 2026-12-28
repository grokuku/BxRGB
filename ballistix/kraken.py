#!/usr/bin/env python3
"""
ballistix/kraken.py — Contrôle du NZXT Kraken Z53 via liquidctl / krakenctl.

Wrappe les commandes de l'outil d'écran LCD en subprocess pour contrôler :
- L'écran LCD 640x640 (mode liquid / image statique / GIF)
- La luminosité et l'orientation de l'écran
- L'initialisation du périphérique (requise après chaque boot à froid)

Le binaire natif ``krakenctl`` (crate Rust de ``krakenctl/``, GPL-3.0-or-later,
œuvre dérivée de liquidctl) remplace ``liquidctl`` quand il est présent dans le
PATH : mêmes commandes, même protocole, sans interpréteur Python. ``liquidctl``
reste le repli (absent du PATH, GIF animé, format d'image exotique).

Aucune dépendance externe : uniquement la stdlib (subprocess, shutil,
base64, pathlib).

Références liquidctl pour les Kraken Z :
    https://github.com/liquidctl/liquidctl
"""

import base64
import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

_logger = logging.getLogger(__name__)

# ── Constantes ───────────────────────────────────────────────────────

# Binaire de l'écran LCD : krakenctl (crate Rust ``krakenctl/``) s'il est dans
# le PATH, sinon liquidctl. Même CLI dans les deux cas, mais le binaire natif
# évite l'interpréteur Python (~0,25-0,6 s de CPU par appel).
NATIVE_CMD = "krakenctl"
# Code de sortie de krakenctl « opération non prise en charge » (GIF animé,
# format d'image non décodable) → repli liquidctl.
NATIVE_UNSUPPORTED_CODE = 4


def _detect_tool() -> str:
    """Binaire de l'écran LCD : ``krakenctl`` s'il est installé, sinon liquidctl."""
    return NATIVE_CMD if shutil.which(NATIVE_CMD) else "liquidctl"


LIQUIDCTL_CMD = _detect_tool()
# Binaire de repli quand le binaire natif ne détecte rien (voir kraken_detect).
FALLBACK_CMD = "liquidctl"
# Bascule de session décidée par kraken_detect() : None = suivre LIQUIDCTL_CMD.
_active_cmd_override = None


def _active_cmd() -> str:
    """Binaire réellement utilisé pour les commandes de l'écran LCD.

    Vaut ``LIQUIDCTL_CMD`` tant que la détection n'a pas constaté que le
    binaire natif était inopérant alors que ``liquidctl`` voit le Kraken
    (binaire factice, PID non pris en charge, hidraw absent…).
    """
    return _active_cmd_override or LIQUIDCTL_CMD


def _set_active_cmd(binary: str) -> None:
    """Bascule la session sur ``binary`` (repli décidé par kraken_detect)."""
    global _active_cmd_override
    _active_cmd_override = binary


NZXT_VENDOR_ID = "1e71"
# Filtre --match : toutes les descriptions liquidctl des Kraken contiennent
# « Kraken ». Le seul vendor (« NZXT ») matcherait aussi d'autres devices
# NZXT (RGB controller, HUE…) et rendrait la sélection ambiguë ; la
# description est plus fiable qu'un index de device supposé.
KRAKEN_MATCH = "Kraken"
CMD_TIMEOUT = 15               # secondes
STORE_DIR_NAME = "kraken"      # Sous-dossier dans ~/.config/ballistix/
IMAGE_NAME = "screen.png"
GIF_NAME = "screen.gif"
GALLERY_DIR_NAME = "gallery"   # Images du diaporama
BACKUP_DIR_NAME = "backups"    # Sauvegardes temporaires (annulabilité Save/Cancel)
TRASH_DIR_NAME = "trash"       # Corbeille des suppressions de gallery
SESSION_FILE_NAME = "session.json"  # Journal de session (fichiers ajoutés)
THUMBS_DIR_NAME = "thumbs"     # Cache disque des vignettes de thèmes (API web)
THUMB_ENGINE_VERSION = 2       # À incrémenter si la mécanique de vignette change

# ── Cadence d'actualisation ─────────────────────────────────────────
# liquidctl ne sait pas pousser plusieurs images par seconde : chaque image
# coûte un subprocess (~2-3 s). L'UI reste donc honnête (aucun FPS promis).
ASAP_INTERVAL = "asap"         # « le plus souvent possible » (aucune attente)
MIN_INTERVAL = 2.0            # plancher réaliste (un subprocess par image)
MAX_INTERVAL = 60.0
DEFAULT_INTERVAL = 10.0

# Plancher d'attente RÉEL entre deux cycles d'affichage. Même si le cycle
# dépasse la cadence cible (ou avec interval="asap"), on ne martèle jamais
# liquidctl en continu : un seul process peut ouvrir le Z53, et un
# enchaînement sans attente = charge CPU permanente + collisions USB.
MIN_LOOP_WAIT = 0.5

# Attente maximale du thread d'affichage à l'arrêt. Un thread arrêté en
# cours de sous-processus liquidctl peut finir son cycle (max CMD_TIMEOUT) :
# on ne bloque JAMAIS un appelant (route REST, reconfigure) 20 s pour ça
# — le thread est daemon et sort seul à la fin de son cycle.
DISPLAY_JOIN_TIMEOUT = 3.0

# ── Cache de la température du liquide ─────────────────────────────
# Dans la boucle de monitoring, le relevé ``kraken_status()`` est un
# SOUS-PROCESSUS liquidctl (~0,25–0,6 s de CPU) : c'est le seul poste
# coûteux du cycle. Les autres métriques (CPU/GPU/RAM/VRAM/disques) passent
# par psutil / /sys — donc AUCUN sous-processus — et restent relues à CHAQUE
# cycle. La température du liquide a une forte inertie thermique : on ne la
# sonde que toutes les ~10 s et on réutilise la dernière valeur connue.
# Cadence du monitoring inchangée (2 s par défaut) → N = 5 cycles.
LIQUID_TEMP_TTL_SECONDS = 10.0

# Options d'affichage monitoring connues (miroir de ballistix/monitor.py).
DEFAULT_OPTIONS = ["cpu", "gpu", "ram", "vram", "disks", "liquid"]

# ── État mémoire (liquidctl ne fait AUCUN readback des réglages) ────
# L'état « courant » du Kraken vit ici : il est mis à jour à chaque
# opération RÉUSSIE. La référence persistée est dans config.json
# (section "kraken") ; Save/Cancel comparent/écrivent/réappliquent.
# Les valeurs par défaut miroitent celles de ballistix/config.py.

_state_lock = threading.Lock()
_settings = {
    "lcd": {
        "brightness": 80,
        "orientation": 0,
        "mode": "liquid",
    },
    "display": {
        "mode": None,              # None | "monitor" | "gallery"
        "theme": "data_center",    # miroir historique de `palette`
        "palette": "data_center",  # data_center | overclock | fluid_flow | graphite | amber
        "layout": "duo",           # classic | duo | rings (défaut : grand format)
        # Fuseau de l'horloge rendue : nom IANA ou décalage fixe ;
        # None = heure locale du processus (défaut historique).
        "timezone": None,
        "options": list(DEFAULT_OPTIONS),
        "interval": DEFAULT_INTERVAL,
    },
}

# Sentinelle de paramètre « conserver le fuseau courant » — distincte de
# ``None``, qui signifie « revenir à l'heure locale du processus ».
KEEP_TIMEZONE = object()

# ── Threads d'affichage (monitoring / gallery) ──────────────────────

_display_lock = threading.Lock()
_active_thread = None          # Thread courant (monitoring ou gallery)
_stop_event = None             # threading.Event pour arrêter le thread

# Un seul process liquidctl peut ouvrir le Z53 : le verrou sérialise les
# poussées d'image (monitor / gallery / ancien thread en cours d'arrêt).
_lcd_push_lock = threading.Lock()

# Santé du thread d'affichage (exposée par kraken_display_status) : sans
# elle, un échec liquidctl ou un thread mort restait totalement silencieux.
_health_lock = threading.Lock()
_display_health = {
    "cycles": 0,             # cycles d'affichage exécutés (monitor + gallery)
    "failures": 0,           # échecs CONSÉCUTIFS (remis à 0 par un succès)
    "last_error": None,      # dernier message d'erreur (cycle ou push LCD)
    "last_error_at": None,   # horodatage du dernier échec
    "last_ok_at": None,      # horodatage de la dernière image poussée
}


def _reset_display_health() -> None:
    """Remet le compteur de santé à zéro (nouveau thread = nouveau départ)."""
    with _health_lock:
        _display_health.update({
            "cycles": 0, "failures": 0, "last_error": None,
            "last_error_at": None, "last_ok_at": None,
        })


def _record_display_cycle() -> None:
    with _health_lock:
        _display_health["cycles"] += 1


def _record_display_ok() -> None:
    with _health_lock:
        _display_health["failures"] = 0
        _display_health["last_ok_at"] = time.time()


def _record_display_failure(message: str) -> None:
    with _health_lock:
        _display_health["failures"] += 1
        _display_health["last_error"] = str(message)
        _display_health["last_error_at"] = time.time()


def _display_health_snapshot() -> dict:
    with _health_lock:
        return dict(_display_health)


def _push_lcd_image(path: str, animated: bool = False,
                    context: str = "display") -> bool:
    """Pousse une image sur le LCD via liquidctl — sérialisé et TRACÉ.

    Le retour de :func:`kraken_set_lcd_image` n'est plus jeté : un échec
    alimente ``kraken_display_status()`` (``last_error`` / ``failures``) et
    les journaux du daemon, pour que l'UI puisse alerter.
    """
    with _lcd_push_lock:
        result = kraken_set_lcd_image(path, animated=animated)
    if result.get("ok"):
        _record_display_ok()
        return True
    error = result.get("error") or "Échec de l'affichage LCD"
    _record_display_failure(f"{context} : {error}")
    _logger.warning("kraken %s : push LCD échoué — %s", context, error)
    return False


def _loop_wait(stop_event, interval, elapsed) -> None:
    """Attente entre deux cycles d'affichage, avec PLANCHER réel.

    ``next_wait_seconds`` peut renvoyer 0 (cadence plus courte que le cycle,
    ou interval="asap") : on impose ``MIN_LOOP_WAIT`` pour ne jamais
    enchaîner les sous-processus liquidctl en continu.
    """
    wait = max(next_wait_seconds(interval, elapsed), MIN_LOOP_WAIT)
    stop_event.wait(wait)


def kraken_get_settings() -> dict:
    """Retourne une copie de l'état mémoire (lcd + display)."""
    with _state_lock:
        return {
            "lcd": dict(_settings["lcd"]),
            "display": dict(_settings["display"]),
        }


def kraken_update_settings(lcd: dict = None, display: dict = None) -> dict:
    """Met à jour l'état mémoire (clés partielles acceptées).

    Appelé à chaque opération réussie sur le matériel, et par le serveur
    au démarrage / au restore pour aligner la mémoire sur la référence.

    Rétrocompatibilité « thème » : un ``display`` ne contenant que
    ``theme`` est interprété comme ``palette=theme`` + ``layout="classic"``
    (rendu historique). ``theme`` reste un miroir de ``palette``.

    Returns:
        L'état mémoire complet après mise à jour.
    """
    with _state_lock:
        if isinstance(lcd, dict):
            _settings["lcd"].update(lcd)
        if isinstance(display, dict):
            incoming = dict(display)
            if "theme" in incoming and "palette" not in incoming:
                incoming["palette"] = incoming["theme"]
                incoming.setdefault("layout", "classic")
            if "palette" in incoming and "theme" not in incoming:
                incoming["theme"] = incoming["palette"]
            _settings["display"].update(incoming)
            # Garantit la présence des clés du nouveau modèle.
            disp = _settings["display"]
            if "palette" not in disp:
                disp["palette"] = disp.get("theme", "data_center")
            if "theme" not in disp:
                disp["theme"] = disp["palette"]
            if "layout" not in disp:
                disp["layout"] = "duo"
            if "timezone" not in disp:
                disp["timezone"] = None
    return kraken_get_settings()


# ── Utilitaires ──────────────────────────────────────────────────────

def _run_cmd(args, timeout=CMD_TIMEOUT):
    """Exécute une commande liquidctl sans jamais lever d'exception.

    ⚠ POINT D'INJECTION UNIQUE des appels liquidctl : toutes les commandes
    du module passent par ici (un seul ``subprocess.run`` dans le fichier).
    Le remplacement prévu par un binaire natif (Rust) se fera donc par une
    simple substitution de cette fonction, sans toucher aux appelants.

    Retourne un dict {"ok": bool, "code": int, "stdout": str, "stderr": str}.
    """
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return {
            "ok": proc.returncode == 0,
            "code": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    except FileNotFoundError:
        return {
            "ok": False,
            "code": -1,
            "stdout": "",
            "stderr": "liquidctl introuvable dans le PATH",
        }
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "code": -1,
            "stdout": "",
            "stderr": f"Commande liquidctl expirée (> {timeout}s)",
        }
    except Exception as e:
        return {
            "ok": False,
            "code": -1,
            "stdout": "",
            "stderr": f"Erreur subprocess : {e}",
        }


def _store_dir() -> Path:
    """Retourne le dossier de stockage des images (~/.config/ballistix/kraken)."""
    d = Path.home() / ".config" / "ballistix" / STORE_DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def _gallery_dir() -> Path:
    """Retourne le dossier du diaporama gallery."""
    d = _store_dir() / GALLERY_DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def _backup_dir() -> Path:
    """Sauvegardes temporaires des fichiers écrasés pendant la session.

    Emplacement : ``~/.config/ballistix/kraken/backups/``. Une sauvegarde
    par nom de fichier (la PREMIÈRE version rencontrée dans la session est
    conservée : c'est elle qui correspond à la référence). Purge par
    POST /api/save, restauration par POST /api/restore.
    """
    d = _store_dir() / BACKUP_DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def _trash_dir() -> Path:
    """Corbeille des fichiers supprimés de la gallery.

    Emplacement : ``~/.config/ballistix/kraken/trash/``. Même règle de
    première version conservée. Purge par POST /api/save, restauration
    par POST /api/restore.
    """
    d = _store_dir() / TRASH_DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def _thumbs_dir() -> Path:
    """Cache disque des vignettes de thèmes (galerie web).

    Emplacement : ``~/.config/ballistix/kraken/thumbs/``. Les fichiers
    sont nommés ``<thème>-<empreinte moteur>.png`` : une empreinte
    différente (monitor.py modifié) crée un nouveau fichier, l'ancien
    est nettoyé à la régénération.
    """
    d = _store_dir() / THUMBS_DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def _render_engine_key() -> str:
    """Empreinte du moteur de rendu (contenu de ``ballistix/monitor.py``).

    Toute évolution du rendu (polices, géométrie, stats d'exemple, heure
    figée) change l'empreinte et invalide le cache. Le hash de CONTENU est
    plus fiable qu'un mtime (copie/restauration conserve le mtime).
    """
    try:
        from . import monitor as monitor_module
        source = Path(monitor_module.__file__).read_bytes()
        digest = hashlib.sha256(source).hexdigest()[:12]
    except Exception:
        digest = "unknown"
    return f"v{THUMB_ENGINE_VERSION}-{digest}"


def kraken_theme_thumb(key: str) -> dict:
    """Chemin de la vignette PNG d'une PALETTE ou d'une DISPOSITION.

    Un seul endpoint sert les deux catalogues : ``key`` est résolu tour à
    tour comme clé de palette (vignette rendue en disposition « classic »,
    comme les vignettes historiques) ou de disposition (rendue avec la
    palette par défaut). Cache disque + régénération comme avant.

    Retourne ``{"ok", "path", "cached", "error", "code", "kind"}`` ;
    ``code`` vaut ``"unknown"`` (clé inconnue), ``"unavailable"``
    (Pillow absent) ou ``"render"`` (échec de génération). Une vignette
    déjà en cache n'est jamais régénérée tant que l'empreinte du moteur
    ne change pas.
    """
    try:
        from .monitor import (
            PIL_AVAILABLE, PALETTES, LAYOUTS,
            render_theme_thumbnail, render_layout_thumbnail,
        )
    except ImportError:
        return {"ok": False, "path": None, "cached": False, "kind": None,
                "error": "Module de monitoring indisponible",
                "code": "unavailable"}

    if key in PALETTES:
        kind, prefix, renderer = "palette", "", render_theme_thumbnail
    elif key in LAYOUTS:
        kind, prefix, renderer = "layout", "layout-", render_layout_thumbnail
    else:
        return {"ok": False, "path": None, "cached": False, "kind": None,
                "error": f"Palette ou disposition inconnue : {key}",
                "code": "unknown"}
    if not PIL_AVAILABLE:
        return {"ok": False, "path": None, "cached": False, "kind": kind,
                "error": "Pillow manquant", "code": "unavailable"}

    thumbs = _thumbs_dir()
    dest = thumbs / f"{prefix}{key}-{_render_engine_key()}.png"
    if dest.is_file() and dest.stat().st_size > 0:
        return {"ok": True, "path": str(dest), "cached": True,
                "error": None, "code": None, "kind": kind}

    temp = thumbs / f"{dest.name}.tmp"
    if not renderer(key, str(temp)):
        try:
            temp.unlink()
        except OSError:
            pass
        return {"ok": False, "path": None, "cached": False, "kind": kind,
                "error": "Échec du rendu de la vignette", "code": "render"}
    try:
        os.replace(temp, dest)
    except OSError as e:
        try:
            temp.unlink()
        except OSError:
            pass
        return {"ok": False, "path": None, "cached": False, "kind": kind,
                "error": f"Écriture impossible : {e}", "code": "render"}

    # Ménage : les vignettes d'une ancienne empreinte pour cette clé.
    try:
        for old in thumbs.glob(f"{prefix}{key}-*.png"):
            if old.name != dest.name:
                old.unlink()
    except OSError:
        pass

    return {"ok": True, "path": str(dest), "cached": False,
            "error": None, "code": None, "kind": kind}


def kraken_palette_thumb(palette_key: str) -> dict:
    """Vignette d'une palette (alias explicite de l'endpoint générique)."""
    return kraken_theme_thumb(palette_key)


def kraken_layout_thumb(layout_key: str) -> dict:
    """Vignette d'une disposition (alias explicite de l'endpoint générique)."""
    return kraken_theme_thumb(layout_key)


def kraken_purge_thumbs() -> dict:
    """Purge globale du cache des vignettes de thèmes.

    Supprime dans ``~/.config/ballistix/kraken/thumbs/`` les vignettes
    dont l'empreinte du moteur de rendu n'est plus courante (images
    laissées par une ancienne version de ``monitor.py``) ainsi que les
    fichiers temporaires ``*.png.tmp`` d'un rendu interrompu.

    Appelée au démarrage du daemon, elle sert aussi de point d'entrée
    explicite pour une purge manuelle. Retourne
    ``{"ok", "engine", "removed", "kept", "errors", "error"}``.

    Garde-fous : seuls des FICHIERS du dossier de cache sont supprimés
    (liens symboliques et sous-dossiers ignorés), les autres extensions
    ne sont pas touchées, et les erreurs d'E/S sont comptées sans être
    propagées. Si l'empreinte du moteur est indisponible, rien n'est
    supprimé (mieux vaut une purge ratée que des vignettes valides
    effacées).
    """
    engine = _render_engine_key()
    if engine.endswith("-unknown"):
        return {"ok": False, "engine": engine, "removed": 0, "kept": 0,
                "errors": 0, "error": "Empreinte du moteur indisponible"}
    try:
        thumbs = _thumbs_dir()
        base = thumbs.resolve()
        entries = list(thumbs.iterdir())
    except OSError as e:
        return {"ok": False, "engine": engine, "removed": 0, "kept": 0,
                "errors": 1, "error": str(e)}

    current = f"-{engine}.png"
    removed = kept = errors = 0
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            # Ceinture + bretelles : le fichier doit être DANS le cache.
            if entry.resolve().parent != base:
                continue
            name = entry.name
            if name.endswith(".png.tmp") or (
                name.endswith(".png") and not name.endswith(current)
            ):
                entry.unlink()
                removed += 1
            elif name.endswith(".png"):
                kept += 1
        except OSError:
            errors += 1

    return {"ok": True, "engine": engine, "removed": removed,
            "kept": kept, "errors": errors, "error": None}


def _session_file() -> Path:
    """Journal de session (fichiers ajoutés à la gallery)."""
    return _store_dir() / SESSION_FILE_NAME


def _load_session() -> dict:
    """Lit le journal de session ; robuste à un fichier absent/corrompu."""
    try:
        data = json.loads(_session_file().read_text())
        if isinstance(data, dict) and isinstance(data.get("gallery_added"), list):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"gallery_added": []}


def _save_session(gallery_added: list) -> None:
    """Écrit le journal de session (écriture temp + remplacement atomique)."""
    path = _session_file()
    temp = path.with_suffix(".tmp")
    try:
        temp.write_text(json.dumps({"gallery_added": list(gallery_added)}, indent=2))
        temp.replace(path)
    except OSError:
        try:
            temp.unlink()
        except OSError:
            pass


def _register_gallery_add(name: str) -> None:
    """Mémorise un fichier ajouté à la gallery (annulable par restore)."""
    session = _load_session()
    added = session["gallery_added"]
    if name not in added:
        added.append(name)
    _save_session(added)


def _backup_existing(path: Path, backup_dir: Path) -> bool:
    """Copie ``path`` dans ``backup_dir`` si aucune sauvegarde n'existe.

    La première version rencontrée dans la session est conservée : les
    écrasements suivants ne modifient pas la sauvegarde (elle représente
    la référence à restaurer). Retourne True si une copie a été créée.
    """
    dest = backup_dir / path.name
    if dest.exists() or not path.is_file():
        return False
    try:
        shutil.copy2(path, dest)
        return True
    except OSError:
        return False


def _unique_path(directory: Path, name: str) -> Path:
    """Retourne un chemin libre dans ``directory`` (suffixe (2), (3)…)."""
    candidate = directory / Path(name).name
    counter = 2
    while candidate.exists():
        candidate = directory / f"{Path(name).stem}({counter}){Path(name).suffix}"
        counter += 1
    return candidate


# ── Cadence : normalisation & ordonnancement à date-butoir ──────────

def normalize_interval(interval):
    """Normalise un intervalle d'actualisation.

    Accepte un nombre (clampé dans [MIN_INTERVAL, MAX_INTERVAL]) ou la
    sentinelle ``"asap"`` (« le plus souvent possible »). Toute valeur
    invalide retombe sur ``DEFAULT_INTERVAL``.
    """
    if isinstance(interval, str) and interval.strip().lower() == ASAP_INTERVAL:
        return ASAP_INTERVAL
    try:
        value = float(interval)
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL
    if value != value:  # NaN
        return DEFAULT_INTERVAL
    return max(MIN_INTERVAL, min(MAX_INTERVAL, value))


def interval_target_seconds(interval) -> float:
    """Cadence cible en secondes (0.0 pour « asap » = aucune attente)."""
    if interval == ASAP_INTERVAL:
        return 0.0
    try:
        return max(MIN_INTERVAL, min(MAX_INTERVAL, float(interval)))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL


def next_wait_seconds(interval, elapsed) -> float:
    """Temps d'attente pour ne pas DÉRIVER quand le rendu+push prend du temps.

    Ordonnancement à date-butoir : on retire le temps déjà écoulé dans le
    cycle (collecte + rendu + subprocess liquidctl) de la cadence cible.
    Un cycle plus long que la cible n'attend pas du tout (``max(0, …)``).
    """
    try:
        elapsed = max(0.0, float(elapsed))
    except (TypeError, ValueError):
        elapsed = 0.0
    return max(0.0, interval_target_seconds(interval) - elapsed)


def _normalize_options(options):
    """Copie normalisée de la liste de capteurs à afficher."""
    if options is None:
        return list(DEFAULT_OPTIONS)
    return [str(o) for o in options]


# ── Détection ────────────────────────────────────────────────────────

def kraken_available() -> bool:
    """Vérifie si l'outil de l'écran LCD (krakenctl ou liquidctl) est dans le PATH."""
    return shutil.which(_active_cmd()) is not None


def _parse_list_output(stdout: str):
    """Lignes utiles de ``<outil> list`` + présence d'un Kraken NZXT."""
    devices = [line.strip() for line in (stdout or "").splitlines() if line.strip()]
    # Le vendor NZXT (1e71) est présent dans la sortie de liquidctl list
    kraken_found = any(
        NZXT_VENDOR_ID in line or "Kraken" in line or "NZXT" in line.upper()
        for line in devices
    )
    return devices, kraken_found


def _probe_device_list(binary: str) -> dict:
    """Lance ``<binary> list`` et résume le résultat (aucune exception levée)."""
    result = _run_cmd([binary, "list"])
    devices, kraken_found = _parse_list_output(result["stdout"])
    return {
        "binary": binary,
        # « exploitable » : commande réussie ET au moins une ligne de device.
        "usable": bool(result["ok"]) and bool(devices),
        "code": result["code"],
        "devices": devices,
        "kraken": kraken_found,
        "stderr": result["stderr"],
    }


def _probe_reason(probe: dict) -> str:
    """Explication lisible quand ``list`` n'a rien donné d'exploitable."""
    if probe["stderr"]:
        return probe["stderr"]
    if probe["code"] != 0:
        return f"{probe['binary']} list a échoué (code {probe['code']})"
    # Code 0 sans la moindre ligne : symptôme d'un binaire inopérant
    # (binaire factice de l'image, aucun hidraw exploitable…).
    return (f"{probe['binary']} list n'a renvoyé aucun périphérique "
            f"(code {probe['code']}, sortie vide)")


def kraken_detect() -> dict:
    """Vérifie si un Kraken NZXT est présent sur le bus USB.

    Retourne {"available": bool, "devices": list, "error": str|None}.

    Repli : si le binaire natif échoue (code != 0) ou ne renvoie rien (code 0
    et sortie vide — le cas d'un binaire factice), on retente avec
    ``liquidctl list``. Si liquidctl voit le Kraken, la session bascule sur
    liquidctl pour tous les appels suivants (statut, LCD, luminosité…).
    """
    if not kraken_available():
        return {
            "available": False,
            "devices": [],
            "error": "liquidctl n'est pas installé",
        }

    cmd = _active_cmd()
    probe = _probe_device_list(cmd)
    if not probe["usable"] and cmd != FALLBACK_CMD:
        reason = _probe_reason(probe)
        fallback = _probe_device_list(FALLBACK_CMD)
        if fallback["kraken"]:
            _logger.warning(
                "détection : %s inopérant (%s) — repli sur %s pour la session",
                cmd, reason, FALLBACK_CMD)
            _set_active_cmd(FALLBACK_CMD)
            probe = fallback
        elif fallback["usable"]:
            probe = fallback
        else:
            # Les deux outils sont muets : on remonte les deux raisons.
            both = f"{reason} ; repli {FALLBACK_CMD} : {_probe_reason(fallback)}"
            _logger.warning("détection impossible : %s", both)
            return {"available": True, "devices": [], "error": both}

    if not probe["usable"]:
        return {
            "available": True,
            "devices": [],
            "error": _probe_reason(probe),
        }
    return {
        "available": True,
        "devices": probe["devices"],
        "error": None if probe["kraken"]
        else "Aucun périphérique NZXT détecté",
    }


# ── Statut ───────────────────────────────────────────────────────────

# Clés du statut exposées par l'API (le front les affiche toutes).
STATUS_FIELDS = ("liquid_temperature", "pump_speed", "fan_speed")

# Libellés liquidctl → clé interne. Les libellés réels sont multi-mots
# (« Liquid temperature », « Fan speed », « Pump speed ») et ont varié
# selon les versions/modèles (Kraken X plat, Kraken Z en arbre, JSON).
# Les patterns sont testés du plus spécifique au plus générique, sans
# tenir compte de la casse, sur la ligne COMPLÈTE.
_STATUS_LABEL_PATTERNS = {
    "liquid_temperature": (
        "liquid temperature", "coolant temperature", "water temperature",
        "temperature", "temp",
    ),
    "pump_speed": ("pump speed", "pump rpm"),
    "fan_speed": ("fan speed", "fan rpm"),
}

# Libellés français des clés (messages d'avertissement côté serveur).
STATUS_FIELD_LABELS = {
    "liquid_temperature": "température liquide",
    "pump_speed": "vitesse pompe",
    "fan_speed": "vitesse ventilos",
}

# Préfixes d'arbre / puces des sorties liquidctl : « ├── », « └── », « │ »,
# « |-- », « +-- », tirets, espaces (dont insécables).
_TREE_PREFIX_CHARS = " \t\u00a0\u202f│├└┌┐┘┤┬┴─═╌╭╰|+`-–—"

# Nombre : signe optionnel, milliers (espaces fines/insécables) puis
# décimales . ou , (localisation). Le premier groupe évite de tronquer
# « 2 117 rpm » en « 2 » ; le suffixe répétable capture les deux
# séparateurs des formats mixtes (« 1.234,5 » → 1234,5).
_NUMBER_RE = re.compile(
    r"[-+]?\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d+)*"
    r"|[-+]?\d+(?:[.,]\d+)*"
)


def _parse_float(value):
    """Extrait un nombre d'une valeur type ``'35.2°C'``, ``'2 117 rpm'``, ``35.2``.

    Tolère unités collées ou séparées, milliers espacés, virgule décimale,
    signe et espaces insécables. Retourne ``None`` si aucun nombre n'est
    trouvé — jamais d'exception, jamais de zéro inventé.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace("\u00a0", " ").replace("\u202f", " ")
    match = _NUMBER_RE.search(text)
    if not match:
        return None
    return _number_to_float(match.group())


def _number_to_float(token: str):
    """Normalise un jeton numérique (milliers, virgule décimale) en float."""
    token = token.replace(" ", "")
    if "," in token and "." in token:
        # Le DERNIER séparateur est la décimale, l'autre un millier.
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif "," in token:
        entier, _, fraction = token.partition(",")
        # « 35,2 » → décimale ; « 2,117 » → milliers. Les valeurs liquidctl
        # n'utilisent jamais de milliers : un groupe de 3 chiffres
        # exactement est la signature d'un séparateur de milliers.
        token = entier + ("." if len(fraction) != 3 else "") + fraction
    try:
        return float(token)
    except ValueError:
        return None


def _classify_status_label(label: str):
    """Associe un libellé liquidctl (« Liquid temperature »…) à une clé."""
    if not label:
        return None
    low = label.lower()
    for key, patterns in _STATUS_LABEL_PATTERNS.items():
        if any(pattern in low for pattern in patterns):
            return key
    return None


def _value_for_label(text: str, key: str):
    """Valeur numérique qui SUIT le libellé ``key`` dans ``text``.

    On cherche après le libellé pour ne jamais capturer un chiffre contenu
    dans le libellé lui-même (ex. « LED 1 »).
    """
    low = text.lower()
    for pattern in _STATUS_LABEL_PATTERNS[key]:
        idx = low.find(pattern)
        if idx >= 0:
            return _parse_float(text[idx + len(pattern):])
    return None


def _parse_status_text(raw: str) -> dict:
    """Extrait les capteurs d'une sortie ``liquidctl status`` en texte.

    Tolérant par construction : arborescence ├──/└──/│ ou « |-- », casse
    libre, espaces multiples, libellés multi-mots, unités collées ou
    séparées, décimales . ou ,. Retourne ``{clé: float}`` pour les seules
    valeurs reconnues ET numériques ; les autres restent ABSENTES (le
    statut les signalera comme indisponibles, sans les confondre avec 0).
    """
    data = {}
    for line in (raw or "").splitlines():
        cleaned = line.strip().lstrip(_TREE_PREFIX_CHARS)
        if not cleaned:
            continue
        key = _classify_status_label(cleaned)
        if key is None or key in data:
            continue
        number = _value_for_label(cleaned, key)
        if number is not None:
            data[key] = number
    return data


def _iter_status_entries(status):
    """Parcourt un statut JSON en paires (libellé, valeur).

    Deux formes acceptées : la forme RÉELLE de ``liquidctl status --json``
    (liste de ``{"key", "value", "unit"}``) et la variante dict
    ``{label: valeur | {"value": …}}`` (robustesse/versions futures).
    """
    if isinstance(status, dict):
        for label, entry in status.items():
            if isinstance(entry, dict) and "value" in entry:
                yield str(label), entry["value"]
            else:
                yield str(label), entry
    elif isinstance(status, list):
        for entry in status:
            if not isinstance(entry, dict):
                continue
            label = entry.get("key", entry.get("label"))
            if label is None:
                continue
            yield str(label), entry.get("value")


def _parse_status_json(raw: str):
    """Extrait les capteurs d'une sortie ``liquidctl status --json``.

    Accepte la liste de devices (format documenté), un objet unique, ou
    un dict direct. Retourne ``(data, reconnu)`` : ``reconnu`` distingue
    « ce n'était pas du JSON liquidctl » (→ repli texte) de « du JSON
    sans les valeurs » (→ indisponibilité explicite).
    """
    if not raw or not raw.strip():
        return {}, False
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}, False

    devices = payload if isinstance(payload, list) else [payload]
    data = {}
    for device in devices:
        if not isinstance(device, dict):
            continue
        status = device.get("status")
        if not isinstance(status, (dict, list)):
            continue
        for label, value in _iter_status_entries(status):
            key = _classify_status_label(label)
            if key is None or key in data:
                continue
            if not isinstance(value, (str, int, float)) or isinstance(value, bool):
                continue  # listes (canaux RGB…), None, booléens
            number = _parse_float(value)
            if number is not None:
                data[key] = number
    return data, True


# Support de `liquidctl status --json` (liquidctl ≥ 1.5) : inconnu au
# premier appel, puis mémorisé pour la session — évite un double
# subprocess à chaque interrogation si la version ne le supporte pas.
_json_status_probe = None


def _status_command(use_json: bool):
    """Commande `liquidctl status` (JSON ou texte), filtre Kraken inclus."""
    args = [_active_cmd(), "--match", KRAKEN_MATCH, "status"]
    if use_json:
        args.append("--json")
    return args


def kraken_status() -> dict:
    """Récupère le statut du Kraken (température liquide, vitesses).

    La sortie de ``liquidctl status`` est préférée en JSON (``--json``,
    le plus robuste aux variations de format), avec repli sur le texte
    (parseur tolérant : arbre/plat, libellés multi-mots, unités,
    décimales).

    Retourne ``{"ok", "data", "raw", "error", "missing", "source"}`` :
    - ``ok`` : la commande liquidctl a RÉUSSI (pas « toutes les valeurs
      trouvées ») ; ``data`` reste vide en cas d'échec ;
    - ``data`` : valeurs extraites ; une clé ABSENTE est indisponible —
      jamais remplacée par un zéro (0 est une valeur légitime) ;
    - ``error`` : None si complet, sinon explication (échec commande,
      sortie non reconnue, valeurs non remontées) — aussi journalisée ;
    - ``missing`` : clés de ``STATUS_FIELDS`` non extraites ;
    - ``source`` : "json" | "text" (None si la commande a échoué).
    """
    if not kraken_available():
        return {
            "ok": False, "data": {}, "raw": "",
            "error": "liquidctl n'est pas installé",
            "missing": list(STATUS_FIELDS), "source": None,
        }

    global _json_status_probe
    data, raw, source = {}, "", None

    # 1) Tentative JSON (`liquidctl status --json`) si la version le supporte.
    if _json_status_probe is not False:
        result = _run_cmd(_status_command(True))
        if result["ok"]:
            data, recognized = _parse_status_json(result["stdout"])
            if recognized:
                _json_status_probe = True
                raw, source = result["stdout"], "json"
            else:
                _json_status_probe = False
                _logger.debug(
                    "liquidctl status --json non exploitable (code=%s) : repli texte",
                    result["code"])
        else:
            _json_status_probe = False
            _logger.debug(
                "liquidctl status --json indisponible (code=%s, stderr=%r) : repli texte",
                result["code"], result["stderr"][:200])

    # 2) Repli texte (toutes versions confondues).
    if source is None:
        result = _run_cmd(_status_command(False))
        if not result["ok"]:
            error = result["stderr"] or "liquidctl status a échoué"
            _logger.warning("liquidctl status a échoué (code=%s) : %s",
                            result["code"], error[:300])
            return {
                "ok": False, "data": {}, "raw": result["stdout"] or result["stderr"],
                "error": error, "missing": list(STATUS_FIELDS), "source": None,
            }
        data = _parse_status_text(result["stdout"])
        raw, source = result["stdout"], "text"

    # 3) Indisponibilité EXPLICITE : ne jamais rendre des tirets muets.
    missing = [k for k in STATUS_FIELDS if k not in data]
    error = None
    if len(missing) == len(STATUS_FIELDS):
        error = ("Sortie liquidctl non reconnue : aucune valeur extraite "
                 f"(source={source}) — voir la sortie brute")
    elif missing:
        details = ", ".join(STATUS_FIELD_LABELS[k] for k in missing)
        error = f"Valeurs non remontées par liquidctl : {details}"
    if error:
        _logger.warning("Kraken : %s", error)

    return {
        "ok": True, "data": data, "raw": raw,
        "error": error, "missing": missing, "source": source,
    }


# ── Actions ──────────────────────────────────────────────────────────

def kraken_initialize() -> dict:
    """Initialise le Kraken (requis après chaque boot à froid)."""
    result = _run_cmd([_active_cmd(), "--match", KRAKEN_MATCH, "initialize", "all"])
    return {
        "ok": result["ok"],
        "message": result["stdout"] or result["stderr"] or "Initialisation terminée",
        "error": None if result["ok"] else (result["stderr"] or "Échec de l'initialisation"),
    }


def kraken_set_lcd_mode(mode: str) -> dict:
    """Règle le mode de l'écran LCD.

    mode = "liquid" : affiche la température du liquide en continu (auto).
    """
    valid = {"liquid"}
    if mode not in valid:
        return {"ok": False, "error": f"Mode LCD invalide : {mode}"}

    result = _run_cmd([_active_cmd(), "--match", KRAKEN_MATCH,
                       "set", "lcd", "screen", mode])
    if result["ok"]:
        kraken_update_settings(lcd={"mode": mode})
    return {
        "ok": result["ok"],
        "message": result["stdout"] or result["stderr"] or f"Mode '{mode}' appliqué",
        "error": None if result["ok"] else (result["stderr"] or "Échec du réglage du mode"),
    }


def _image_command(binary: str, action: str, image_path: str) -> list:
    """Commande d'affichage d'image (``binary`` = krakenctl ou liquidctl)."""
    return [binary, "--match", KRAKEN_MATCH,
            "set", "lcd", "screen", action, image_path]


def kraken_set_lcd_image(image_path: str, animated: bool = False) -> dict:
    """Affiche une image (PNG/JPEG) ou un GIF animé sur l'écran LCD."""
    if not Path(image_path).is_file():
        return {"ok": False, "error": f"Fichier introuvable : {image_path}"}

    action = "gif" if animated else "static"
    binary = _active_cmd()
    if animated and binary != FALLBACK_CMD:
        # Le binaire natif ne ré-encode pas les GIF animés (il répondrait
        # code 4) : appel direct à liquidctl, qui le fait via Pillow.
        binary = "liquidctl"
    result = _run_cmd(_image_command(binary, action, image_path))
    if (not result["ok"] and result["code"] == NATIVE_UNSUPPORTED_CODE
            and binary != "liquidctl"):
        # Format d'image non décodable par le binaire natif : repli liquidctl.
        _logger.debug(
            "krakenctl: %s non pris en charge (code %s) : repli liquidctl",
            action, result["code"])
        result = _run_cmd(_image_command("liquidctl", action, image_path))
    return {
        "ok": result["ok"],
        "message": result["stdout"] or result["stderr"] or f"Image {action} affichée",
        "error": None if result["ok"] else (result["stderr"] or f"Échec de l'affichage {action}"),
    }


def kraken_set_lcd_brightness(value: int) -> dict:
    """Règle la luminosité de l'écran (0-100)."""
    try:
        value = max(0, min(100, int(value)))
    except (TypeError, ValueError):
        return {"ok": False, "error": f"Luminosité invalide : {value}"}

    result = _run_cmd([_active_cmd(), "--match", KRAKEN_MATCH,
                       "set", "lcd", "screen", "brightness", str(value)])
    if result["ok"]:
        kraken_update_settings(lcd={"brightness": value})
    return {
        "ok": result["ok"],
        "message": result["stdout"] or result["stderr"] or f"Luminosité réglée à {value}%",
        "error": None if result["ok"] else (result["stderr"] or "Échec du réglage de luminosité"),
    }


def kraken_set_lcd_orientation(value: int) -> dict:
    """Règle l'orientation de l'écran (0/90/180/270)."""
    valid = {0, 90, 180, 270}
    try:
        value = int(value)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"Orientation invalide : {value}"}
    if value not in valid:
        return {"ok": False, "error": f"Orientation invalide (0/90/180/270) : {value}"}

    result = _run_cmd([_active_cmd(), "--match", KRAKEN_MATCH,
                       "set", "lcd", "screen", "orientation", str(value)])
    if result["ok"]:
        kraken_update_settings(lcd={"orientation": value})
    return {
        "ok": result["ok"],
        "message": result["stdout"] or result["stderr"] or f"Orientation réglée à {value}°",
        "error": None if result["ok"] else (result["stderr"] or "Échec du réglage d'orientation"),
    }


def kraken_save_image(data: bytes, is_gif: bool) -> str:
    """Sauvegarde une image uploadée dans le dossier de stockage.

    Annulabilité (Save/Cancel) : l'ancienne image (screen.png/screen.gif)
    est copiée dans ``~/.config/ballistix/kraken/backups/`` AVANT d'être
    écrasée, et restaurée par POST /api/restore (purgée par /api/save).

    Retourne le chemin absolu du fichier sauvegardé.
    """
    filename = GIF_NAME if is_gif else IMAGE_NAME
    dest = _store_dir() / filename
    _backup_existing(dest, _backup_dir())
    dest.write_bytes(data)
    return str(dest)


def kraken_decode_b64(data_b64: str) -> bytes:
    """Décode une chaîne base64 (avec ou sans préfixe data:...;base64,)."""
    if data_b64.startswith("data:"):
        # Format data URI : data:image/png;base64,XXXX
        data_b64 = data_b64.split(",", 1)[1] if "," in data_b64 else data_b64
    return base64.b64decode(data_b64)


# ── Gallery (diaporama) ──────────────────────────────────────────────

def kraken_gallery_list() -> dict:
    """Liste les fichiers du dossier gallery.

    Retourne {"ok": bool, "files": [{"name": str, "size": int, "is_gif": bool}], "error": str|None}.
    """
    d = _gallery_dir()
    files = []
    try:
        for f in sorted(d.iterdir(), key=lambda x: x.name.lower()):
            if f.is_file():
                files.append({
                    "name": f.name,
                    "size": f.stat().st_size,
                    "is_gif": f.suffix.lower() == ".gif",
                })
    except Exception as e:
        return {"ok": False, "files": [], "error": str(e)}
    return {"ok": True, "files": files, "error": None}


def kraken_gallery_add(data: bytes, filename: str) -> dict:
    """Ajoute une image/GIF dans le dossier gallery.

    Sécurise le nom de fichier (pas de path traversal) et évite
    les doublons en suffixant (2), (3)...
    """
    safe = Path(filename).name  # Ne garde que le nom de base
    if not safe or safe in ("", ".", ".."):
        return {"ok": False, "error": "Nom de fichier invalide"}
    ext = Path(safe).suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"):
        return {"ok": False, "error": f"Extension non supportée : {ext}"}

    d = _gallery_dir()
    dest = _unique_path(d, safe)
    try:
        dest.write_bytes(data)
    except Exception as e:
        return {"ok": False, "error": f"Sauvegarde impossible : {e}"}
    # Annulabilité : mémorise l'ajout (retiré par POST /api/restore,
    # oublié par POST /api/save).
    _register_gallery_add(dest.name)
    return {"ok": True, "name": dest.name, "error": None}


def kraken_gallery_delete(name: str) -> dict:
    """Supprime un fichier du dossier gallery.

    Annulabilité : le fichier est DÉPLACÉ vers la corbeille
    (``~/.config/ballistix/kraken/trash/``) au lieu d'un unlink. La
    purge est faite par POST /api/save, la restauration par /api/restore.
    """
    safe = Path(name).name
    dest = _gallery_dir() / safe
    if not dest.is_file():
        return {"ok": False, "error": f"Fichier introuvable : {name}"}
    try:
        trash = _trash_dir() / safe
        if not trash.exists():
            # Première version rencontrée dans la session = référence.
            shutil.copy2(dest, trash)
        dest.unlink()
    except Exception as e:
        return {"ok": False, "error": f"Suppression impossible : {e}"}
    return {"ok": True, "error": None}


# ── Annulabilité des fichiers (Save / Cancel) ────────────────────────

def kraken_commit_file_changes() -> dict:
    """Purge les sauvegardes temporaires (appelé par POST /api/save).

    L'état courant devient la référence : plus rien à restaurer.
    """
    counts = {"screens": 0, "gallery": 0, "added_forgotten": 0}
    for directory, key in ((_backup_dir(), "screens"), (_trash_dir(), "gallery")):
        for f in directory.iterdir():
            if f.is_file():
                try:
                    f.unlink()
                    counts[key] += 1
                except OSError:
                    pass
    counts["added_forgotten"] = len(_load_session().get("gallery_added", []))
    _save_session([])
    return counts


def kraken_restore_file_changes() -> dict:
    """Restaure les fichiers depuis backups/ et trash/ (POST /api/restore).

    1. Les images d'écran sauvegardées reviennent dans le dossier de stockage.
    2. Les fichiers en corbeille reviennent dans la gallery (si un fichier
       du même nom ajouté pendant la session est présent, il cède la place).
    3. Les fichiers ajoutés pendant la session (journal session.json) et
       encore présents sont retirés : l'ajout aussi est annulable.
    """
    counts = {"screens": 0, "gallery": 0, "added_removed": 0}
    store = _store_dir()
    gallery = _gallery_dir()
    session = _load_session()
    added = list(session.get("gallery_added", []))

    # 1) Images d'écran écrasées
    for f in sorted(_backup_dir().iterdir()):
        if not f.is_file():
            continue
        try:
            shutil.move(str(f), str(store / f.name))
            counts["screens"] += 1
        except OSError:
            pass

    # 2) Corbeille gallery
    for f in sorted(_trash_dir().iterdir()):
        if not f.is_file():
            continue
        dest = gallery / f.name
        try:
            if dest.exists():
                if f.name in added:
                    # Ré-ajout pendant la session : l'ajout cède la place
                    dest.unlink()
                    added.remove(f.name)
                else:
                    dest = _unique_path(gallery, f.name)
            shutil.move(str(f), str(dest))
            counts["gallery"] += 1
        except OSError:
            pass

    # 3) Ajouts de la session encore présents
    for name in added:
        p = gallery / Path(name).name
        if p.is_file():
            try:
                p.unlink()
                counts["added_removed"] += 1
            except OSError:
                pass

    _save_session([])
    return counts


# ── Threads d'affichage (monitoring / gallery) ──────────────────────

def kraken_stop_display() -> dict:
    """Arrête le thread d'affichage actif (monitoring ou gallery)."""
    global _active_thread, _stop_event
    with _display_lock:
        if _stop_event:
            _stop_event.set()
        thread = _active_thread
        _active_thread = None
    if thread and thread.is_alive():
        # Join BORNÉ : un thread arrêté en plein sous-processus liquidctl
        # (max CMD_TIMEOUT) ne doit pas geler l'appelant. Il est daemon et
        # sort seul : son stop_event est déjà armé.
        thread.join(timeout=DISPLAY_JOIN_TIMEOUT)
        if thread.is_alive():
            _logger.info("kraken : thread d'affichage encore en fin de cycle "
                         "(join %ss)", DISPLAY_JOIN_TIMEOUT)
    kraken_update_settings(display={"mode": None})
    return {"ok": True, "message": "Affichage automatique arrêté"}


def _display_thread_status() -> dict:
    """État du thread d'affichage actif."""
    global _active_thread
    with _display_lock:
        t = _active_thread
        if t and t.is_alive():
            return {"running": True, "name": t.name}
    return {"running": False, "name": None}


def _start_display_thread(target, name):
    """Arrête le thread courant puis démarre ``target(stop_event)``.

    Le ``stop_event`` est créé ICI et passé au thread (jamais lu via la
    globale) : un redémarrage ne peut pas « désarmer » un thread plus
    récent. Retourne l'Event du nouveau thread.
    """
    global _active_thread, _stop_event
    kraken_stop_display()
    stop_event = threading.Event()
    thread = threading.Thread(target=target, args=(stop_event,),
                              name=name, daemon=True)
    _reset_display_health()
    with _display_lock:
        _stop_event = stop_event
        _active_thread = thread
        thread.start()
    return stop_event


def kraken_display_status() -> dict:
    """État du thread d'affichage + santé + réglages mémorisés.

    Utilisé par GET /api/kraken/display/status : liquidctl ne remonte
    rien, donc mode/palette/options/interval viennent de l'état mémoire.
    ``running`` = thread vivant ; ``failures``/``last_error`` = santé du
    dernier cycle (un échec liquidctl n'est plus silencieux).
    """
    status = _display_thread_status()
    with _state_lock:
        status.update(dict(_settings["display"]))
    status.update(_display_health_snapshot())
    status["active"] = status.get("mode") in ("monitor", "gallery")
    status["healthy"] = bool(status.get("running")) and \
        not status.get("failures")
    return status


def kraken_gallery_start(interval: float = DEFAULT_INTERVAL) -> dict:
    """Démarre le diaporama : affiche chaque image à tour de rôle."""
    interval = normalize_interval(interval)

    gallery = kraken_gallery_list()
    files = [f for f in gallery.get("files", [])]
    if not files:
        return {"ok": False, "error": "La gallery est vide — ajoutez des images d'abord"}

    def _gallery_loop(stop_event):
        idx = 0
        while not stop_event.is_set():
            cycle_start = time.monotonic()
            # Tout le corps est protégé : une exception (fichier disparu,
            # rendu, liquidctl…) ne doit JAMAIS tuer le thread en silence.
            try:
                _record_display_cycle()
                f = files[idx % len(files)]
                path = str(_gallery_dir() / f["name"])
                if not _push_lcd_image(path, animated=f.get("is_gif", False),
                                       context="gallery"):
                    stop_event.wait(max(5.0, MIN_LOOP_WAIT))
                    continue
                idx += 1
            except Exception as exc:
                _record_display_failure(f"gallery : cycle en échec — {exc}")
                _logger.exception("kraken gallery : cycle en échec")
                stop_event.wait(max(5.0, MIN_LOOP_WAIT))
                continue
            # Date-butoir : le push liquidctl est décompté de la cadence,
            # avec un plancher réel pour ne pas marteler liquidctl.
            elapsed = time.monotonic() - cycle_start
            _loop_wait(stop_event, interval, elapsed)

    _start_display_thread(_gallery_loop, "kraken-gallery")
    kraken_update_settings(display={"mode": "gallery", "interval": interval})
    return {"ok": True, "message": f"Diaporama démarré ({len(files)} fichier(s), {_interval_label(interval)})"}


def _render_monitor_frame(stats, path, palette, layout, options, now=None,
                          timezone=None) -> bool:
    """Appelle le moteur de rendu (palette × disposition × fuseau).

    Un test peut remplacer ``render_monitoring_image`` par un faux de
    l'ANCIENNE signature (``theme_name`` positionnel) : on adapte l'appel
    selon les paramètres réellement exposés (``timezone`` inclus).
    """
    from .monitor import render_monitoring_image
    try:
        params = inspect.signature(render_monitoring_image).parameters
    except (TypeError, ValueError):
        params = {}
    if "layout" in params and "palette" in params:
        kwargs = {"timezone": timezone} if "timezone" in params else {}
        return render_monitoring_image(
            stats, path, options=options, now=now, palette=palette,
            layout=layout, **kwargs
        )
    return render_monitoring_image(stats, path, palette, options)


def _normalize_timezone(value):
    """Fuseau reçu (None = heure locale) — jamais d'exception."""
    from .monitor import normalize_timezone
    return normalize_timezone(value)


def kraken_monitor_start(interval: float = DEFAULT_INTERVAL, theme: str = None,
                         options: list = None, palette: str = None,
                         layout: str = None, timezone=KEEP_TIMEZONE) -> dict:
    """Démarre le monitoring : génère une image de stats et l'envoie.

    Nécessite Pillow + psutil (module ballistix.monitor). ``interval``
    accepte la sentinelle ``"asap"`` (aucune attente entre deux images).
    Le rendu combine ``palette`` × ``layout`` × ``options`` × ``timezone`` ;
    l'ancien paramètre ``theme`` reste accepté (→ palette, layout inchangé).
    ``timezone=KEEP_TIMEZONE`` conserve le fuseau mémorisé ; ``None`` le
    réinitialise à l'heure locale du processus. Le fuseau est appliqué à
    chaque rendu (bascule DST suivie à chaud).
    """
    try:
        from .monitor import collect_system_stats, monitor_available
    except ImportError:
        return {"ok": False, "error": "Module de monitoring indisponible (Pillow/psutil manquants)"}

    if not monitor_available():
        return {"ok": False, "error": "Pillow et/ou psutil ne sont pas installés — le mode monitoring est indisponible"}

    with _state_lock:
        current = dict(_settings["display"])
    new_palette = palette or theme or current.get("palette") or "data_center"
    new_layout = layout or current.get("layout") or "duo"
    new_timezone = (current.get("timezone") if timezone is KEEP_TIMEZONE
                    else _normalize_timezone(timezone))
    interval = normalize_interval(interval)
    options = _normalize_options(options)
    screen_path = str(_store_dir() / "monitor.png")
    # Nombre de cycles entre deux relevés liquidctl de la température du
    # liquide (5 à l'intervalle par défaut de 2 s).
    liquid_poll_every = liquid_temp_poll_interval(interval)
    liquid_cache = {"value": None}
    cycle_index = 0

    def _monitor_loop(stop_event):
        nonlocal cycle_index
        while not stop_event.is_set():
            cycle_start = time.monotonic()
            # Tout le corps est protégé : une exception (collecte, rendu PIL,
            # liquidctl…) ne doit JAMAIS tuer le thread en silence — c'était
            # la cause du LCD figé (thread mort, mode resté à « monitor »).
            try:
                _record_display_cycle()
                cycle_index += 1
                stats = collect_system_stats()
                # Température du liquide : SOUS-PROCESSUS liquidctl coûteux
                # → sondée tous les N cycles seulement (1er cycle inclus),
                # la dernière valeur connue est réutilisée entre deux
                # sondages. Un échec de liquidctl conserve la valeur en
                # cache au lieu de casser le cycle.
                if (cycle_index - 1) % liquid_poll_every == 0:
                    try:
                        s = kraken_status()
                        if (s.get("ok")
                                and s.get("data", {}).get("liquid_temperature")
                                is not None):
                            liquid_cache["value"] = \
                                s["data"]["liquid_temperature"]
                    except Exception:
                        _logger.debug(
                            "kraken monitor : relevé liquidctl impossible",
                            exc_info=True)
                # Jamais lu (None) → on n'ajoute RIEN : le rendu affiche
                # « indisponible » au lieu d'une valeur périmée inventée.
                if liquid_cache["value"] is not None:
                    stats["liquid_temp"] = liquid_cache["value"]
                if _render_monitor_frame(stats, screen_path, new_palette,
                                         new_layout, options,
                                         timezone=new_timezone):
                    _push_lcd_image(screen_path, animated=False,
                                    context="monitor")
                else:
                    _record_display_failure(
                        "monitor : rendu de l'image impossible")
                    _logger.warning("kraken monitor : rendu impossible")
            except Exception as exc:
                _record_display_failure(f"monitor : cycle en échec — {exc}")
                _logger.exception("kraken monitor : cycle en échec")
            # Date-butoir : le rendu + le push liquidctl sont décomptés,
            # avec un plancher réel (jamais d'enchaînement continu).
            elapsed = time.monotonic() - cycle_start
            _loop_wait(stop_event, interval, elapsed)

    _start_display_thread(_monitor_loop, "kraken-monitor")
    kraken_update_settings(display={
        "mode": "monitor",
        "theme": new_palette,
        "palette": new_palette,
        "layout": new_layout,
        "timezone": new_timezone,
        "options": options,
        "interval": interval,
    })
    return {"ok": True,
            "message": f"Monitoring démarré ({new_palette}/{new_layout}, {_interval_label(interval)})"}


def _interval_label(interval) -> str:
    """Libellé humain d'une cadence (jamais de FPS — contrainte liquidctl)."""
    if interval == ASAP_INTERVAL:
        return "le plus souvent possible"
    return f"une image toutes les {float(interval):.0f}s"


def liquid_temp_poll_interval(interval) -> int:
    """Nombre de cycles de monitoring entre deux relevés liquidctl (N ≥ 1).

    La température du liquide est une grandeur LENTE (inertie thermique) et
    son relevé coûte un sous-processus liquidctl : on la sonde toutes les
    ~``LIQUID_TEMP_TTL_SECONDS`` (10 s) au lieu de chaque cycle.

    - interval 2 s (défaut utilisateur) → 5 cycles ;
    - interval ≥ 10 s → 1 cycle (le cycle est déjà plus long que le TTL) ;
    - interval « asap » → cadence plancher ``MIN_INTERVAL`` (5 cycles).
    """
    target = interval_target_seconds(interval)
    if target <= 0.0:
        target = MIN_INTERVAL
    return max(1, int(round(LIQUID_TEMP_TTL_SECONDS / target)))


def kraken_display_reconfigure(interval=None, theme=None, options=None,
                               palette=None, layout=None,
                               timezone=KEEP_TIMEZONE) -> dict:
    """Applique en TEMPS RÉEL des réglages d'affichage (sans changer de mode).

    L'état mémoire est toujours mis à jour (palette/disposition/capteurs/
    intervalle/fuseau) : c'est lui que POST /api/save fige dans la référence.
    La SOURCE DE VÉRITÉ pour relancer la boucle est ce mode mémorisé —
    PAS l'état du thread : si ``mode == "monitor"`` (ou ``"gallery"``), le
    thread est (re)démarré même s'il est mort (exception, OOM, arrêt
    inattendu). Avant, un thread mort n'était JAMAIS ranimé par un réglage
    (palette/disposition/intervalle/fuseau) : seul « Monitor » le relançait.

    ``timezone=KEEP_TIMEZONE`` conserve le fuseau mémorisé ;
    ``None``/``"local"`` le réinitialise à l'heure locale du processus.

    Returns:
        L'état d'affichage résultant + ``restarted`` (thread relancé ?).
    """
    with _state_lock:
        mode = _settings["display"].get("mode")
        current = dict(_settings["display"])

    new_interval = (normalize_interval(interval)
                    if interval is not None
                    else current.get("interval", DEFAULT_INTERVAL))
    new_palette = palette or theme or current.get("palette") or "data_center"
    new_layout = layout or current.get("layout") or "duo"
    new_options = (_normalize_options(options)
                   if options is not None
                   else list(current.get("options") or DEFAULT_OPTIONS))
    new_timezone = (current.get("timezone") if timezone is KEEP_TIMEZONE
                    else _normalize_timezone(timezone))

    kraken_update_settings(display={
        "theme": new_palette,
        "palette": new_palette,
        "layout": new_layout,
        "timezone": new_timezone,
        "options": new_options,
        "interval": new_interval,
    })

    restarted = False
    error = None
    # SOURCE DE VÉRITÉ = le mode MÉMORISÉ (ce que l'utilisateur a demandé),
    # pas l'état du thread. Un thread mort est RANIMÉ par un simple réglage.
    if mode == "monitor":
        res = kraken_monitor_start(new_interval, palette=new_palette,
                                   layout=new_layout, options=new_options,
                                   timezone=new_timezone)
        restarted = bool(res.get("ok"))
        error = None if restarted else (res.get("error") or
                                        "Redémarrage du monitoring impossible")
    elif mode == "gallery":
        res = kraken_gallery_start(new_interval)
        restarted = bool(res.get("ok"))
        error = None if restarted else (res.get("error") or
                                        "Redémarrage du diaporama impossible")

    if error:
        _record_display_failure(f"reconfigure : {error}")
        _logger.warning("kraken reconfigure : %s", error)

    status = kraken_display_status()
    status["ok"] = True
    status["restarted"] = restarted
    status["error"] = error
    return status


def kraken_pending_changes() -> dict:
    """Fichiers modifiés pendant la session et encore annulables (Cancel).

    Miroir de la mécanique backups/trash/session.json : ce que Cancel
    défera. Utilisé par GET /api/kraken/pending pour alimenter le
    compteur « modifications non enregistrées » côté front.
    """
    def _names(directory: Path) -> list:
        try:
            return sorted(f.name for f in directory.iterdir() if f.is_file())
        except OSError:
            return []

    screens = _names(_backup_dir())
    gallery = _gallery_dir()
    gallery_added = [
        n for n in _load_session().get("gallery_added", [])
        if Path(n).name and (gallery / Path(n).name).is_file()
    ]
    gallery_added = sorted(set(gallery_added))
    gallery_deleted = _names(_trash_dir())
    return {
        "ok": True,
        "screens": screens,
        "gallery_added": gallery_added,
        "gallery_deleted": gallery_deleted,
        "count": len(screens) + len(gallery_added) + len(gallery_deleted),
        "error": None,
    }


def kraken_monitor_preview(theme: str = None, options: list = None,
                           palette: str = None, layout: str = None,
                           timezone=KEEP_TIMEZONE) -> dict:
    """Génère une image de monitoring de test (pour l'aperçu web).

    Combine ``palette`` × ``layout`` × ``options`` × ``timezone`` (le rendu
    de la combinaison courante — l'aperçu reflète donc l'heure du fuseau
    sélectionné). L'ancien paramètre ``theme`` reste accepté.

    Retourne {"ok": bool, "path": str|None, "error": str|None}.
    """
    try:
        from .monitor import collect_system_stats, monitor_available
    except ImportError:
        return {"ok": False, "path": None, "error": "Module de monitoring indisponible"}
    if not monitor_available():
        return {"ok": False, "path": None, "error": "Pillow/psutil manquants"}

    try:
        with _state_lock:
            current = dict(_settings["display"])
        new_palette = palette or theme or current.get("palette") or "data_center"
        new_layout = layout or current.get("layout") or "duo"
        new_timezone = (current.get("timezone") if timezone is KEEP_TIMEZONE
                        else _normalize_timezone(timezone))
        stats = collect_system_stats()
        s = kraken_status()
        if s["ok"] and s["data"].get("liquid_temperature") is not None:
            stats["liquid_temp"] = s["data"]["liquid_temperature"]
        path = str(_store_dir() / "monitor_preview.png")
        ok = _render_monitor_frame(stats, path, new_palette, new_layout, options,
                                   timezone=new_timezone)
        return {"ok": ok, "path": path if ok else None,
                "error": None if ok else "Rendu impossible"}
    except Exception as e:
        return {"ok": False, "path": None, "error": str(e)}
