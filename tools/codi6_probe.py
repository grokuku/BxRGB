#!/usr/bin/env python3
"""
codi6_probe.py — SONDE SÉRIE du contrôleur ARGB Gelid CODI6 (Arduino UNO CH340).

⚠ OUTIL DE TEST — CE N'EST **PAS** UNE SONDE EN LECTURE SEULE.
Contrairement à ``tools/aura_probe.py`` (qui n'émet que deux requêtes
d'identification), ce script contient VOLONTAIREMENT les opcodes d'ÉCRITURE
du firmware CODI6 (``CH n MODE|COLOR|COLOR2|SPEED|BRIGHT|DIR|LEDS``,
``GLOBAL FPS``, ``APPLY``, ``SAVE``) : c'est son rôle — rallumer le boîtier
et/ou rejouer une configuration quand le daemon n'est pas joignable.
``SAVE`` écrit l'EEPROM du MCU (l'état survit alors au prochain reset) ;
sans ``--save``, tout reste en RAM et disparaît au prochain redémarrage.

À lancer quand le daemon BxRGB n'est PAS en train de tenir le port série
(il l'ouvre en EXCLUSIF : ``EBUSY``) :

    # dans le conteneur (le boîtier est visible sur /dev/ttyUSB0)
    docker stop bxrgb
    docker run --rm -it --privileged -v /dev:/dev \\
        -v ~/.config/ballistix:/root/.config/ballistix \\
        ghcr.io/grokuku/bxrgb:latest python3 /app/tools/codi6_probe.py --on
    docker start bxrgb

    # ou depuis la racine du dépôt, sur une machine qui voit le matériel
    python3 tools/codi6_probe.py --on --save
    python3 tools/codi6_probe.py --from-config --on

Dépendances : **stdlib Python 3.8+ uniquement** (``os.open`` + ``termios`` +
``select``) ; ``pyserial`` est utilisé en REPLI s'il est installé (plateforme
sans ``termios``), mais n'est jamais requis. Le script n'importe PAS
``ballistix`` : il est autonome et tourne depuis n'importe quel répertoire.

Ce que fait la sonde (dans l'ordre) :
  1. résolution du port (``--port``, sinon ``/dev/serial/by-id/usb-1a86*``,
     puis sysfs VID:PID ``1a86:7523``, puis ``/dev/ttyUSB*``) ;
  2. ouverture, attente ``--settle`` (2 s : l'ouverture pulse DTR et
     l'Arduino redémarre), puis ``PING`` réessayé jusqu'à ``--ping-wait``
     (10 s, 3 s entre essais) — ``PONG 1`` attendu, ``BOOT x.y.z`` affiché ;
  3. ``VERSION`` puis ``STATE`` (décodé : une ligne par canal + FPS) ;
  4. les actions demandées : ``--on`` (blanc 30 % sur les canaux 1..4),
     ``--on --from-config`` (rejoue ``config.json``), ``--save``, ``--send``.

Codes de sortie : 0 si le MCU a répondu (``PONG``), 1 sinon (avec la cause :
port occupé, port introuvable, aucune réponse…).

Protocole (115200 8N1, ASCII, 95 caractères max, insensible à la casse) :
voir ``firmware/codi6/README.md``.
"""

import argparse
import errno
import glob
import json
import os
import select
import sys
import time
from pathlib import Path

# ── Constantes matérielles / protocole ───────────────────────────────
BAUDRATE = 115200
CODI6_VID = "1a86"                       # WCH CH340 (Arduino UNO « clone »)
CODI6_PID = "7523"
BY_ID_GLOB = "/dev/serial/by-id/usb-1a86*"
DEV_ROOT = "/dev"
SYSFS_TTY_ROOT = "/sys/class/tty"

DEFAULT_TIMEOUT = 2.0        # lecture d'une réponse (s)
DEFAULT_SETTLE = 2.0         # après ouverture (reset DTR de l'Arduino)
DEFAULT_PING_WAIT = 10.0     # attente totale du PONG (s)
DEFAULT_PING_DELAY = 3.0     # délai entre deux PING (s)

DEFAULT_BRIGHT = 30          # % — 72 LED à blanc à 100 % font chuter l'alim
DEFAULT_LEDS = 18
DEFAULT_FPS = 25
WIRED_CHANNELS = (1, 2, 3, 4)   # canaux câblés (D6, D5, D3, D9)
MAX_CHANNELS = 6
MAX_LEDS_PER_CHANNEL = 90
MAX_TOTAL_LEDS = 192
MAX_LINE = 95

WHITE = (255, 255, 255)
DEFAULT_COLOR = (255, 80, 0)
DEFAULT_COLOR2 = (255, 0, 0)

# Format du STATE : 13 champs en 2.0.0 (anim + palette), 7 en 1.x (mode).
STATE_FIELDS_V2 = 13
ANIMS = ("off", "static", "pulse", "incandescence", "scroll")
PALETTES = ("uni", "deux", "degrade", "arcenciel", "feu")
DIRECTIONS = ("fwd", "rev", "bounce")
# Migration des anciens modes monolithiques → (anim, palette). Miroir de
# ballistix/config.py:CODI6_LEGACY_EFFECTS et de firmware/codi6/state.h.
LEGACY_EFFECTS = {
    "off": ("off", "uni"),
    "static": ("static", "uni"),
    "rainbow": ("scroll", "arcenciel"),
    "breathe": ("pulse", "uni"),
    "chase": ("scroll", "deux"),
    "fire": ("incandescence", "uni"),
}

CONFIG_HINT = os.path.join("~", ".config", "ballistix", "config.json")

# ── Table des réponses du firmware ───────────────────────────────────
ERROR_DESCRIPTIONS = {
    "UNKNOWN_CMD": "commande ou champ inconnu, nombre d'arguments incorrect",
    "BAD_CH": "canal hors 1..6 (ou non numérique)",
    "BAD_VALUE": ("valeur hors bornes, couleur malformée, direction inconnue, "
                  "quota de LED dépassé ou écriture EEPROM non confirmée"),
    "TOO_LONG": "ligne > 95 caractères (ignorée jusqu'au '\\n' suivant)",
}

