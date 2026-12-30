// state.h — état des canaux CODI6 + persistance EEPROM.
//
// Cible : ATmega328P (Arduino UNO, 16 MHz, 32 Ko flash, 2 Ko SRAM,
// 1 Ko EEPROM). Aucune allocation dynamique, aucune classe String,
// aucun `int` là où un `uint8_t` suffit : la SRAM est le facteur limitant.
//
// MODÈLE MÉMOIRE : QUOTA DE LED TOTAL PARTAGÉ
// -------------------------------------------
// Il n'y a PAS 48 LEDs réservées par canal. Les canaux se partagent un
// unique budget `MAX_TOTAL_LEDS` (192 par défaut) : un canal qui déclare
// 18 LEDs n'en consomme que 18, et les suivants commencent tout de suite
// après (offset dynamique = somme des `leds` des canaux précédents).
// Un seul tampon `static CRGB leds[MAX_TOTAL_LEDS]`. Aucune table de
// chaleur n'est partagée : le modèle d'effet est « PALETTE × ANIMATION »
// et l'animation d'incandescence est tirée d'un HASH déterministe
// (index, canal) — 0 octet de table, aucun couplage entre canaux.
//
// Tailles paramétrables à la compilation :
//     -DMAX_CHANNELS=6 -DMAX_TOTAL_LEDS=192 -DMAX_LEDS_PER_CHANNEL=90
#ifndef CODI6_STATE_H
#define CODI6_STATE_H

#include <Arduino.h>
#include <EEPROM.h>

#ifndef MAX_CHANNELS
#define MAX_CHANNELS 6           // 4 câblés + 2 connecteurs libres
#endif
#ifndef MAX_TOTAL_LEDS
#define MAX_TOTAL_LEDS 192       // quota de LEDs partagé (576 o de SRAM)
#endif
#ifndef MAX_LEDS_PER_CHANNEL
#define MAX_LEDS_PER_CHANNEL 90  // borne matérielle d'UN canal
#endif

// ── ANIMATIONS (identifiants du protocole série v2) ────────────────
// Le modèle d'effet est une COMPOSITION « palette × animation » :
// l'animation décide de la façon dont la bande vit, la palette de ce
// qu'elle montre. Voir effects.h.
enum EffectAnim : uint8_t {
  ANIM_OFF          = 0,
  ANIM_STATIC       = 1,
  ANIM_PULSE        = 2,
  ANIM_INCANDESCENCE = 3,
  ANIM_SCROLL       = 4
};

// ── PALETTES (identifiants du protocole série v2) ──────────────────
enum EffectPalette : uint8_t {
  PAL_UNI       = 0,   // une seule couleur (color)
  PAL_DEUX      = 1,   // deux couleurs, coupure à u = 0.5
  PAL_DEGRADE   = 2,   // dégradé linéaire color → color2
  PAL_ARCENCIEL = 3,   // teinte de départ = color[0] (rouge)
  PAL_FEU       = 4    // arrêts chauds en PROGMEM (ignore les couleurs)
};

// ── Direction du défilement ────────────────────────────────────────
enum EffectDir : uint8_t {
  DIR_FWD = 0,
  DIR_REV = 1,
  DIR_BOUNCE = 2
};

// Version du firmware (protocole : PING → PONG 1, VERSION → VERSION x.y.z)
#define CODI6_FIRMWARE_VERSION "2.0.0"

// Bornes du protocole
#define CODI6_FPS_MIN 1
#define CODI6_FPS_MAX 60
#define CODI6_FPS_DEFAULT 25

// ── Configuration d'un canal (13 octets utiles, 14 en EEPROM) ──────
struct ChannelConfig {
  uint8_t leds;        // 0..MAX_LEDS_PER_CHANNEL (0 = canal éteint)
  uint8_t anim;        // EffectAnim
  uint8_t palette;     // EffectPalette
  uint8_t color[3];    // couleur principale R,G,B
  uint8_t color2[3];   // couleur secondaire R,G,B
  uint8_t speed;       // 0..100
  uint8_t brightness;  // 0..100
  uint8_t direction;   // EffectDir (défilement : fwd / rev / bounce)
  uint8_t depth;       // 0..100 (luminosité mini / traîne)
};

