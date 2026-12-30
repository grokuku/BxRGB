# CODI6 (boîtier ARGB) — sonde série et récupération terrain

> Boîtier **Gelid CODI6** = Arduino UNO (ATmega328P + CH340, VID:PID
> `1a86:7523`), port `/dev/ttyUSB0`, protocole **texte** 115200 8N1
> (voir `firmware/codi6/README.md`).
>
> ⚠ **LED éteintes après un flash = comportement NOMINAL du firmware** :
> l'EEPROM ne correspond pas (format 3 depuis la 2.0.0), `stateLoadEeprom()`
> échoue et `stateDefaults()` met tous les canaux en `anim=off`. Il faut
> **re-pousser un état** (les canaux ne se rallument que sur
> `CH n ANIM <non-off>`). Le flash lui-même conserve l'EEPROM (`avrdude -D`).

## 0. Sonde série (`tools/codi6_probe.py`)

Outil **autonome** (stdlib seule : `os.open` + `termios` + `select`,
`pyserial` en repli facultatif), à lancer quand le **daemon ne tient pas le
port** — il l'ouvre en exclusif (`EBUSY`, errno 16) et aucune route de l'API
ne sait le libérer :

```bash
# Dans le conteneur : arrêter le daemon, lancer la sonde dans une image jetable
docker stop bxrgb
docker run --rm -it --privileged -v /dev:/dev \
    -v ~/.config/ballistix:/root/.config/ballistix \
    ghcr.io/grokuku/bxrgb:latest python3 /app/tools/codi6_probe.py --state
docker start bxrgb

# Ou depuis la racine du dépôt (machine qui voit le matériel) :
python3 tools/codi6_probe.py --state
```