REPLY_HELP = """\
Table de décodage des réponses du firmware CODI6
------------------------------------------------
  PONG 1                  réponse à PING : le firmware est vivant
  VERSION x.y.z           version du firmware (réponse à VERSION)
  BOOT x.y.z              émis par setup() à chaque démarrage (reset DTR)
  STATE 1:18,incandescence,uni,255,80,0,255,0,0,50,60,fwd,30;FPS=n
                          état complet (format 2.0.0) : id:leds,anim,palette,
                          r,g,b, r2,g2,b2, speed, brightness, dir, depth
                          par canal, puis la cadence globale
                          (format 1.x : id:leds,mode,r,g,b,speed,brightness)
  OK <commande>           commande acceptée (ex. OK APPLY, OK CH 1 MODE 5,
                          OK GLOBAL FPS 25, OK SAVE)
  ERR UNKNOWN_CMD         commande ou champ inconnu, arguments incorrects
  ERR BAD_CH              canal hors 1..6 (ou non numérique)
  ERR BAD_VALUE           valeur hors bornes, couleur malformée, direction
                          inconnue, quota de LED dépassé (> 192 au total),
                          ou EEPROM non confirmée par le CRC (SAVE)
  ERR TOO_LONG            ligne > 95 caractères (ignorée jusqu'au '\\n')

  « aucune réponse »      timeout : MCU muet, port occupé, ou carte qui
                          vient de redémarrer (voir BOOT)
"""


# ═══════════════════════════════════════════════════════════════════
# Décodage des réponses (fonctions pures — testables sans matériel)
# ═══════════════════════════════════════════════════════════════════

def decode_state(line):
    """Décode une ligne ``STATE …`` en structure Python (jamais d'exception).

    Deux formats sont acceptés (le firmware 2.0.0 et les anciens 1.x) :

      * **v2** (13 champs) : ``id:leds,anim,palette,r,g,b,r2,g2,b2,speed,
        brightness,dir,depth`` ;
      * **v1** (7 champs) : ``id:leds,mode,r,g,b,speed,brightness`` — le
        couple (anim, palette) est alors déduit de la table de migration.

    Returns:
        ``{"ok": bool, "raw": str, "format": 1|2|None, "channels": [...],
        "fps": int|None, "error": str|None}``. Chaque canal v2 porte
        ``id, leds, anim, palette, colors, color, color2, speed, brightness,
        direction, depth`` (un canal v1 porte ``mode`` en plus de ``color``).
    """
    raw = (line or "").strip()
    result = {"ok": False, "raw": raw, "format": None, "channels": [],
              "fps": None, "error": None}
    if not raw.upper().startswith("STATE"):
        result["error"] = "réponse inattendue (STATE attendu)"
        return result
    body = raw[5:].strip()
    for token in body.split(";"):
        token = token.strip()
        if not token:
            continue
        if token.upper().startswith("FPS="):
            try:
                result["fps"] = int(token[4:])
            except ValueError:
                result["error"] = "FPS illisible : %r" % token
            continue
        head, sep, rest = token.partition(":")
        parts = [part.strip() for part in rest.split(",")]
        try:
            if not sep or len(parts) < 7:
                raise ValueError("champs manquants")
            channel = {"id": int(head)}
            if len(parts) >= STATE_FIELDS_V2:
                channel.update({
                    "leds": int(parts[0]),
                    "anim": parts[1].lower(),
                    "palette": parts[2].lower(),
                    "colors": [[int(parts[3]), int(parts[4]), int(parts[5])],
                               [int(parts[6]), int(parts[7]), int(parts[8])]],
                    "speed": int(parts[9]),
                    "brightness": int(parts[10]),
                    "direction": parts[11].lower(),
                    "depth": int(parts[12]),
                })
                channel["color"] = channel["colors"][0]
                channel["color2"] = channel["colors"][1]
                result["format"] = 2
            else:
                mode = parts[1].lower()
                anim, palette = LEGACY_EFFECTS.get(mode, (mode, "uni"))
                channel.update({
                    "leds": int(parts[0]),
                    "mode": mode,
                    "anim": anim,
                    "palette": palette,
                    "colors": [[int(parts[2]), int(parts[3]), int(parts[4])],
                               None],
                    "color": [int(parts[2]), int(parts[3]), int(parts[4])],
                    "speed": int(parts[5]),
                    "brightness": int(parts[6]),
                    "direction": None,
                    "depth": None,
                })
                result["format"] = result["format"] or 1
        except ValueError:
            result["error"] = "canal illisible : %r" % token
            continue
        result["channels"].append(channel)
    result["ok"] = bool(result["channels"]) and result["error"] is None
    return result


def format_state(decoded):
    """Lignes lisibles d'un état décodé (une par canal + FPS)."""
    lines = []
    for channel in decoded.get("channels") or []:
        red, green, blue = channel["color"]
        if decoded.get("format") == 2 and "anim" in channel:
            red2, green2, blue2 = channel.get("color2") or [0, 0, 0]
            lines.append(
                "canal %d: %d LED, animation %s, palette %s, "
                "couleurs %d,%d,%d et %d,%d,%d, vitesse %d, "
                "luminosité %d, sens %s, profondeur %d"
                % (channel["id"], channel["leds"], channel["anim"],
                   channel["palette"], red, green, blue,
                   red2, green2, blue2, channel["speed"],
                   channel["brightness"], channel.get("direction") or "fwd",
                   channel.get("depth") if channel.get("depth") is not None
                   else 0))
        else:
            lines.append(
                "canal %d: %d LED, mode %s, couleur %d,%d,%d, "
                "vitesse %d, luminosité %d"
                % (channel["id"], channel["leds"], channel.get("mode", "off"),
                   red, green, blue, channel["speed"], channel["brightness"]))
    if decoded.get("fps") is not None:
        lines.append("FPS : %d" % decoded["fps"])
    if decoded.get("error"):
        lines.append("⚠ %s" % decoded["error"])
    return lines