// Broches des canaux 1..6. Le câblage est physique : ces broches sont des
// constantes de compilation (elles servent de paramètres de template à
// FastLED — une pin ne peut PAS être une variable).
#define CODI6_PIN_CH1 6      // Ventilo 1          (câblé)
#define CODI6_PIN_CH2 5      // Ventilo 2          (câblé)
#define CODI6_PIN_CH3 3      // Ventilo 3          (câblé)
#define CODI6_PIN_CH4 9      // Façade Lancool II  (câblé)
#define CODI6_PIN_CH5 10     // libre (non câblé par défaut)
#define CODI6_PIN_CH6 11     // libre (non câblé par défaut)

// ── État global (RAM) ──────────────────────────────────────────────
extern ChannelConfig channels[MAX_CHANNELS];
extern uint8_t globalFps;

// Le tampon `leds[MAX_TOTAL_LEDS]` est déclaré dans codi6.ino : c'est
// FastLED qui en prend l'adresse, il doit être visible des addLeds.

// ── Quota / tranches ───────────────────────────────────────────────

// Somme des LEDs déclarées sur tous les canaux.
static inline uint16_t stateTotalLeds() {
  uint16_t total = 0;
  for (uint8_t c = 0; c < MAX_CHANNELS; c++) {
    total += channels[c].leds;
  }
  return total;
}

// offsets[c] = somme des `leds` des canaux PRÉCÉDENTS (tranche dynamique).
// Une tranche qui dépasserait le quota est bornée : l'état ne doit jamais
// pouvoir faire écrire hors du tampon `leds[MAX_TOTAL_LEDS]`.
static inline void stateComputeOffsets(uint16_t *offsets) {
  uint16_t running = 0;
  for (uint8_t c = 0; c < MAX_CHANNELS; c++) {
    offsets[c] = running;
    uint16_t n = channels[c].leds;
    if ((uint32_t)running + n > (uint32_t)MAX_TOTAL_LEDS) {
      n = (uint16_t)(MAX_TOTAL_LEDS - running);
    }
    running = (uint16_t)(running + n);
  }
}

// Verrait-on dépasser le quota en donnant `value` LEDs au canal `ch` ?
static inline bool stateWouldOverflow(uint8_t ch, uint16_t value) {
  uint32_t total = 0;
  for (uint8_t c = 0; c < MAX_CHANNELS; c++) {
    if (c == ch) {
      total += value;
    } else {
      total += channels[c].leds;
    }
  }
  return total > (uint32_t)MAX_TOTAL_LEDS;
}

// ── Disposition EEPROM ─────────────────────────────────────────────
//
//   0      magie 'C'
//   1      magie '6'
//   2      version de format (CODI6_EE_FORMAT_VERSION)
//   3      fps global
//   4..    MAX_CHANNELS enregistrements de 14 octets
//   n      CRC-8 des octets [0..n[
//
// Soit 4 + 6*14 + 1 = 89 octets (sur 1024 disponibles).
#define CODI6_EE_MAGIC0 0
#define CODI6_EE_MAGIC1 1
#define CODI6_EE_FORMAT 2
#define CODI6_EE_FPS 3
#define CODI6_EE_CH_BASE 4
#define CODI6_EE_CH_SIZE 14
#define CODI6_EE_CRC (CODI6_EE_CH_BASE + (MAX_CHANNELS * CODI6_EE_CH_SIZE))
#define CODI6_EE_TOTAL (CODI6_EE_CRC + 1)
// Format 3 : modèle « palette × animation » (anim + palette + depth).
// Aucune migration depuis le format 2 : une EEPROM d'un firmware 1.x est
// REJETÉE (magie/version/CRC) ⇒ stateDefaults() ⇒ tous les canaux `off`,
// puis le daemon repousse l'état (comportement nominal après un flash).
#define CODI6_EE_FORMAT_VERSION 3