⚠ **Outil d'ÉCRITURE** (contrairement à `aura_probe.py`, qui est en lecture
seule) : il contient les opcodes `CH n ANIM|PALETTE|DEPTH|COLOR|COLOR2|
SPEED|BRIGHT|DIR|LEDS`, `GLOBAL FPS`, `APPLY`, `SAVE` — et bascule
automatiquement sur `CH n MODE <mode>` si le firmware annonce une version
< 2.0.0 (modèle d'effets 1.x).

Par défaut la sonde : résout le port (`--port`, sinon
`/dev/serial/by-id/usb-1a86*`, sinon sysfs `1a86:7523`, sinon
`/dev/ttyUSB*`), ouvre, attend 2 s (l'ouverture pulse DTR ⇒ l'Arduino
redémarre), puis `PING` (réessayé jusqu'à 10 s, 3 s entre essais),
`VERSION`, `STATE` (décodé : une ligne par canal + FPS).

```bash
# Tout rallumer en blanc, doucement (BRIGHT 30 par défaut : 72 LED à blanc
# à 100 % ≈ 4,3 A — l'alim du boîtier peut chuter)
python3 tools/codi6_probe.py --on
python3 tools/codi6_probe.py --on --bright 20

# … et écrire l'EEPROM pour que l'état survive au prochain reset
python3 tools/codi6_probe.py --on --save

# Rejouer la section « codi6 » de config.json au lieu du blanc
python3 tools/codi6_probe.py --from-config                 # ~/.config/ballistix/config.json
python3 tools/codi6_probe.py --on --from-config /chemin/config.json

# Commandes manuelles (répétable) / SAVE seul
python3 tools/codi6_probe.py --send "CH 2 ANIM incandescence" --send "APPLY"
python3 tools/codi6_probe.py --save

# Sans matériel : décoder des réponses (PONG, STATE, OK, ERR…)
printf 'PONG 1\nERR BAD_CH\nSTATE 1:18,incandescence,uni,255,80,0,255,0,0,50,60,fwd,30;FPS=25\n' \
  | python3 tools/codi6_probe.py --parse-only
```

Codes de sortie : **0** si le MCU a répondu (`PONG`), **1** sinon (cause
affichée : `EBUSY`, port introuvable, pas de `PONG`…).

## 1. Rallumer par l'API du daemon

| Voie | Effet |
|---|---|
| `docker restart bxrgb` | reprise au boot : alignement mémoire sur `config.json` + `codi6_connect` → poussée **forcée** |
| `POST /api/codi6/resync` | re-pousse l'**état complet** (canaux compris) sans re-flasher |
| `POST /api/codi6/apply {"force": true}` | idem, avec un patch éventuel dans le même appel |
| `POST /api/codi6/apply` (sans `force`) | **diff** contre l'état mémoire : si la mémoire == config, rien n'est envoyé |
| `POST /api/restore` | restaure la référence : poussée CODI6 **forcée**, non bloquante |
| `POST /api/save` | fige la référence dans `config.json` ET envoie `SAVE` (EEPROM) |

```bash
# Rallumer après un reset du MCU (EEPROM invalide → canaux off)
curl -s -X POST http://localhost:8000/api/codi6/resync | head -c 400

# Diagnostic quand les LED restent éteintes
curl -s http://localhost:8000/api/codi6/status
curl -s http://localhost:8000/api/codi6/settings
curl -s http://localhost:8000/api/codi6/firmware/info
```

Indices de lecture : `status.connected == false` alors que `port` existe ⇒
lien non acquitté ; `resync.sent == []` avec `nothing_to_push: true` ⇒ il n'y
avait vraiment rien à envoyer (aucun canal câblé) ; `resync.errors` non vide
⇒ le MCU a répondu `ERR …` (voir le tableau des réponses plus bas).

### Readback `STATE` (le diagnostic « ventilos noirs »)

Depuis la 2.0.0 le firmware **relit son état** : chaque poussée acquittée est
suivie d'un `STATE` dont le contenu est comparé à l'état désiré, et les
canaux divergents sont réémis (une seule passe, jamais de boucle).

- `status.mcu_channels` : l'état **réel** lu sur le boîtier (None tant
  qu'aucun readback n'a eu lieu) ;
- `status.mcu_mismatch` : les canaux où le MCU diverge de la mémoire du
  daemon — c'est **exactement** le symptôme « canal noir » : un canal éteint
  côté MCU apparaît ici ;
- `status.mcu_checked_at` : horodatage de la dernière lecture ;
- l'UI affiche un badge « MCU ≠ mémoire » et la liste des canaux divergents
  quand `mcu_mismatch` est non vide.

Un firmware 1.x ne connaît pas `STATE` v2 : le readback est alors simplement
non vérifié (`verify.checked == false`) et le daemon continue en `MODE`
legacy (`status.legacy_firmware`, `status.firmware_note`).

## 2. Table des réponses du firmware

| Réponse | Sens |
|---|---|
| `PONG 1` | réponse à `PING` : firmware vivant |
| `VERSION x.y.z` | version du firmware |
| `BOOT x.y.z` | émis par `setup()` à chaque démarrage (reset DTR) |
| `STATE 1:18,incandescence,uni,255,80,0,255,0,0,50,60,fwd,30;…;FPS=25` | état complet v2 (`id:leds,anim,palette,r,g,b,r2,g2,b2,speed,brightness,dir,depth`) ; un firmware 1.x émet l'ancien format |
| `OK <commande>` | commande acceptée (`OK APPLY`, `OK SAVE`, `OK CH 1 ANIM 3`…) |
| `ERR UNKNOWN_CMD` | commande ou champ inconnu, arguments incorrects |
| `ERR BAD_CH` | canal hors 1..6 (ou non numérique) |
| `ERR BAD_VALUE` | valeur hors bornes, couleur malformée, direction inconnue, quota de LED dépassé (> 192), ou écriture EEPROM non confirmée (`SAVE`) |
| `ERR TOO_LONG` | ligne > 95 caractères (ignorée jusqu'au `\n`) |

⚠ **Un `ERR UNKNOWN_CMD` sur une commande VALIDE n'accuse pas le parseur** :
c'est un **garbling du lien**. FastLED coupe les interruptions pendant tout le
bit-bang d'une bande (~30 µs/LED, ~2,2 ms pour les 4 canaux câblés) et le
tampon RX de l'ATmega328P ne fait que 2 octets : un octet reçu pendant un
`show()` est perdu, la ligne arrive tronquée (`CH 2 RIGHT 41`) et le firmware
répond `ERR UNKNOWN_CMD`. Symptôme type : `CODI6 : CH 2 BRIGHT 41 → ERR
UNKNOWN_CMD` alors que les effets précédents sont bien appliqués (la poussée
s'arrête sur la première ligne refusée). Deux garde-fous : fenêtre de silence
de 5 ms avant chaque rendu (firmware) + reprise unique d'une ligne refusée
(daemon, `ballistix/codi6.py:_run_commands`). Voir
`firmware/codi6/README.md` § « Fiabilité du lien ».

⚠ **L'incandescence qui clignote vite n'est pas un problème de vitesse** :
le scintillement était piloté par le **numéro de trame**
(`sin8((fxFrame << 7) + h3)`), donc une onde carrée à la moitié de la cadence
des trames (12,5 Hz à 25 i/s) — **y compris à `speed = 0`**. Le temps des
effets sort désormais uniquement de `fxPhase[c]` (deux ondes lentes ~2,3 s /
~4,6 s + scintillement doux ~1,5 s à 10 %) et `speed = 0` gèle l'image.

## 3. Flash du firmware

`POST /api/codi6/firmware/flash` (ou le bouton « Installer le firmware ») :
port fermé → `avrdude` → port rouvert → `PING`/`PONG` → poussée **forcée** de
l'état mémoire. Si la poussée post-flash échoue, la réponse porte
`ok: false` et `reconnect.error` (affiché par l'UI) : on n'annonce jamais
« état ré-appliqué » sans acquittement. Les lignes envoyées/refusées sont
journalisées (`codi6 flash : …` dans les logs du daemon).