def classify_reply(line):
    """Classe une ligne de réponse du firmware (jamais d'exception).

    Returns:
        ``{"ok", "kind", "raw", "code", "detail", "state", "error"}`` —
        ``kind`` ∈ {"empty", "pong", "version", "boot", "state", "ok",
        "err", "unknown"}.
    """
    raw = (line or "").strip()
    out = {"ok": False, "kind": "unknown", "raw": raw, "code": None,
           "detail": None, "state": None, "error": None}
    if not raw:
        out["kind"] = "empty"
        out["error"] = "aucune réponse (timeout ou MCU muet)"
        return out
    upper = raw.upper()
    if upper.startswith("PONG"):
        out.update(ok=True, kind="pong")
        return out
    if upper.startswith("VERSION"):
        out.update(ok=True, kind="version", detail=raw[len("VERSION"):].strip())
        return out
    if upper.startswith("BOOT"):
        out.update(ok=True, kind="boot", detail=raw[len("BOOT"):].strip())
        return out
    if upper.startswith("STATE"):
        decoded = decode_state(raw)
        out.update(ok=decoded["ok"], kind="state", state=decoded,
                   error=decoded["error"])
        return out
    if upper.startswith("OK"):
        out.update(ok=True, kind="ok")
        return out
    if upper.startswith("ERR"):
        tokens = raw.split()
        code = tokens[1].upper() if len(tokens) > 1 else "INCONNU"
        out.update(ok=False, kind="err", code=code,
                   detail=ERROR_DESCRIPTIONS.get(code, "erreur du firmware"),
                   error=raw)
        return out
    out["error"] = "réponse inattendue : %r" % raw
    return out


def describe_error(line):
    """Description courte d'une réponse ``ERR <code>`` (pour l'affichage)."""
    classified = classify_reply(line)
    if classified["kind"] != "err":
        return classified.get("error") or ""
    return "%s — %s" % (classified["code"],
                        ERROR_DESCRIPTIONS.get(classified["code"], "erreur"))


# ═══════════════════════════════════════════════════════════════════
# Résolution du port
# ═══════════════════════════════════════════════════════════════════

def _usb_ids(device_path):
    """(idVendor, idProduct) du device USB parent d'un nœud tty, sinon None."""
    try:
        node = Path(os.path.realpath(str(device_path)))
    except OSError:
        return None, None
    for depth, parent in enumerate([node] + list(node.parents)[:5]):
        if depth > 5:
            break
        vid_file = parent / "idVendor"
        pid_file = parent / "idProduct"
        if vid_file.is_file() and pid_file.is_file():
            try:
                return (vid_file.read_text(encoding="utf-8").strip().lower(),
                        pid_file.read_text(encoding="utf-8").strip().lower())
            except OSError:
                return None, None
    return None, None


def sysfs_codi6_ports(sysfs_root=SYSFS_TTY_ROOT, dev_root=DEV_ROOT):
    """Ports tty dont le device USB parent est ``1a86:7523`` (CH340)."""
    found = []
    root = Path(sysfs_root)
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return found
    prefix = dev_root.rstrip("/") or ""
    for entry in entries:
        vid, pid = _usb_ids(entry / "device")
        if vid == CODI6_VID and pid == CODI6_PID:
            found.append("%s/%s" % (prefix, entry.name))
    return found


def resolve_port(explicit=None, by_id_glob=BY_ID_GLOB,
                 sysfs_root=SYSFS_TTY_ROOT, dev_root=DEV_ROOT):
    """Résout le port série du CODI6.

    Ordre : ``--port`` → ``/dev/serial/by-id/usb-1a86*`` → sysfs
    VID:PID ``1a86:7523`` → ``/dev/ttyUSB*``.

    Returns:
        ``(port, source)`` — ``(None, None)`` si rien n'est trouvé.
    """
    if explicit:
        return str(explicit), "argument"
    try:
        by_id = sorted(glob.glob(by_id_glob))
    except Exception:  # pragma: no cover - glob ne lève pas en pratique
        by_id = []
    if by_id:
        return by_id[0], "by-id"
    sysfs = sysfs_codi6_ports(sysfs_root, dev_root)
    if sysfs:
        return sysfs[0], "sysfs"
    tty_pattern = "%s/ttyUSB*" % (dev_root.rstrip("/") or "")
    try:
        candidates = sorted(glob.glob(tty_pattern))
    except Exception:  # pragma: no cover
        candidates = []
    if candidates:
        return candidates[0], "ttyUSB"
    return None, None


# ═══════════════════════════════════════════════════════════════════
# Transport série : stdlib d'abord, pyserial en repli
# ═══════════════════════════════════════════════════════════════════

try:  # termios n'existe pas hors POSIX (Windows) → repli pyserial
    import termios
    import fcntl
except ImportError:  # pragma: no cover - dépend de la plateforme
    termios = None
    fcntl = None

# Erreurs d'ouverture qui ne se « réparent » pas en changeant de backend :
# port occupé (EBUSY), droits, device absent. On les remonte telles quelles.
FATAL_ERRNOS = frozenset({
    errno.EBUSY, errno.EACCES, errno.EPERM, errno.ENOENT,
    errno.ENODEV, errno.ENXIO,
})


class ProbeError(Exception):
    """Erreur de la sonde (message déjà lisible par l'utilisateur)."""


def _baud_constant(baudrate):
    """Constante ``termios.B…`` correspondant au débit (ValueError sinon)."""
    value = getattr(termios, "B%d" % int(baudrate), None)
    if value is None:
        raise ValueError("débit non supporté par termios : %r" % baudrate)
    return value