// ── CRC-8 (poly 0x07, init 0x00) ───────────────────────────────────
static inline uint8_t codi6Crc8Update(uint8_t crc, uint8_t value) {
  crc ^= value;
  for (uint8_t bit = 0; bit < 8; bit++) {
    if (crc & 0x80) {
      crc = (uint8_t)((crc << 1) ^ 0x07);
    } else {
      crc = (uint8_t)(crc << 1);
    }
  }
  return crc;
}

// ── Défauts ────────────────────────────────────────────────────────

// État « sûr » : tous les canaux éteints. C'est ce qu'on applique quand
// l'EEPROM est vierge ou corrompue — on n'affiche JAMAIS un effet que
// l'utilisateur n'a pas demandé. Les longueurs par défaut sont
// plausibles (18 LEDs sur les 4 canaux câblés) mais l'animation reste `off`.
static inline void stateDefaults() {
  globalFps = CODI6_FPS_DEFAULT;
  for (uint8_t c = 0; c < MAX_CHANNELS; c++) {
    channels[c].leds = (c < 4) ? 18 : 0;
    channels[c].anim = ANIM_OFF;
    channels[c].palette = PAL_UNI;
    channels[c].color[0] = 255;
    channels[c].color[1] = 80;
    channels[c].color[2] = 0;
    channels[c].color2[0] = 255;
    channels[c].color2[1] = 0;
    channels[c].color2[2] = 0;
    channels[c].speed = 50;
    channels[c].brightness = 60;
    channels[c].direction = DIR_FWD;
    channels[c].depth = 30;
  }
}

// ── Migration de l'ancien `MODE` (firmware 1.x) ────────────────────
// `CH <n> MODE <id|nom>` reste accepté comme ALIAS LEGACY : il écrit le
// couple (anim, palette) selon la table de migration (miroir de
// ballistix/config.py:CODI6_LEGACY_EFFECTS et du front).
static inline void stateLegacyMode(uint8_t mode, uint8_t *anim,
                                   uint8_t *palette) {
  switch (mode) {
    case 1:  *anim = ANIM_STATIC;        *palette = PAL_UNI;       break;
    case 2:  *anim = ANIM_SCROLL;        *palette = PAL_ARCENCIEL; break;
    case 3:  *anim = ANIM_PULSE;         *palette = PAL_UNI;       break;
    case 4:  *anim = ANIM_SCROLL;        *palette = PAL_DEUX;      break;
    case 5:  *anim = ANIM_INCANDESCENCE; *palette = PAL_UNI;       break;
    case 0:
    default: *anim = ANIM_OFF;           *palette = PAL_UNI;       break;
  }
}

// ── (Dé)sérialisation d'un canal (14 octets) ───────────────────────
static inline void channelPack(uint8_t c, uint8_t *dst) {
  dst[0] = channels[c].leds;
  dst[1] = channels[c].anim;
  dst[2] = channels[c].palette;
  dst[3] = channels[c].color[0];
  dst[4] = channels[c].color[1];
  dst[5] = channels[c].color[2];
  dst[6] = channels[c].color2[0];
  dst[7] = channels[c].color2[1];
  dst[8] = channels[c].color2[2];
  dst[9] = channels[c].speed;
  dst[10] = channels[c].brightness;
  dst[11] = channels[c].direction;
  dst[12] = channels[c].depth;
  dst[13] = 0;  // réservé (alignement / évolution)
}

static inline void channelUnpack(uint8_t c, const uint8_t *src) {
  channels[c].leds = src[0] > MAX_LEDS_PER_CHANNEL ? MAX_LEDS_PER_CHANNEL : src[0];
  channels[c].anim = src[1] <= ANIM_SCROLL ? src[1] : ANIM_OFF;
  channels[c].palette = src[2] <= PAL_FEU ? src[2] : PAL_UNI;
  channels[c].color[0] = src[3];
  channels[c].color[1] = src[4];
  channels[c].color[2] = src[5];
  channels[c].color2[0] = src[6];
  channels[c].color2[1] = src[7];
  channels[c].color2[2] = src[8];
  channels[c].speed = src[9] > 100 ? 100 : src[9];
  channels[c].brightness = src[10] > 100 ? 100 : src[10];
  channels[c].direction = src[11] <= DIR_BOUNCE ? src[11] : DIR_FWD;
  channels[c].depth = src[12] > 100 ? 100 : src[12];
}

