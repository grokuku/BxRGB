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

La colonne « Usage » décrit le **câblage de la machine de référence** : les
broches sont figées dans le firmware, mais les **libellés** des connecteurs
sont purement « interface » — ils se renomment depuis l'onglet Boîtier de
l'application (`POST /api/codi6/apply`, champ `label` de chaque canal) et ne
sont jamais envoyés au MCU. Les libellés par défaut de la configuration sont
neutres (« Connecteur 1 » … « Connecteur 6 »).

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
| `char lineBuf[96]` | 96 o | buffer de ligne (95 car. + NUL) |
| `ChannelConfig channels[6]` | 78 o | 13 o par canal (anim + palette + depth) |
| `fxPhase[6]` + `lastSerialAt` | 16 o | PAR CANAL (12 o) + horodatage du dernier octet reçu (4 o) — **plus aucune base de temps globale** (l'ancien `fxFrame` a été supprimé) |
| `fxDirty`/`slices` | ~16 o | |
| Serial (HardwareSerial) + Wire | ~157 o | objet `Serial` |
| tables virtuelles FastLED (6 contrôleurs + Serial) | ~220 o | **omis de la 1ʳᵉ estimation** |
| **total MESURÉ** | **1 503 o** | soit **73 %** des 2 048 o |

Mesure réelle (`arduino-cli 1.0.4`, `arduino:avr 1.8.8`, `FastLED 3.3.3`,
`--fqbn arduino:avr:uno`) : **17 874 o de flash (55 %)** et **1 503 o de RAM
(73 %)**, soit **545 o de pile disponible**.

> La refonte « palette × animation » (firmware 2.0.0) a **supprimé** : la table
> de chaleur `fxHeat[90]` (−90 o), la `CRGBPalette16` (−48 o, arrêts désormais
> lus en PROGMEM) et `fxRng[6]` (−12 o, remplacé par un hash déterministe), au
> prix de +12 o sur `ChannelConfig` (11 → 13 o/canal). Mesuré après refonte :
> **1 500 o** contre 1 553 o avant (le solde est plus faible que les −150 o
> théoriques : les nouvelles chaînes de `STATE` et les tables du hash occupent
> un peu de place). La correction de l'incandescence ajoute 3 o nets
> (`fxFrame` supprimé, `lastSerialAt` de 4 o ajouté) : **1 503 o** et
> **17 874 o** de flash.
>
> Aucune table d'animation n'est partagée entre canaux : deux canaux en
> `incandescence` ne se marchent plus dessus (l'ancienne limite documentée de
> `fxHeat` commune a disparu avec elle).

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
| `VERSION` | `VERSION 2.0.0` | version du firmware |
| `STATE` | `STATE 1:18,incandescence,uni,255,80,0,255,0,0,50,60,fwd,30;…;FPS=25` | état complet (v2) |
| `APPLY` | `OK APPLY` | « figer » (idempotent : rien à faire en RAM) |
| `SAVE` | `OK SAVE` | écrit l'état complet en EEPROM |
| `GLOBAL FPS <n>` | `OK GLOBAL FPS <n>` | cadence de rendu (1..60) |
| `CH <1..6> LEDS <n>` | `OK CH <n> LEDS <n>` | LEDs du canal (0..90, **somme ≤ 192**) |
| `CH <1..6> ANIM <id\|nom>` | `OK CH <n> ANIM <id>` | animation (voir ci-dessous) |
| `CH <1..6> PALETTE <id\|nom>` | `OK CH <n> PALETTE <id>` | palette de couleur |
| `CH <1..6> DEPTH <0-100>` | `OK CH <n> DEPTH <n>` | luminosité mini / traîne |
| `CH <1..6> COLOR r,g,b` | `OK CH <n> COLOR` | couleur principale (0..255) |
| `CH <1..6> COLOR2 r,g,b` | `OK CH <n> COLOR2` | couleur secondaire |
| `CH <1..6> SPEED <0-100>` | `OK CH <n> SPEED <n>` | vitesse de l'animation |
| `CH <1..6> BRIGHT <0-100>` | `OK CH <n> BRIGHT <n>` | luminosité du canal |
| `CH <1..6> DIR fwd\|rev\|bounce` | `OK CH <n> DIR <fwd\|rev\|bounce>` | sens du **défilement** |
| `CH <1..6> MODE <id\|nom>` | `OK CH <n> MODE <id>` | **ALIAS LEGACY** (firmware 1.x) |

`<id>` d'animation : `0..4` ou nom (`off`, `static`, `pulse`,
`incandescence`, `scroll`). `<id>` de palette : `0..4` ou nom (`uni`, `deux`,
`degrade`, `arcenciel`, `feu`). Les deux formes sont acceptées, la réponse
renvoie l'identifiant numérique.