class PosixLink:
    """Port série POSIX en **stdlib** (``os.open`` + ``termios`` + ``select``).

    O_NONBLOCK + select : aucune lecture bloquante, aucune dépendance.
    L'ouverture pulse DTR (l'Arduino redémarre) : c'est pourquoi la sonde
    attend ``--settle`` secondes avant le premier ``PING``.
    """

    backend = "stdlib"

    def __init__(self, path, baudrate=BAUDRATE):
        self.path = path
        self._buf = b""
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            self._configure(baudrate)
        except Exception:
            try:
                os.close(self.fd)
            finally:
                self.fd = -1
            raise

    def _configure(self, baudrate):
        attrs = termios.tcgetattr(self.fd)
        iflag, oflag, cflag, lflag = attrs[0], attrs[1], attrs[2], attrs[3]
        cc = list(attrs[6])
        # Brut : aucun traitement de flux, aucun écho, aucun signal, 8N1.
        iflag &= ~(termios.IGNBRK | termios.BRKINT | termios.PARMRK
                   | termios.ISTRIP | termios.INLCR | termios.IGNCR
                   | termios.ICRNL | termios.IXON | termios.IXOFF
                   | termios.IXANY)
        oflag &= ~termios.OPOST
        lflag &= ~(termios.ECHO | termios.ECHONL | termios.ICANON
                   | termios.ISIG | termios.IEXTEN)
        cflag &= ~(termios.CSIZE | termios.PARENB | termios.CSTOPB)
        cflag |= termios.CS8 | termios.CREAD | termios.CLOCAL
        speed = _baud_constant(baudrate)
        zero = b"\x00" if isinstance(cc[termios.VMIN], bytes) else 0
        cc[termios.VMIN] = zero
        cc[termios.VTIME] = zero
        termios.tcsetattr(self.fd, termios.TCSANOW,
                          [iflag, oflag, cflag, lflag, speed, speed, cc])
        exclusive = getattr(termios, "TIOCEXCL", None)
        if exclusive is not None and fcntl is not None:
            try:
                fcntl.ioctl(self.fd, exclusive)
            except OSError:  # pas fatal : l'exclusivité est un confort
                pass

    def write_line(self, text):
        data = (str(text).rstrip("\r\n") + "\n").encode("ascii", "replace")
        written = 0
        deadline = time.monotonic() + 2.0
        while written < len(data) and time.monotonic() < deadline:
            try:
                written += os.write(self.fd, data[written:])
            except BlockingIOError:
                select.select([], [self.fd], [], 0.2)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    select.select([], [self.fd], [], 0.2)
                    continue
                raise
        return written

    def read_line(self, timeout=0.2):
        """Prochaine ligne complète, ou ``None`` au bout de ``timeout``."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        empties = 0
        while True:
            if b"\n" in self._buf:
                line, _, rest = self._buf.partition(b"\n")
                self._buf = rest
                return line.decode("ascii", "replace").strip("\r")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                ready, _, _ = select.select([self.fd], [], [], remaining)
            except (OSError, ValueError):
                return None
            if not ready:
                return None
            try:
                chunk = os.read(self.fd, 64)
            except BlockingIOError:
                continue
            except OSError:
                return None
            if not chunk:
                empties += 1
                if empties > 5:
                    return None
                time.sleep(0.02)
                continue
            self._buf += chunk

    def drain(self):
        """Vide le tampon d'entrée (résidus de ``BOOT``, réponses en retard)."""
        self._buf = b""
        for _ in range(16):
            try:
                ready, _, _ = select.select([self.fd], [], [], 0)
            except (OSError, ValueError):
                return
            if not ready:
                return
            try:
                chunk = os.read(self.fd, 256)
            except OSError:
                return
            if not chunk:
                return

    def close(self):
        if getattr(self, "fd", -1) is not None and self.fd >= 0:
            try:
                os.close(self.fd)
            finally:
                self.fd = -1


class PySerialLink:
    """Repli ``pyserial`` (plateforme sans ``termios`` ou stdlib en échec)."""

    backend = "pyserial"

    def __init__(self, path, baudrate=BAUDRATE):
        import serial  # import tardif : jamais requis pour la sonde
        self.path = path
        self._buf = b""
        self.port = serial.Serial(port=path, baudrate=baudrate, timeout=0,
                                  write_timeout=2.0, exclusive=True)

    def write_line(self, text):
        data = (str(text).rstrip("\r\n") + "\n").encode("ascii", "replace")
        return self.port.write(data)

    def read_line(self, timeout=0.2):
        deadline = time.monotonic() + max(0.0, float(timeout))
        while b"\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                waiting = int(self.port.in_waiting or 0)
            except Exception:
                waiting = 0
            if waiting:
                chunk = self.port.read(waiting)
                if chunk:
                    self._buf += bytes(chunk)
                    continue
            time.sleep(min(0.01, remaining))
        line, _, rest = self._buf.partition(b"\n")
        self._buf = rest
        return line.decode("ascii", "replace").strip("\r")

    def drain(self):
        self._buf = b""
        try:
            pending = int(self.port.in_waiting or 0)
            if pending:
                self.port.read(pending)
        except Exception:
            pass

    def close(self):
        try:
            self.port.close()
        except Exception:
            pass


def describe_open_error(path, exc):
    """Message clair pour un échec d'ouverture (jamais d'exception)."""
    code = getattr(exc, "errno", None)
    if code == errno.EBUSY:
        return (
            "%s est OCCUPÉ (EBUSY, errno 16).\n"
            "Le daemon BxRGB tient le port série en EXCLUSIF (pyserial\n"
            "exclusive=True) et AUCUNE route de l'API ne sait le libérer.\n"
            "Arrêtez le conteneur le temps du test :\n"
            "    docker stop bxrgb\n"
            "relancez la sonde, puis redémarrez le daemon :\n"
            "    docker start bxrgb\n"
            "(Hors conteneur : fermez aussi tout moniteur série — IDE\n"
            "Arduino, minicom, screen.)" % path)
    if code == errno.EACCES:
        return ("%s : accès refusé (EACCES). Lancez la sonde en root ou "
                "ajoutez l'utilisateur au groupe 'dialout'." % path)
    if code == errno.ENOENT:
        return ("%s : port introuvable (ENOENT). Boîtier débranché ou port "
                "inexistant ?" % path)
    if code in (errno.ENODEV, errno.ENXIO):
        return "%s : boîtier déconnecté (%s)." % (path, os.strerror(code))
    return "%s : ouverture impossible (%s)." % (path, exc)