// ── EEPROM ─────────────────────────────────────────────────────────

static inline uint8_t eeRead(uint16_t addr) {
  return EEPROM.read(addr);
}

// Écrit un octet SEULEMENT s'il diffère : l'EEPROM AVR tolère ~100 000
// cycles d'effacement/écriture par cellule.
static inline void eeWrite(uint16_t addr, uint8_t value) {
  EEPROM.update(addr, value);
}

// Calcule le CRC-8 de l'image en EEPROM (octets [0..CODI6_EE_CRC[).
static uint8_t stateImageCrc() {
  uint8_t crc = 0;
  for (uint16_t addr = 0; addr < CODI6_EE_CRC; addr++) {
    crc = codi6Crc8Update(crc, eeRead(addr));
  }
  return crc;
}

// Sauvegarde l'état complet en EEPROM. Retourne true si le CRC relu
// correspond (relecture de vérification).
bool stateSaveEeprom() {
  eeWrite(CODI6_EE_MAGIC0, 'C');
  eeWrite(CODI6_EE_MAGIC1, '6');
  eeWrite(CODI6_EE_FORMAT, CODI6_EE_FORMAT_VERSION);
  eeWrite(CODI6_EE_FPS, globalFps);

  uint8_t buf[CODI6_EE_CH_SIZE];
  for (uint8_t c = 0; c < MAX_CHANNELS; c++) {
    channelPack(c, buf);
    for (uint8_t i = 0; i < CODI6_EE_CH_SIZE; i++) {
      eeWrite(CODI6_EE_CH_BASE + (uint16_t)c * CODI6_EE_CH_SIZE + i, buf[i]);
    }
  }
  eeWrite(CODI6_EE_CRC, stateImageCrc());
  return eeRead(CODI6_EE_CRC) == stateImageCrc();
}

// Restaure l'état depuis l'EEPROM. Retourne false (et laisse l'état
// intact) si magie, version de format ou CRC ne concordent pas.
bool stateLoadEeprom() {
  if (eeRead(CODI6_EE_MAGIC0) != 'C' || eeRead(CODI6_EE_MAGIC1) != '6') {
    return false;
  }
  if (eeRead(CODI6_EE_FORMAT) != CODI6_EE_FORMAT_VERSION) {
    return false;
  }
  if (eeRead(CODI6_EE_CRC) != stateImageCrc()) {
    return false;
  }

  uint8_t fps = eeRead(CODI6_EE_FPS);
  globalFps = (fps >= CODI6_FPS_MIN && fps <= CODI6_FPS_MAX) ? fps
                                                            : CODI6_FPS_DEFAULT;

  uint8_t buf[CODI6_EE_CH_SIZE];
  for (uint8_t c = 0; c < MAX_CHANNELS; c++) {
    for (uint8_t i = 0; i < CODI6_EE_CH_SIZE; i++) {
      buf[i] = eeRead(CODI6_EE_CH_BASE + (uint16_t)c * CODI6_EE_CH_SIZE + i);
    }
    channelUnpack(c, buf);
  }

  // Garde-fou : une EEPROM écrite avec un quota plus large ne doit pas
  // faire déborder le tampon. On tronque les derniers canaux.
  uint16_t budget = MAX_TOTAL_LEDS;
  for (uint8_t c = 0; c < MAX_CHANNELS; c++) {
    if (channels[c].leds > budget) {
      channels[c].leds = (uint8_t)budget;
    }
    budget = (uint16_t)(budget - channels[c].leds);
  }
  return true;
}

#endif  // CODI6_STATE_H