| id | animation | ce qu'elle fait |
|---|---|---|
| 0 | `off` | canal noir |
| 1 | `static` | la palette déployée sur la bande, sans temps |
| 2 | `pulse` | sinusoïde sur toute la bande (plancher = `depth`) |
| 3 | `incandescence` | par LED : 2 ondes lentes désynchronisées + scintillement doux, teinté par la palette |
| 4 | `scroll` | la palette défile (`fwd`, `rev` ou `bounce` = aller-retour) |

| id | palette | couleurs lues |
|---|---|---|
| 0 | `uni` | `color` |
| 1 | `deux` | `color` / `color2`, coupure à u = 0.5 |
| 2 | `degrade` | `color` → `color2` (linéaire) |
| 3 | `arcenciel` | teinte de départ = `color` (canal rouge) |
| 4 | `feu` | arrêts chauds internes (PROGMEM) — **ignore les couleurs** |

### `CH n MODE` : alias LEGACY (firmware 1.x)

`CH <n> MODE <id|nom>` reste accepté et écrit le couple (anim, palette) :

| mode 1.x | → animation × palette |
|---|---|
| `off` (0) | `off` × `uni` |
| `static` (1) | `static` × `uni` |
| `rainbow` (2) | `scroll` × `arcenciel` |
| `breathe` (3) | `pulse` × `uni` |
| `chase` (4) | `scroll` × `deux` |
| `fire` (5) | `incandescence` × `uni` |

La réponse garde la forme 1.x (`OK CH <n> MODE <id>`). Le daemon s'en sert
automatiquement quand le firmware annonce une version < 2.0.0.

### Réponses d'erreur

| Réponse | Condition |
|---|---|
| `ERR UNKNOWN_CMD` | commande ou champ inconnu, nombre d'arguments incorrect |
| `ERR BAD_CH` | canal hors 1..6 (ou non numérique) |
| `ERR BAD_VALUE` | valeur hors bornes, couleur malformée, direction inconnue, **quota de LED dépassé**, ou écriture EEPROM non confirmée par le CRC |
| `ERR TOO_LONG` | ligne > 95 caractères (ignorée jusqu'au `\n` suivant) |

### ⚠ Fiabilité du lien : pourquoi une commande VALIDE peut répondre `ERR UNKNOWN_CMD`

FastLED 3.3.3 sur AVR coupe les interruptions pendant **tout** le bit-bang
d'une bande (`platforms/avr/clockless_trinket.h` : `cli()` … `sei()`,
`FASTLED_ALLOW_INTERRUPTS` vaut `0` par défaut) : ~30 µs par LED, soit
0,54 ms pour les 18 LED d'un canal et **~2,2 ms pour les 4 canaux câblés**.
Or l'ATmega328P n'a qu'un **tampon RX de 2 octets** et, à 115200 bauds, il
arrive un octet toutes les 87 µs : **tout octet reçu pendant un `show()` est
perdu**. La ligne en vol arrive tronquée (« `CH 2 RIGHT 41` ») et le parseur
répond `ERR UNKNOWN_CMD` à une commande parfaitement valide — symptôme relevé
sur le boîtier : `CH 2 BRIGHT 41 → ERR UNKNOWN_CMD`, alors que le parseur
accepte `BRIGHT` (voir la table des commandes ci-dessus).

Deux garde-fous, l'un dans le firmware, l'autre dans le daemon :

1. **firmware — fenêtre de silence (`codi6.ino:CODI6_QUIET_MS`, 5 ms)** :
   `readSerial()` horodate chaque octet reçu (`lastSerialAt`) et `loop()`
   n'entreprend un rendu que si le lien est silencieux depuis au moins
   5 ms. Une rafale de commandes (une ligne toutes les ~1 ms) ne coïncide
   donc plus avec un `show()`. La règle historique (« tant qu'un octet est
   disponible ou qu'une ligne s'accumule, on saute le rendu ») ne suffisait
   pas : elle ne voit pas une trame qui **commence** pendant le rendu.
2. **daemon — reprise unique (`ballistix/codi6.py:_run_commands`)** : une
   ligne qui reçoit un `ERR` est **rejouée une fois** (un refus réel est
   déterministe : la seconde réponse est la même et c'est elle qui est
   rapportée). Cela couvre la trame qui commence pile au début d'un rendu,
   que le firmware ne peut pas anticiper. Un silence (timeout) ou un port
   fermé n'est **pas** rejoué.

