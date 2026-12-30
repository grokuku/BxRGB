# Firmware CODI6 (Gelid CODI6 · Arduino UNO CH340)

Firmware du contrôleur d'éclairage ARGB **Gelid CODI6** pour Arduino UNO
(ATmega328P, CH340). Connecteurs WS2812B (ordre GRB) :

| Canal | Broche | Usage | Câblé par défaut |
|---|---|---|---|
| 1 | D6 | Ventilo 1 | oui |
| 2 | D5 | Ventilo 2 | oui |
| 3 | D3 | Ventilo 3 | oui |
| 4 | D9 | Façade Lian Li Lancool II | oui |
| 5 | D10 | libre (réserve) | non |
| 6 | D11 | libre (réserve) | non |

Les canaux 5 et 6 sont **présents dans le firmware** (broches 10 et 11) mais
`wired:false` / `leds:0` dans la configuration : rien n'est piloté tant que
l'utilisateur ne les active pas.

Le MCU **rend les effets lui-même** : le daemon (`ballistix/codi6.py`) n'envoie
que des paramètres (mode, couleurs, vitesse, luminosité, longueur de bande),
jamais de pixels. Le boîtier continue d'animer quand le daemon est arrêté.

| Fichier | Rôle |
|---|---|
| `codi6.ino` | `setup()`/`loop()`, protocole série, tranches dynamiques |
| `state.h` | état des canaux, quota de LED, EEPROM (magie + CRC-8) |
| `effects.h` | rendu des 6 effets (aucune allocation) |
| `codi6.info.json` | métadonnées lues par `GET /api/codi6/firmware/info` |

## Modèle mémoire : QUOTA DE LED TOTAL PARTAGÉ

Il n'y a **pas** 48 LEDs réservées à chaque canal. Les canaux se partagent un
unique budget `MAX_TOTAL_LEDS` (192) :

```
leds[MAX_TOTAL_LEDS]  ←  un seul tampon, 576 o
   canal 1 : offset 0,    count 18
   canal 2 : offset 18,   count 18
   canal 3 : offset 36,   count 18
   canal 4 : offset 54,   count 18
   canal 5 : offset 72,   count 0     (libre)
   canal 6 : offset 72,   count 0     (libre)
```

`offset` d'un canal = **somme des `leds` des canaux précédents** (tranche
dynamique) : un canal qui déclare 18 LEDs n'en consomme que 18, et le suivant
commence aussitôt après. `MAX_LEDS_PER_CHANNEL` (90) reste la borne matérielle
d'**un** canal, et la **somme** est plafonnée au quota.

Si la somme dépasserait `MAX_TOTAL_LEDS`, le firmware répond `ERR BAD_VALUE`
**sans modifier l'état** (aucune corruption). Côté daemon, `normalize_codi6`
tronque de la même façon : allocation canal par canal dans l'ordre des ids,
`min(déclaré, reste)`, les canaux suivants tombant à 0 une fois le quota
épuisé (le surplus est donc toujours pris sur les derniers canaux, jamais sur
les 4 canaux câblés).

### Changer une longueur à chaud

FastLED enregistre chaque contrôleur avec son `nLeds` et `addLeds` **ne se
retire pas** (rappeler `addLeds` créerait un doublon). Stratégie retenue :

1. au `setup()`, les 6 contrôleurs sont enregistrés **une seule fois** avec
   les tranches issues de l'EEPROM (offset + count, paramètres d'exécution ;
   seule la **pin** est une constante de compilation, c'est un paramètre de
   template) ;
2. `CH <n> LEDS <k>` accepte la nouvelle longueur (sous réserve du quota) et
   le firmware réassigne pointeur + longueur de **tous** les contrôleurs via
   `CLEDController::setLeds(leds + offset, count)` — les offsets des canaux
   suivants sont donc recalculés au passage ;
3. si `setLeds` n'existe pas dans votre version de FastLED, compiler avec
   `-DCODI6_USE_SETLEDS=0` : la longueur d'un canal reste alors **figée** à sa
   valeur de démarrage (EEPROM) et `CH n LEDS` n'a d'effet qu'après `SAVE` +
   reset du MCU (ouvrir le port série pulse DTR et redémarre la carte).