def open_link(path, baudrate=BAUDRATE):
    """Ouvre le port : stdlib POSIX d'abord, ``pyserial`` en repli.

    Returns:
        ``(link, backend)``.

    Raises:
        OSError: erreur « fatale » (port occupé, droits, absent) — le
            message lisible est produit par :func:`describe_open_error`.
        ProbeError: ni la stdlib ni pyserial n'ont pu ouvrir le port.
    """
    errors = []
    if os.name == "posix" and termios is not None:
        try:
            return PosixLink(path, baudrate), "stdlib"
        except OSError as exc:
            if getattr(exc, "errno", None) in FATAL_ERRNOS:
                raise
            errors.append("stdlib : %s" % exc)
    try:
        return PySerialLink(path, baudrate), "pyserial"
    except ImportError:
        errors.append("pyserial : non installé")
    except Exception as exc:  # SerialException, OSError…
        code = getattr(exc, "errno", None)
        if code in FATAL_ERRNOS:
            raise OSError(code, str(exc))
        errors.append("pyserial : %s" % exc)
    raise ProbeError("ouverture impossible (%s)" % " ; ".join(errors))


# ═══════════════════════════════════════════════════════════════════
# Construction des séquences de commandes (fonctions pures)
# ═══════════════════════════════════════════════════════════════════