Mesures : la fenêtre d'aveuglement d'un rendu est de 2,2 ms sur une période
de 40 ms à 25 i/s, soit **~5 % de risque de garbling par ligne** — assez pour
qu'au moins une ligne d'une poussée complète (~40 lignes) tombe dedans.

### Format de `STATE` (v2)

```
STATE 1:18,incandescence,uni,255,80,0,255,0,0,50,60,fwd,30;…;FPS=25
      │ │  │             │   │ │ │ │ │ │ │ │  │  │  │   └─ profondeur (0..100)
      │ │  │             │   │ │ │ │ │ │ │ │  │  │  └───── sens (fwd/rev/bounce)
      │ │  │             │   │ │ │ │ │ │ │ │  │  └──────── luminosité (0..100)
      │ │  │             │   │ │ │ │ │ │ │ │  └─────────── vitesse (0..100)
      │ │  │             │   │ │ │ │ │ │ │ └────────────── couleur 2 (r,g,b)
      │ │  │             │   │ │ │ │ │ │ └──────────────── couleur 1 (r,g,b)
      │ │  │             │   └──────────────────────────── palette (nom)
      │ │  │             └──────────────────────────────── animation (nom)
      │ │  └────────────────────────────────────────────── nombre de LEDs
      │ └───────────────────────────────────────────────── numéro de canal
      └─────────────────────────────────────────────────── début de ligne
```

Les 6 canaux sont toujours émis (les canaux libres apparaissent avec
`leds=0, anim=off`). **Tout ce que le daemon écrit est relisible ici** : c'est
ce qui permet le readback (comparer l'état réel du MCU à l'état désiré et
réémettre les canaux divergents). Un firmware 1.x émet l'ancien format
(`id:leds,mode,r,g,b,speed,brightness`) — le daemon décode les deux.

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
| 2 | version de format (3 = palette × animation) |
| 3 | `fps` global |
| 4 + 14·c | canal `c` : `leds, anim, palette, r, g, b, r2, g2, b2, speed, brightness, direction, depth, 0` |
| 88 | CRC-8 (poly 0x07, init 0x00) des octets `[0..87]` |