`show()` reste borné au `n` courant : les LEDs d'une tranche devenues plus
courtes sont simplement éteintes (elles ne sont plus émises).

## Compilation

Dépendance : [FastLED](https://github.com/FastLED/FastLED) (3.3.3 ou plus
récent), à installer dans `~/Arduino/libraries/FastLED`.

Tailles paramétrables à la compilation :

```
-DMAX_CHANNELS=6 -DMAX_TOTAL_LEDS=192 -DMAX_LEDS_PER_CHANNEL=90
```

```sh
arduino-cli compile --fqbn arduino:avr:uno \
  --build-property "compiler.cpp.extra_flags=-DMAX_CHANNELS=6 -DMAX_TOTAL_LEDS=192 -DMAX_LEDS_PER_CHANNEL=90" \
  firmware/codi6
```

### Budget SRAM (cible ATmega328P : 2 048 o de SRAM, 32 768 o de flash)

| Poste | Taille | Note |
|---|---|---|
| `static CRGB leds[192]` | 576 o | UN seul tampon (quota partagé) |
| `uint8_t fxHeat[90]` | 90 o | UNE table de chaleur (feu), indexée par la position DANS le canal |
| `char lineBuf[96]` | 96 o | buffer de ligne (95 car. + NUL) |
| `ChannelConfig channels[6]` | 66 o | 11 o par canal |
| `CRGBPalette16` (feu) | 48 o | les arrêts sont en PROGMEM |
| `fxPhase`/`fxRng`/`fxDirty`/`slices` | ~40 o | |
| Serial (HardwareSerial) + Wire | ~157 o | objet `Serial` |
| tables virtuelles FastLED (6 contrôleurs + Serial) | ~220 o | **omis de la 1ʳᵉ estimation** |
| **total MESURÉ** | **1 553 o** | soit **75,8 %** des 2 048 o |

Mesure réelle (`arduino-cli 1.0.4`, `arduino:avr 1.8.8`, `FastLED 3.3.3`,
`--fqbn arduino:avr:uno`) : **18 004 o de flash (55,8 %)** et **1 553 o de RAM
(75,8 %)**, soit **495 o de pile disponible**.

> ⚠ La première estimation (~1 400 o) oubliait les ~220 o de tables
> virtuelles que FastLED alloue pour ses 6 contrôleurs : la table de chaleur
> `fxHeat` a donc été re-dimensionnée de 192 o (position absolue dans le
> tampon) à 90 o (position dans le canal, `MAX_LEDS_PER_CHANNEL`) — les
> tranches sont disjointes et le rendu est séquentiel, le comportement du feu
> est inchangé. Sans cela la RAM mesurée était de 1 655 o (80,8 %), au-dessus
> du garde-fou.