def clamp_int(value, low, high, fallback):
    """Entier borné ``low..high``, ``fallback`` si la valeur est invalide."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, number))


def color_triplet(color, fallback=DEFAULT_COLOR):
    """``[r, g, b]`` → ``"r,g,b"`` (borné 0..255, jamais d'exception)."""
    if not isinstance(color, (list, tuple)) or len(color) < 3:
        return "%d,%d,%d" % tuple(fallback)
    try:
        parts = [clamp_int(color[index], 0, 255, 0) for index in range(3)]
    except (TypeError, ValueError):  # pragma: no cover - clamp ne lève pas
        parts = list(fallback)
    return "%d,%d,%d" % tuple(parts)


def white_commands(channels=WIRED_CHANNELS, leds=DEFAULT_LEDS,
                   bright=DEFAULT_BRIGHT, fps=DEFAULT_FPS, legacy=False):
    """Lignes « tout blanc » pour les canaux câblés (1..4 par défaut)."""
    bright = clamp_int(bright, 0, 100, DEFAULT_BRIGHT)
    leds = clamp_int(leds, 0, MAX_LEDS_PER_CHANNEL, DEFAULT_LEDS)
    fps = clamp_int(fps, 1, 60, DEFAULT_FPS)
    commands = []
    for channel in channels:
        commands.append("CH %d LEDS %d" % (channel, leds))
        if legacy:
            commands.append("CH %d MODE static" % channel)
        else:
            commands.append("CH %d ANIM static" % channel)
            commands.append("CH %d PALETTE uni" % channel)
        commands.append("CH %d COLOR %d,%d,%d" % ((channel,) + WHITE))
        commands.append("CH %d BRIGHT %d" % (channel, bright))
    commands.append("GLOBAL FPS %d" % fps)
    commands.append("APPLY")
    return commands


def legacy_mode_of(effect):
    """Mode 1.x équivalent d'un couple (anim, palette) (repli du legacy)."""
    source = effect if isinstance(effect, dict) else {}
    anim = source.get("anim")
    palette = source.get("palette")
    for mode, (legacy_anim, legacy_palette) in LEGACY_EFFECTS.items():
        if anim == legacy_anim and palette == legacy_palette:
            return mode
    if anim == "static":
        return "static"
    if anim == "pulse":
        return "breathe"
    if anim == "incandescence":
        return "fire"
    if anim == "scroll":
        return "rainbow" if palette == "arcenciel" else "chase"
    return "off"


def config_commands(section, legacy=False):
    """Lignes ``CH …`` rejouant la section ``codi6`` d'un ``config.json``.

    Les canaux 1..4 sont toujours envoyés ; les canaux 5 et 6 (connecteurs
    libres) seulement s'ils sont câblés, ont des LED déclarées ou une
    animation autre que ``off``.

    ``legacy=True`` : le firmware visé est un 1.x (``CH n MODE <mode>``).
    Sinon, protocole 2.0.0 : ``ANIM``, ``PALETTE``, ``DEPTH``, ``DIR``.

    Raises:
        ProbeError: section absente ou malformée.
    """
    if not isinstance(section, dict):
        raise ProbeError("section 'codi6' absente ou invalide")
    channels = section.get("channels")
    if not isinstance(channels, list):
        raise ProbeError("champ 'channels' absent de la section 'codi6'")
    device = section.get("device") if isinstance(section.get("device"), dict) else {}
    fps = clamp_int(device.get("fps"), 1, 60, DEFAULT_FPS)

    commands = []
    seen = set()
    for entry in channels:
        if not isinstance(entry, dict):
            continue
        try:
            channel_id = int(entry.get("id"))
        except (TypeError, ValueError):
            continue
        if not 1 <= channel_id <= MAX_CHANNELS or channel_id in seen:
            continue
        effect = entry.get("effect") if isinstance(entry.get("effect"), dict) else {}
        leds = clamp_int(entry.get("leds"), 0, MAX_LEDS_PER_CHANNEL, 0)
        # Le schéma courant porte `anim` ; un ancien config.json porte
        # `mode` (migré ici par la table de correspondance).
        anim = effect.get("anim")
        if not isinstance(anim, str) or anim not in ANIMS:
            mode = effect.get("mode")
            mode = str(mode).lower() if isinstance(mode, str) else "off"
            anim, migrated_palette = LEGACY_EFFECTS.get(mode, ("off", "uni"))
        else:
            migrated_palette = "uni"
        palette = effect.get("palette")
        if not isinstance(palette, str) or palette not in PALETTES:
            palette = migrated_palette
        wired = bool(entry.get("wired", channel_id <= len(WIRED_CHANNELS)))
        if channel_id > len(WIRED_CHANNELS) and not wired and leds <= 0 \
                and anim == "off":
            continue                      # connecteur libre : rien à piloter
        seen.add(channel_id)
        speed = clamp_int(effect.get("speed"), 0, 100, 50)
        brightness = clamp_int(effect.get("brightness"), 0, 100, 60)
        depth = clamp_int(effect.get("depth"), 0, 100, 30)
        direction = effect.get("direction")
        direction = (str(direction).lower()
                     if isinstance(direction, str) and
                     str(direction).lower() in DIRECTIONS else "fwd")
        colors = effect.get("colors") if isinstance(effect.get("colors"),
                                                    (list, tuple)) else None
        color = colors[0] if colors else effect.get("color")
        color2 = (colors[1] if colors and len(colors) > 1
                  else effect.get("color2"))
        commands.append("CH %d LEDS %d" % (channel_id, leds))
        if legacy:
            commands.append("CH %d MODE %s"
                            % (channel_id, legacy_mode_of(
                                {"anim": anim, "palette": palette})))
            direction = "fwd" if direction == "bounce" else direction
        else:
            commands.append("CH %d ANIM %s" % (channel_id, anim))
            commands.append("CH %d PALETTE %s" % (channel_id, palette))
            commands.append("CH %d DEPTH %d" % (channel_id, depth))
        commands.append("CH %d COLOR %s" % (
            channel_id, color_triplet(color, DEFAULT_COLOR)))
        commands.append("CH %d COLOR2 %s" % (
            channel_id, color_triplet(color2, DEFAULT_COLOR2)))
        commands.append("CH %d SPEED %d" % (channel_id, speed))
        commands.append("CH %d BRIGHT %d" % (channel_id, brightness))
        commands.append("CH %d DIR %s" % (channel_id, direction))
    commands.append("GLOBAL FPS %d" % fps)
    commands.append("APPLY")
    return commands


def load_config(path=None):
    """Charge un ``config.json`` (``~/.config/ballistix/config.json`` par défaut)."""
    target = Path(os.path.expanduser(str(path))) if path else \
        Path(os.path.expanduser(CONFIG_HINT))
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ProbeError(
            "config.json introuvable : %s\n"
            "Précisez le chemin : --from-config /chemin/config.json" % target)
    except (OSError, ValueError) as exc:
        raise ProbeError("config.json illisible (%s) : %s" % (target, exc))


# ═══════════════════════════════════════════════════════════════════
# Sonde
# ═══════════════════════════════════════════════════════════════════

class Probe:
    """Dialogue avec le firmware : une commande → une ligne de réponse."""

    def __init__(self, link, timeout=DEFAULT_TIMEOUT, out=None):
        self.link = link
        self.timeout = float(timeout)
        self.out = out or (lambda line="": print(line, flush=True))
        self.boot_lines = []
        self.transcript = []        # [(commande, réponse brute)]
        self.errors = []

    # ── lecture ──────────────────────────────────────────────────
    def wait_line(self, timeout=None):
        """Ligne non vide (les ``BOOT …`` sont mémorisés puis sautés)."""
        deadline = time.monotonic() + (
            self.timeout if timeout is None else max(0.0, float(timeout)))
        while time.monotonic() < deadline:
            line = self.link.read_line(max(0.05, deadline - time.monotonic()))
            if line is None:
                time.sleep(0.005)
                continue
            line = line.strip()
            if not line:
                continue
            if line.upper().startswith("BOOT"):
                self.boot_lines.append(line)
                self.out("  %s  (démarrage du MCU)" % line)
                continue
            return line
        return ""

    # ── écriture + réponse ───────────────────────────────────────
    def send(self, command, echo=True):
        """Envoie UNE commande et classe sa réponse (jamais d'exception)."""
        command = str(command).strip()
        if not command or len(command) > MAX_LINE:
            result = classify_reply("")
            result["error"] = ("commande vide ou > %d caractères"
                               % MAX_LINE)
            if echo:
                self.out("  ✗ %-34s : %s" % (command, result["error"]))
            self.errors.append(command or "(vide)")
            return result
        try:
            self.link.write_line(command)
        except OSError as exc:
            result = classify_reply("")
            result["error"] = "écriture impossible : %s" % exc
            if echo:
                self.out("  ✗ %-34s : %s" % (command, result["error"]))
            self.errors.append(command)
            return result
        raw = self.wait_line()
        result = classify_reply(raw)
        self.transcript.append((command, raw))
        if not result["ok"]:
            self.errors.append(command)
        if echo:
            self.report(command, result)
        return result

    def report(self, command, result):
        """Affiche « commande → réponse » avec le décodage des erreurs."""
        if result["ok"]:
            self.out("  ✓ %-34s → %s" % (command, result["raw"]))
        elif result["kind"] == "err":
            self.out("  ✗ %-34s → %s  (%s)" % (command, result["raw"],
                                               describe_error(result["raw"])))
        else:
            self.out("  ✗ %-34s → %s" % (command,
                                         result["raw"] or result["error"]))

    # ── séquences ────────────────────────────────────────────────
    def wait_ready(self, wait=DEFAULT_PING_WAIT, delay=DEFAULT_PING_DELAY):
        """``PING`` réessayé jusqu'à ``wait`` secondes (``delay`` entre essais)."""
        started = time.monotonic()
        deadline = started + max(0.1, float(wait))
        attempt = 0
        while True:
            attempt += 1
            result = self.send("PING", echo=False)
            elapsed = time.monotonic() - started
            if result["ok"] and result["kind"] == "pong":
                self.out("  ✓ %-34s → %s  (essai %d, %.1f s)"
                         % ("PING", result["raw"], attempt, elapsed))
                return True
            if time.monotonic() >= deadline:
                self.out("  ✗ %-34s → aucune réponse après %d essai(s) "
                         "et %.1f s" % ("PING", attempt, elapsed))
                return False
            remaining = max(0.0, deadline - time.monotonic())
            pause = min(float(delay), remaining)
            self.out("  … PING sans réponse (essai %d, %.1f s) — "
                     "nouvel essai dans %.0f s" % (attempt, elapsed, pause))
            time.sleep(pause)

    def show_version(self):
        result = self.send("VERSION")
        return result

    def firmware_version(self):
        """Version annoncée par le MCU (dernière réponse à ``VERSION``)."""
        for command, raw in reversed(self.transcript):
            if str(command).strip().upper() == "VERSION":
                parts = str(raw).split()
                return parts[-1] if parts else None
        return None

    def legacy_protocol(self):
        """``True`` si le firmware connu est antérieur à 2.0.0 (modèle 1.x)."""
        version = self.firmware_version()
        if not version:
            return False
        numbers = []
        for chunk in str(version).split("."):
            try:
                numbers.append(int(chunk))
            except ValueError:
                break
        return bool(numbers) and tuple(numbers) < (2, 0, 0)

    def show_state(self, title="STATE"):
        """Demande et décode l'état complet."""
        result = self.send("STATE", echo=False)
        if not result["raw"]:
            self.out("  ✗ %-34s → aucune réponse" % title)
            return result
        self.out("  ✓ %-34s → %s" % (title, result["raw"]))
        decoded = result.get("state") or decode_state(result["raw"])
        if decoded["ok"]:
            for line in format_state(decoded):
                self.out("      " + line)
        else:
            self.out("      ⚠ état illisible : %s"
                     % (decoded.get("error") or result.get("error")))
        return result


# ═══════════════════════════════════════════════════════════════════
# Modes sans matériel
# ═══════════════════════════════════════════════════════════════════

def parse_only(stream=None, out=None):
    """Décode des lignes de réponse (stdin par défaut) SANS ouvrir de port.

    Returns:
        0 si toutes les lignes non vides ont été reconnues, 1 sinon.
    """
    stream = stream or sys.stdin
    out = out or (lambda line="": print(line, flush=True))
    lines = [line.strip() for line in stream.read().splitlines()
             if line.strip()]
    if not lines:
        out("Aucune ligne à décoder (lire sur l'entrée standard).")
        return 1
    unknown = 0
    for line in lines:
        classified = classify_reply(line)
        if classified["kind"] == "state":
            decoded = classified["state"]
            out("STATE   ok=%s fps=%s" % (decoded["ok"], decoded["fps"]))
            for entry in format_state(decoded):
                out("        " + entry)
        elif classified["kind"] == "err":
            out("ERR     %-12s → %s" % (classified["code"],
                                        classified["detail"]))
        elif classified["kind"] in ("unknown", "empty"):
            unknown += 1
            out("INCONNU %r → %s" % (line, classified["error"]))
        else:
            out("%-7s ok=True  → %s" % (classified["kind"].upper(), line))
    return 0 if unknown == 0 else 1


# ═══════════════════════════════════════════════════════════════════
# Interface en ligne de commande
# ═══════════════════════════════════════════════════════════════════

def build_parser():
    parser = argparse.ArgumentParser(
        prog="codi6_probe.py",
        description=(
            "Sonde série du contrôleur ARGB Gelid CODI6 (Arduino UNO CH340, "
            "protocole texte 115200 8N1).\n"
            "⚠ OUTIL DE TEST : contrairement à aura_probe.py, il ÉCRIT sur le "
            "boîtier\n(CH n ANIM|PALETTE|DEPTH|COLOR|SPEED|BRIGHT|LEDS, "
            "GLOBAL FPS, APPLY, "
            "SAVE). Le daemon\nBxRGB tient le port en EXCLUSIF : "
            "« docker stop bxrgb » avant, « docker start\nbxrgb » après."),
        epilog=REPLY_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--port", metavar="PORT",
                        help="port série (défaut : auto — by-id usb-1a86*, "
                             "puis sysfs 1a86:7523, puis /dev/ttyUSB*)")
    parser.add_argument("--on", action="store_true",
                        help="rallumer : canaux 1..4 en blanc (MODE static), "
                             "BRIGHT 30 par défaut, APPLY")
    parser.add_argument("--bright", type=int, default=DEFAULT_BRIGHT,
                        metavar="N",
                        help="luminosité 0..100 pour --on (défaut %d ; "
                             "100 = 72 LED à blanc, alim. à risque)"
                             % DEFAULT_BRIGHT)
    parser.add_argument("--leds", type=int, default=DEFAULT_LEDS, metavar="N",
                        help="LED par canal pour --on (défaut %d)"
                             % DEFAULT_LEDS)
    parser.add_argument("--fps", type=int, default=DEFAULT_FPS, metavar="N",
                        help="GLOBAL FPS pour --on (défaut %d)"
                             % DEFAULT_FPS)
    parser.add_argument("--from-config", nargs="?", const=CONFIG_HINT,
                        default=None, metavar="CHEMIN",
                        help="rejouer la section 'codi6' de config.json au "
                             "lieu du blanc (implique --on ; défaut : %s)"
                             % CONFIG_HINT)
    parser.add_argument("--save", action="store_true",
                        help="envoyer SAVE (écrit l'EEPROM : l'état survit au "
                             "prochain reset)")
    parser.add_argument("--state", action="store_true",
                        help="afficher l'état décodé (fait aussi partie de la "
                             "sonde par défaut)")
    parser.add_argument("--send", action="append", default=[], metavar="CMD",
                        help="envoyer une commande manuelle (répétable)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                        metavar="S",
                        help="délai de lecture d'une réponse (défaut %.1f s)"
                             % DEFAULT_TIMEOUT)
    parser.add_argument("--settle", type=float, default=DEFAULT_SETTLE,
                        metavar="S",
                        help="attente après ouverture du port — l'ouverture "
                             "pulse DTR et redémarre l'Arduino (défaut %.1f s)"
                             % DEFAULT_SETTLE)
    parser.add_argument("--ping-wait", type=float, default=DEFAULT_PING_WAIT,
                        metavar="S",
                        help="attente totale du PONG (défaut %.0f s)"
                             % DEFAULT_PING_WAIT)
    parser.add_argument("--ping-delay", type=float, default=DEFAULT_PING_DELAY,
                        metavar="S",
                        help="délai entre deux PING (défaut %.0f s)"
                             % DEFAULT_PING_DELAY)
    parser.add_argument("--parse-only", action="store_true",
                        help="sans matériel : décoder des lignes de réponse "
                             "lues sur l'entrée standard (PONG, STATE, "
                             "OK, ERR…) et sortir")
    return parser


def _print_warning_power(out, channels=WIRED_CHANNELS, leds=DEFAULT_LEDS,
                         bright=DEFAULT_BRIGHT):
    total = len(tuple(channels)) * int(leds)
    out("⚠ %d LED (blanc) : à 100 %% un WS2812B consomme ~60 mA ⇒ ~%.1f A "
        "pour %d LED,\n  de quoi faire chuter l'alimentation du boîtier. "
        "BRIGHT %d par défaut ;\n  --bright N pour changer (0..100)."
        % (total, total * 0.06, total, clamp_int(bright, 0, 100,
                                                 DEFAULT_BRIGHT)))


def _run_actions(probe, args, out):
    """Exécute les actions demandées (--on / --from-config / --save / --send)."""
    failed = 0
    legacy = probe.legacy_protocol()   # firmware < 2.0.0 → `CH n MODE`
    if legacy:
        out("ℹ Firmware %s : modèle d'effets 1.x (MODE legacy, "
            "palette × animation indisponible)." % probe.firmware_version())
    if args.from_config:
        config = load_config(args.from_config)
        section = config.get("codi6") if isinstance(config, dict) else None
        commands = config_commands(section, legacy=legacy)
        out("── Rejeu de config.json (section codi6) : %d ligne(s) ──"
            % len(commands))
    elif args.on:
        if args.bright > 60:
            out("⚠ --bright %d : au-delà de 60 %% la conso de 72 LED à blanc "
                "devient critique." % args.bright)
        _print_warning_power(out, bright=args.bright, leds=args.leds)
        commands = white_commands(bright=args.bright, leds=args.leds,
                                  fps=args.fps, legacy=legacy)
        out("── Rallumage : canaux %s en blanc, BRIGHT %d ──"
            % (", ".join(str(ch) for ch in WIRED_CHANNELS),
               clamp_int(args.bright, 0, 100, DEFAULT_BRIGHT)))
    else:
        commands = []

    for command in commands:
        if not probe.send(command)["ok"]:
            failed += 1

    if args.save:
        out("── SAVE (écriture EEPROM) ──")
        if not probe.send("SAVE")["ok"]:
            failed += 1

    for command in args.send or []:
        out("── Commande manuelle ──")
        if not probe.send(command)["ok"]:
            failed += 1

    if commands or args.save or args.send:
        out("── État après actions ──")
        probe.show_state()
    return failed


def main(argv=None):
    args = build_parser().parse_args(argv)
    out = lambda line="": print(line, flush=True)

    # ── mode hors matériel ───────────────────────────────────────
    if args.parse_only:
        return parse_only(out=out)

    # ── résolution du port ───────────────────────────────────────
    port, source = resolve_port(explicit=args.port)
    if not port:
        out("✗ Aucun port série CODI6 trouvé.")
        out("  Cherché : /dev/serial/by-id/usb-1a86*, sysfs 1a86:7523, "
            "/dev/ttyUSB*.")
        out("  Précisez : --port /dev/ttyUSB0 (le boîtier est-il branché ? "
            "le conteneur voit-il /dev ?)")
        return 1
    out("Port série : %s (%s)" % (port, source))
    out("Protocole  : 115200 8N1, ASCII, lignes terminées par '\\n' — "
        "sonde d'ÉCRITURE (test), voir --help")

    # ── ouverture ────────────────────────────────────────────────
    try:
        link, backend = open_link(port, BAUDRATE)
    except OSError as exc:
        out("✗ " + describe_open_error(port, exc))
        return 1
    except ProbeError as exc:
        out("✗ " + str(exc))
        return 1

    probe = Probe(link, timeout=args.timeout, out=out)
    try:
        out("Ouverture (%s) — attente %.1f s (l'ouverture pulse DTR : "
            "l'Arduino redémarre)…" % (backend, max(0.0, args.settle)))
        if args.settle > 0:
            time.sleep(args.settle)
        link.drain()

        out("── Amorçage : PING / VERSION / STATE ──")
        if not probe.wait_ready(wait=args.ping_wait, delay=args.ping_delay):
            out("✗ Le MCU n'a pas répondu au PING.")
            out("  Causes possibles : port occupé (daemon/IDE), carte non "
                "alimentée, câble USB de données absent, mauvais port "
                "(--port), ou firmware absent.")
            return 1

        probe.show_version()
        probe.show_state()

        failed = _run_actions(probe, args, out)

        out("── Récapitulatif ──")
        out("Port %s (%s) — %d commande(s) envoyée(s), %d en erreur."
            % (port, backend, len(probe.transcript), len(probe.errors)))
        if probe.boot_lines:
            out("Démarrages du MCU vus : %s" % ", ".join(probe.boot_lines))
        if failed:
            out("⚠ %d commande(s) refusée(s) : voir les lignes ✗ ci-dessus."
                % failed)
        if (args.on or args.from_config) and not args.save:
            out("ℹ État en RAM seulement : un reset (ou docker start bxrgb → "
                "ouverture du port → DTR) l'efface.\n  Ajoutez --save pour "
                "l'écrire en EEPROM, ou POST /api/codi6/resync depuis le "
                "daemon.")
        return 0
    finally:
        try:
            link.close()
        except Exception:  # pragma: no cover - close ne lève pas
            pass


if __name__ == "__main__":
    sys.exit(main())