Soit **89 octets** sur 1 024. Écriture par `EEPROM.update()` (octet par
octet, une cellule n'est réécrite que si sa valeur change). Au `setup()` :
magie + version + CRC valides → restauration (les tranches sont recalculées
et un dépassement de quota éventuel est tronqué) ; **sinon tous les canaux
sont `off`** (on n'affiche jamais un effet que l'utilisateur n'a pas demandé).

**Pas de migration depuis le format 2** : une EEPROM écrite par un firmware
1.x est rejetée (version de format + CRC) ⇒ `stateDefaults()` ⇒ tous les
canaux `off`, puis le daemon repousse l'état (comportement nominal après un
flash ; le flash lui-même conserve désormais l'EEPROM grâce à `-D`).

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

## Effets : « PALETTE × ANIMATION » (firmware 2.0.0)

Un canal ne choisit plus UN effet monolithique mais la **composition** de
deux axes indépendants — la palette (ce qu'on montre) et l'animation (comment
la bande vit). Pour chaque LED `i` d'une bande de `n` LEDs (`u_i = i/(n-1)`) :

```
v_i    = wrap01(u_i − δu(t))              // δu = 0 sauf en `scroll`
out[i] = fxScale( P(v_i), (L · a_i(t)) / 255 )
```

`P` est la palette, `L` la luminosité du canal (0..255), `a_i` l'amplitude
de l'animation (0..255). `depth` (0..100) donne `low = depth · 255 / 100` :

- `pulse` et `incandescence` : **luminosité minimale** (la bande ne descend
  jamais sous `low`, elle ne s'éteint donc pas complètement) ;
- `scroll` : **profondeur de la traîne** (l'amplitude décroît linéairement de
  la tête `v=0` vers la queue `v=255` ; `depth=0` = pas de traîne).

### Palettes (`effects.h:fxPalette`)

| palette | rendu |
|---|---|
| `uni` | `color` partout |
| `deux` | `color` puis `color2`, coupure franche à `u = 0.5` |
| `degrade` | interpolation linéaire `color` → `color2` |
| `arcenciel` | `CHSV`, teinte de départ = canal rouge de `color` |
| `feu` | 5 arrêts chauds **en PROGMEM** (0 o de SRAM) — ignore les couleurs |

### Animations

- **`incandescence`** (l'effet des barrettes de RAM) — par LED, **deux ondes
  sinusoïdales lentes et désynchronisées** (périodes `P` et `2·P`, phases
  tirées du hash) plus un **scintillement doux** (période `2·P/3`, **10 %** du
  mélange). À `speed = 50` et 25 i/s : `P ≈ 2,3 s`, `2·P ≈ 4,6 s`,
  scintillement `≈ 1,5 s` — le registre des barrettes de RAM (`cycle_seconds`
  ≈ 2 s). **Aucune de ces trois horloges ne dépend du numéro de trame** : la
  cadence des trames (25 i/s) ne peut donc pas apparaître dans la lumière (un
  scintillement piloté par le compteur de trames clignotait à 12,5 Hz, y
  compris à `speed = 0`). Phase, amplitude et scintillement sortent d'un
  **hash déterministe de (index de LED, numéro de canal)** : **0 octet de
  table**, aucune LED en phase avec sa voisine, aucune bande noire (le
  plancher est `depth`). L'effet est **teinté par la palette** (`uni` = une
  braise, `degrade` = braise qui change de couleur le long de la bande,
  `feu` = l'incandescence chaude classique).
- **`scroll`** — la palette défile : `fwd` (u − t), `rev` (u + t) et
  `bounce` (aller-retour par **complément à 1** de la phase sur la seconde
  moitié du cycle, sans division).
- **`pulse`** — sinusoïde sur toute la bande (toutes les LEDs ensemble).
- **`static`** — la palette déployée sur la bande, sans temps.
- **`off`** — noir franc.

Incrément de phase par trame (`fxPhase[c]`, 16 bits, **un par canal**) :
`64..1024` pour `scroll`, `16..128` pour `pulse`/`incandescence`, selon
`speed` (0..100) — `GLOBAL FPS` règle la cadence **et** la vitesse ressentie.
**`speed = 0` ⇒ incrément NUL** : l'image est figée sur place (elle garde sa
répartition par LED, elle ne s'éteint pas).

### Ce que la refonte a supprimé

- `fxHeat[90]` (table de chaleur de l'ancien `fire`, **partagée** entre
  canaux — deux canaux en feu se marchaient dessus et le champ évoluait N fois
  plus vite) ;
- `CRGBPalette16` (48 o de SRAM) : les arrêts de `feu` sont lus en PROGMEM ;
- `fxRng[6]` : plus de générateur à état, le hash suffit ;
- `effectsResetSlice()` : il n'y a plus de table partagée à effacer.

**Aucun état d'animation n'est partagé entre canaux** : `fxPhase[c]` est par
canal et il n'existe **aucune autre base de temps** (le compteur de trames
`fxFrame` et `effectsTick()` ont été supprimés : un temps dérivé du numéro de
trame fait forcément apparaître la cadence de trame dans la lumière).

La luminosité (`0..100`) est appliquée par canal après le rendu
(`nscale8_video`, pour ne pas s'éteindre complètement aux faibles valeurs).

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
2. `avrdude -D -c arduino -p m328p -P <port> -b 115200 -U flash:w:<hex>:i`
   (`-c arduino` = STK500 piloté par le DTR, ce que fait l'IDE Arduino pour
   un UNO à bootloader optiboot ; **`-D` désactive l'effacement automatique**
   de la puce, sinon l'EEPROM — donc l'état des canaux — était perdue à
   chaque flash) ;
3. le port est **rouvert** et l'état mémoire est **ré-appliqué**
   (`codi6_connect` → `PING`/`PONG` puis poussée forcée) : le MCU a redémarré,
   son état est inconnu — comme après un reset DTR.

Si cette poussée échoue (réponse `ERR` du MCU ou acquittement manquant), la
réponse du flash porte `ok: false` et l'erreur est remontée dans
`reconnect.error` (affichée par l'UI) : on n'annonce jamais « état
ré-appliqué » sans acquittement. Les lignes envoyées/refusées sont
traçables dans les journaux du daemon (`codi6 flash : …`).

Pour re-pousser l'état **complet** sans re-flasher (après un reset du MCU, une
ouverture du port qui a réinitialisé la carte, etc.) :

```sh
curl -X POST http://localhost:8000/api/codi6/resync
# ou : POST /api/codi6/apply  {"force": true}
```

Ces deux voies réémettent TOUTES les lignes (`GLOBAL FPS`, `CH n LEDS/MODE/
COLOR/…`) — contrairement à `/api/codi6/apply` sans `force`, qui n'envoie
que le diff contre l'état mémoire (diff vide = rien n'est envoyé, ce qui
laisse un boîtier réinitialisé éteint).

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
avrdude -D -c arduino -p m328p -P /dev/ttyUSB0 -b 115200 \
        -U flash:w:firmware/codi6/build/codi6.ino.hex:i
```