Garde-fou de build : **RAM globale ≤ 1 600 o (78 %)**, **flash ≤ 89 %**
(la sortie d'`arduino-cli compile` donne les deux chiffres).

Interdit — et absent du code : `String`, `new`/`malloc`, les tableaux
`int[73]` du sketch d'origine (1 314 o à eux seuls).

### ✅ Points vérifiés à la première compilation réelle

Compilation réelle effectuée avec `arduino-cli 1.0.4` + `arduino:avr@1.8.8` +
`FastLED@3.3.3` (les 3 points ci-dessous ont été **corrigés** à cette
occasion) :

1. **`addLeds(leds, offset, count)`** — OK : le 2ᵉ argument est un **compte**
   (ou un offset si le 3ᵉ est non nul), pas un index de fin.
2. **`CLEDController::setLeds(CRGB*, int)`** — présent en FastLED 3.3.3
   (`controller.h`) : la mise à jour à chaud des tranches fonctionne
   (`-DCODI6_USE_SETLEDS=0` reste disponible en repli).
3. **`CLEDController::show(...)`** — ⚠ **la forme à 2 arguments n'existe
   pas** en FastLED 3.3.3 (`no matching function for call to
   CLEDController::show(CRGB*, const uint8_t&)`) : la surcharge
   `show(const CRGB*, int nLeds, uint8_t brightness)` prend **toujours** le
   3ᵉ argument. `showChannel()` passe désormais `255` (échelle neutre : la
   luminosité du canal est déjà appliquée par `effects.h`).
4. **Définitions manquantes** — `state.h` déclare `extern ChannelConfig
   channels[]` et `extern uint8_t globalFps` : leurs **définitions** vivaient
   nulle part ⇒ `undefined reference to 'channels'` à l'édition de liens.
   Elles sont maintenant dans `codi6.ino` (juste après les `#include`).
5. **Ordre des canaux = ordre des `addLeds`.** `FastLED[0]` est le canal 1
   (D6), `FastLED[1]` le canal 2 (D5), … Si le câblage diffère, corriger les
   `CODI6_PIN_CHx` dans `state.h`.
6. **Taille réelle** : mesurée à 1 553 o de RAM / 18 004 o de flash (voir le
   tableau ci-dessus). Si la SRAM venait à dépasser 78 %, réduire
   `MAX_TOTAL_LEDS` (ex. 144 → 432 o de leds).
7. `codi6.info.json` porte `"built": false` **dans le dépôt** (l'environnement
   de développement n'a ni `arduino-cli` ni `avr-gcc`) : pas de `.hex`, donc
   `POST /api/codi6/firmware/flash` échoue proprement (message explicite, et
   bouton « Installer le firmware » grisé dans l'onglet CODI6). L'**image
   Docker** compile le firmware (étage `codi6-firmware`) et embarque
   `build/codi6.ino.hex` + un `codi6.info.json` régénéré (`built: true`) —
   voir « Flash depuis l'UI » plus bas.

## Protocole série

ASCII, **115200 8N1**, une commande par ligne terminée par `\n`, **95
caractères maximum**, **insensible à la casse**. `\r` est ignoré (les lignes
`\r\n` sont acceptées).

### Commandes → réponses

| Commande | Réponse | Effet |
|---|---|---|
| `PING` | `PONG 1` | sonde de vie |
| `VERSION` | `VERSION 1.0.0` | version du firmware |
| `STATE` | `STATE 1:18,fire,255,80,0,50,60;…;FPS=25` | état complet |
| `APPLY` | `OK APPLY` | « figer » (idempotent : rien à faire en RAM) |
| `SAVE` | `OK SAVE` | écrit l'état complet en EEPROM |
| `GLOBAL FPS <n>` | `OK GLOBAL FPS <n>` | cadence de rendu (1..60) |
| `CH <1..6> LEDS <n>` | `OK CH <n> LEDS <n>` | LEDs du canal (0..90, **somme ≤ 192**) |
| `CH <1..6> MODE <id>` | `OK CH <n> MODE <id>` | mode d'effet (voir ci-dessous) |
| `CH <1..6> COLOR r,g,b` | `OK CH <n> COLOR` | couleur principale (0..255) |
| `CH <1..6> COLOR2 r,g,b` | `OK CH <n> COLOR2` | couleur secondaire (traîne) |
| `CH <1..6> SPEED <0-100>` | `OK CH <n> SPEED <n>` | vitesse de l'effet |
| `CH <1..6> BRIGHT <0-100>` | `OK CH <n> BRIGHT <n>` | luminosité du canal |
| `CH <1..6> DIR fwd\|rev` | `OK CH <n> DIR <fwd\|rev>` | sens (chenillard, arc-en-ciel, feu) |

`<id>` de mode : identifiant **numérique** (`0`..`5`) ou **nom**
(`off`, `static`, `rainbow`, `breathe`, `chase`, `fire`) — les deux sont
acceptés, la réponse renvoie l'identifiant numérique.

| id | mode | utilise |
|---|---|---|
| 0 | `off` | — (canal noir) |
| 1 | `static` | `color`, `brightness` |
| 2 | `rainbow` | `speed`, `brightness`, `direction` |
| 3 | `breathe` | `color`, `speed`, `brightness` |
| 4 | `chase` | `color` (tête), `color2` (traîne), `speed`, `brightness`, `direction` |
| 5 | `fire` | `speed`, `brightness`, `direction` (palette 16 couleurs interne) |

### Réponses d'erreur

| Réponse | Condition |
|---|---|
| `ERR UNKNOWN_CMD` | commande ou champ inconnu, nombre d'arguments incorrect |
| `ERR BAD_CH` | canal hors 1..6 (ou non numérique) |
| `ERR BAD_VALUE` | valeur hors bornes, couleur malformée, direction inconnue, **quota de LED dépassé**, ou écriture EEPROM non confirmée par le CRC |
| `ERR TOO_LONG` | ligne > 95 caractères (ignorée jusqu'au `\n` suivant) |

### Format de `STATE`

```
STATE 1:18,fire,255,80,0,50,60;2:18,off,255,80,0,50,60;…;6:0,off,…;FPS=25
      │ │  │    │   │  │ │  │  └─ luminosité (0..100)
      │ │  │    │   │  │ │  └──── vitesse (0..100)
      │ │  │    │   │  │ └─────── bleu (0..255)
      │ │  │    │   │  └───────── vert
      │ │  │    │   └──────────── rouge
      │ │  │    └──────────────── mode (nom)
      │ │  └───────────────────── nombre de LEDs du canal
      │ └──────────────────────── numéro de canal (1..6)
      └────────────────────────── début de ligne
```

Les 6 canaux sont toujours émis (les canaux libres apparaissent avec
`leds=0, mode=off`). La **direction** et la **couleur secondaire** n'y figurent
pas : le daemon les connaît (c'est lui qui les a écrites) et le MCU ne fait
aucun readback fiable de son propre état — la référence vit dans `config.json`.

### Au démarrage

`setup()` émet `BOOT 1.0.0` dès l'ouverture du port : le daemon s'en sert
comme marqueur de redémarrage du MCU (ouvrir le port pulse DTR et redémarre
la carte).

### Sémantique « temps réel + Save »

Chaque commande est appliquée **immédiatement en RAM** (retour visuel
instantané). L'EEPROM n'est écrite que sur `SAVE` : elle tolère environ
100 000 cycles d'écriture par cellule, on ne l'use donc pas à chaque
changement. Au reboot, le MCU repart de la dernière image EEPROM.

### EEPROM

| Offset | Contenu |
|---|---|
| 0 | magie `'C'` |
| 1 | magie `'6'` |
| 2 | version de format (2 = quota partagé) |
| 3 | `fps` global |
| 4 + 12·c | canal `c` : `leds, mode, r, g, b, r2, g2, b2, speed, brightness, direction, 0` |
| 76 | CRC-8 (poly 0x07, init 0x00) des octets `[0..75]` |

Soit **77 octets** sur 1 024. Écriture par `EEPROM.update()` (octet par
octet, une cellule n'est réécrite que si sa valeur change). Au `setup()` :
magie + version + CRC valides → restauration (les tranches sont recalculées
et un dépassement de quota éventuel est tronqué) ; **sinon tous les canaux
sont `off`** (on n'affiche jamais un effet que l'utilisateur n'a pas demandé).

## Fiabilité du lien série : pourquoi il n'y a pas de pixels sur le fil

FastLED piloté en bit-bang **coupe les interruptions** ~30 µs par LED, soit
~1,3 ms pour 44 LEDs. À 115200 bauds (87 µs par octet), une trame de pixels
envoyée pendant le rendu perdrait une vingtaine d'octets — et le buffer RX de
l'AVR n'en tient que 64. D'où trois mécanismes :

1. **Rendu par canal** (`FastLED[c].show(leds + offset, n)`) : seules les LEDs
   de la tranche du canal concerné sont réémises, et les canaux éteints ne
   coûtent rien.
2. **Fenêtre calme** : dans `loop()`, dès que `Serial.available() > 0` ou
   qu'une ligne est en cours d'accumulation, le rendu de l'itération est
   sauté. Les octets arrivent donc toujours pendant une fenêtre calme.
3. **ACK** : chaque commande répond `OK …`/`ERR …` ; le daemon attend
   l'acquittement (0,3 s) et peut renvoyer.

Le parser est **non bloquant** : buffer statique de 96 o + index, aucun
`String`, aucun `delay()`, aucune allocation dans le chemin série.

## Effets

- **`fire`** — ré-implémentation à faible coût mémoire du sketch d'origine.
  **Une seule** table de chaleur `uint8_t fxHeat[192]` indexée par la position
  absolue dans le tampon partagé (le canal *c* n'utilise que sa tranche),
  diffusion verticale, étincelles à la base, palette `CRGBPalette16` (arrêts en
  PROGMEM), générateur pseudo-aléatoire local xorshift16 par canal (aucune
  table, aucune division). `speed` module le refroidissement (60 → 20) et le
  taux d'étincelles (45 → 100) ; `direction=rev` rend le feu en miroir.
- **`chase`** — chenillard avec traîne de 6 LEDs, tête en `color`, traîne
  dégradée vers `color2`.
- **`rainbow`** — arc-en-ciel réparti sur la bande, défilant.
- **`breathe`** — respiration sinusoïdale (`sin8`) sur `color`.
- **`static`** — couleur unie.
- **`off`** — noir.

La luminosité (`0..100`) est appliquée par canal après le rendu
(`nscale8_video`, pour ne pas s'éteindre complètement aux faibles valeurs).
Le compteur d'animation avance d'un pas par trame : `GLOBAL FPS` règle donc
la cadence **et** la vitesse ressentie des animations.

## Flash depuis l'UI

Le firmware est compilé **dans l'image Docker** (étage `codi6-firmware` du
`Dockerfile`) : `arduino-cli` + core `arduino:avr` + bibliothèque
`FastLED@3.3.3`, puis `arduino-cli compile --fqbn arduino:avr:uno`. Le
binaire produit est copié dans l'image finale sous
`firmware/codi6/build/codi6.ino.hex` (l'emplacement lu par
`ballistix/codi6.py:FIRMWARE_HEX_CANDIDATES`) avec un `codi6.info.json`
régénéré par `scripts/build_codi6_info.py` (`built: true`, `sha256`,
`built_at`, tailles réelles).

Le garde-fou de build est **bloquant et porte sur la SORTIE** du compilateur
(le code retour ne prouve rien) : `Global variables use N bytes` doit rester
≤ 1 600 o et `Sketch uses M bytes` ≤ 89 % de 32 256 o (28 707 o) ; une ligne
absente = échec, un binaire absent ou vide = échec.

Depuis l'onglet **CODI6** (carte « Firmware »), le bouton « Installer le
firmware » appelle `POST /api/codi6/firmware/flash` :

1. le daemon **ferme le port série** (il est exclusif et avrdude a besoin du
   DTR pour entrer dans le bootloader) ;
2. `avrdude -c arduino -p m328p -P <port> -b 115200 -U flash:w:<hex>:i`
   (`-c arduino` = STK500 piloté par le DTR, ce que fait l'IDE Arduino pour
   un UNO à bootloader optiboot) ;
3. le port est **rouvert** et l'état mémoire est **ré-appliqué**
   (`codi6_connect` → `PING`/`PONG` puis poussée forcée) : le MCU a redémarré,
   son état est inconnu — comme après un reset DTR.

Seul le `.hex` **embarqué dans l'image** peut être flashé : un chemin hors de
`firmware/codi6/` est refusé et un champ `hex`/`file` du corps de requête est
ignoré (aucun binaire fourni par l'appelant n'est accepté).

Prérequis matériels : le device doit être visible dans le conteneur (le
`docker-compose.yml` monte `/dev:/dev`), `avrdude` est installé dans l'image
finale, et l'utilisateur a les droits sur `/dev/ttyUSB*` (root dans le
conteneur par défaut).

En développement (hors image) :

```sh
arduino-cli compile --fqbn arduino:avr:uno firmware/codi6 \
  --output-dir firmware/codi6/build
# → firmware/codi6/build/codi6.ino.hex
avrdude -c arduino -p m328p -P /dev/ttyUSB0 -b 115200 \
        -U flash:w:firmware/codi6/build/codi6.ino.hex:i
```
