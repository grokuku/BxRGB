// effects.h — rendu des effets CODI6 (un effet indépendant par canal).
//
// Contraintes : ATmega328P, 2 Ko de SRAM. On n'embarque PAS les 9 tableaux
// `int[73]` du sketch d'origine (1 314 octets de SRAM à eux seuls !) :
// l'effet « feu » est ré-implémenté avec UNE table de chaleur
// `uint8_t fxHeat[MAX_LEDS_PER_CHANNEL]` (90 o, indexée par la position
// DANS le canal), une palette 16 couleurs et un
// générateur pseudo-aléatoire local par canal (xorshift16, aucune table,
// aucune division).
//
// Chaque canal reçoit sa TRANCHE : `out = leds + offset`, `n = leds du
// canal` (offset = somme des leds des canaux précédents). Les fonctions
// n'écrivent JAMAIS au-delà de `n`.
#ifndef CODI6_EFFECTS_H
#define CODI6_EFFECTS_H

#include <Arduino.h>
#include <FastLED.h>
#include "state.h"

// ── Palette du feu ─────────────────────────────────────────────────
// 16 entrées interpolées (noir → rouge sombre → orange → jaune → blanc).
// `DEFINE_GRADIENT_PALETTE` place les arrêts en PROGMEM ; l'objet
// CRGBPalette16 qui en découle occupe 48 o de SRAM (partagé par tous les
// canaux, il n'est instancié qu'une fois).
DEFINE_GRADIENT_PALETTE(codi6_fire_gp) {
  0,     0,   0,   0,    // noir
  32,   40,   0,   0,    // braise sombre
  64,   90,   0,   0,    // rouge
  96,  150,  10,   0,    // rouge vif
  128, 200,  40,   0,    // orange-rouge
  160, 230,  90,   0,    // orange
  192, 245, 150,  20,    // orange clair
  224, 255, 210,  90,    // jaune
  255, 255, 255, 200     // blanc chaud
};
const CRGBPalette16 codi6_fire_palette(codi6_fire_gp);

// ── État d'animation ───────────────────────────────────────────────
// UNE seule table de chaleur, indexée par la position DANS LE CANAL
// (0..n-1, n <= MAX_LEDS_PER_CHANNEL) — PAS par la position absolue dans
// le tampon partagé : les tranches des canaux sont disjointes dans
// `leds[]` et le rendu est séquentiel (un canal à la fois). Elle est donc
// dimensionnée par la borne d'UN canal (90 o) au lieu du quota total
// (192 o). Mesuré au premier build réel : 192 o de table + 576 o de `leds`
// + 157 o de `Serial` + 96 o de tampon de ligne + ~220 o de tables
// virtuelles FastLED dépassaient le budget de 1 600 o de RAM globale.
static uint8_t fxHeat[MAX_LEDS_PER_CHANNEL];
// phase d'animation 16 bits, par canal (rainbow / breathe / chase).
static uint16_t fxPhase[MAX_CHANNELS];
// graine du générateur pseudo-aléatoire local (feu) — jamais 0,
// amorcée par effectsResetAll() (aucune liste d'initialisation : le
// tableau suit MAX_CHANNELS, qui est paramétrable à la compilation).
static uint16_t fxRng[MAX_CHANNELS];

// Longueur de la traîne du chenillard (LEDs).
#define CODI6_CHASE_TAIL 6

// ── Générateur pseudo-aléatoire local (xorshift16, 0 division) ─────
static inline uint16_t fxNext(uint8_t ch) {
  uint16_t x = fxRng[ch];
  if (x == 0) {
    x = 0xACE1;
  }
  x ^= (uint16_t)(x << 7);
  x ^= (uint16_t)(x >> 9);
  x ^= (uint16_t)(x << 8);
  fxRng[ch] = x;
  return x;
}

// Nombre pseudo-aléatoire dans [0, bound[ (bound > 0).
static inline uint8_t fxRandom(uint8_t ch, uint8_t bound) {
  if (bound == 0) {
    return 0;
  }
  return (uint8_t)(fxNext(ch) % bound);
}

// ── Remise à zéro de l'état d'animation ────────────────────────────
// `offset`/`n` = tranche du canal dans `leds[]` ; la table de chaleur est
// locale au canal (indexée 0..n-1) → on efface fxHeat[0..n[.
void effectsResetSlice(uint16_t offset, uint8_t n) {
  (void)offset;   // conservé pour la signature : la table est par canal
  for (uint8_t i = 0; i < n && i < MAX_LEDS_PER_CHANNEL; i++) {
    fxHeat[i] = 0;
  }
}

void effectsResetAll() {
  uint16_t offsets[MAX_CHANNELS];
  stateComputeOffsets(offsets);
  for (uint8_t c = 0; c < MAX_CHANNELS; c++) {
    effectsResetSlice(offsets[c], channels[c].leds);
    fxPhase[c] = 0;
    if (fxRng[c] == 0) {
      // graines distinctes par canal (xorshift16 : jamais 0)
      fxRng[c] = (uint16_t)(0xACE1 + (uint16_t)c * 0x1F3D);
    }
  }
}

// ── Helpers de couleur ─────────────────────────────────────────────
static inline CRGB fxColor(const uint8_t *rgb) {
  return CRGB(rgb[0], rgb[1], rgb[2]);
}

// Applique la luminosité (0..255) sans jamais éteindre complètement aux
// faibles valeurs (nscale8_video conserve un rendu visible).
static inline CRGB fxScale(CRGB c, uint8_t level) {
  c.nscale8_video(level);
  return c;
}

// ── Effets ─────────────────────────────────────────────────────────

// `static` : couleur unie.
static void fxSolid(const ChannelConfig *cfg, CRGB *out, uint8_t n,
                    uint8_t level) {
  CRGB c = fxScale(fxColor(cfg->color), level);
  for (uint8_t i = 0; i < n; i++) {
    out[i] = c;
  }
}

// `rainbow` : arc-en-ciel réparti sur la bande, qui défile.
static void fxRainbow(const ChannelConfig *cfg, uint8_t ch, CRGB *out,
                      uint8_t n, uint8_t level) {
  const uint8_t inc = (uint8_t)(1 + (cfg->speed >> 2));
  fxPhase[ch] = (uint16_t)(fxPhase[ch] + inc);
  const uint8_t base = (uint8_t)(fxPhase[ch] >> 5);
  const uint8_t span = (n > 1) ? (uint8_t)(255 / (n - 1)) : 0;
  for (uint8_t i = 0; i < n; i++) {
    uint8_t idx = (cfg->direction == DIR_REV) ? (uint8_t)(n - 1 - i) : i;
    uint8_t hue = (uint8_t)(base + (uint8_t)(idx * span));
    out[i] = fxScale(CHSV(hue, 255, 255), level);
  }
}

// `breathe` : respiration sinusoïdale sur la couleur du canal.
static void fxBreathe(const ChannelConfig *cfg, uint8_t ch, CRGB *out,
                      uint8_t n, uint8_t level) {
  const uint8_t inc = (uint8_t)(1 + (cfg->speed >> 3));
  fxPhase[ch] = (uint16_t)(fxPhase[ch] + inc);
  // sin8 : 0..255 sur un tour complet (256 pas).
  const uint8_t wave = sin8((uint8_t)(fxPhase[ch] >> 3));
  const uint8_t scaled = (uint8_t)(((uint16_t)wave * level) / 255);
  CRGB c = fxColor(cfg->color);
  c.nscale8_video(scaled);
  for (uint8_t i = 0; i < n; i++) {
    out[i] = c;
  }
}

// `chase` : chenillard avec traîne (direction fwd/rev).
static void fxChase(const ChannelConfig *cfg, uint8_t ch, CRGB *out,
                    uint8_t n, uint8_t level) {
  const uint8_t inc = (uint8_t)(1 + (cfg->speed >> 2));
  fxPhase[ch] = (uint16_t)(fxPhase[ch] + inc);
  const uint8_t head = (uint8_t)((fxPhase[ch] >> 8) % n);
  const uint8_t tail = (CODI6_CHASE_TAIL < n) ? CODI6_CHASE_TAIL : n;
  const CRGB head_col = fxColor(cfg->color);
  const CRGB tail_col = fxColor(cfg->color2);

  for (uint8_t i = 0; i < n; i++) {
    uint8_t d;
    if (cfg->direction == DIR_REV) {
      d = (uint8_t)((i + n - head) % n);
    } else {
      d = (uint8_t)((head + n - i) % n);
    }
    if (d < tail) {
      // 0 à la tête → 255 au bout de la traîne (dégradé vers color2).
      uint8_t fade = (uint8_t)((uint16_t)d * 255 / tail);
      CRGB c = blend(head_col, tail_col, fade);
      // Extinction progressive le long de la traîne.
      uint8_t att = (uint8_t)(255 - (uint16_t)d * 200 / tail);
      c.nscale8_video(att);
      out[i] = fxScale(c, level);
    } else {
      out[i] = CRGB::Black;
    }
  }
}

// `fire` : champ de chaleur (Fire2012 compressé, 0 table de 73 entiers).
// La table de chaleur est PARTAGÉE entre les canaux mais indexée par la
// position DANS LE CANAL (0..n-1) : le rendu est séquentiel, chaque canal
// repart de sa propre base de feu.
//
//   1. refroidissement : chaque cellule perd une quantité aléatoire ;
//   2. diffusion : la chaleur remonte d'une cellule ;
//   3. ignition : quelques étincelles à la base ;
//   4. rendu : heat → palette 16 couleurs.
static void fxFire(const ChannelConfig *cfg, uint8_t ch, CRGB *out,
                   uint16_t offset, uint8_t n, uint8_t level) {
  (void)offset;                 // la table de chaleur est locale au canal
  if (n > MAX_LEDS_PER_CHANNEL) {
    n = MAX_LEDS_PER_CHANNEL;   // borne dure : aucun débordement possible
  }
  uint8_t *heat = fxHeat;

  if (n < 2) {
    // Une seule LED : pas de diffusion possible, on rend une braise.
    uint8_t h = (uint8_t)(120 + fxRandom(ch, 100));
    out[0] = fxScale(ColorFromPalette(codi6_fire_palette, h), level);
    return;
  }

  // Refroidissement : 60 (vitesse 0) → 20 (vitesse 100).
  const uint8_t cooling = (uint8_t)(60 - ((uint16_t)cfg->speed * 40) / 100);
  // Étincelles : 45 (vitesse 0) → 100 (vitesse 100).
  const uint8_t sparks = (uint8_t)(45 + ((uint16_t)cfg->speed * 55) / 100);

  // 1. refroidissement
  for (uint8_t i = 0; i < n; i++) {
    uint8_t delta = fxRandom(ch, cooling);
    uint8_t h = heat[i];
    heat[i] = (h > delta) ? (uint8_t)(h - delta) : 0;
  }

  // 2. diffusion vers le haut (i dépend de i-1 et i-2)
  for (uint8_t i = (uint8_t)(n - 1); i >= 2; i--) {
    uint16_t sum = (uint16_t)heat[i - 1] + (uint16_t)heat[i - 2]
                 + (uint16_t)heat[i - 2];
    heat[i] = (uint8_t)(sum / 3);
  }
  heat[1] = heat[0];

  // 3. ignition à la base
  if (fxRandom(ch, 255) < sparks) {
    uint8_t base = (uint8_t)(n / 2);
    uint8_t pos = fxRandom(ch, base ? base : 1);
    heat[pos] = (uint8_t)(160 + fxRandom(ch, 96));
  }

  // 4. rendu (direction rev = miroir)
  for (uint8_t i = 0; i < n; i++) {
    uint8_t src = (cfg->direction == DIR_REV) ? (uint8_t)(n - 1 - i) : i;
    out[i] = fxScale(ColorFromPalette(codi6_fire_palette, heat[src]), level);
  }
}

// ── Point d'entrée : rendu d'un canal dans SA tranche ──────────────
// `out` = leds + offset, `offset` = position absolue dans le tampon
// partagé, `n` = nombre de LEDs déclarées par ce canal.
void effectRender(uint8_t ch, CRGB *out, uint16_t offset, uint8_t n) {
  const ChannelConfig *cfg = &channels[ch];
  if (n == 0) {
    return;  // canal non piloté : on ne touche pas à la tranche
  }
  const uint8_t level = (uint8_t)(((uint16_t)cfg->brightness * 255) / 100);

  switch (cfg->mode) {
    case MODE_OFF:
      for (uint8_t i = 0; i < n; i++) {
        out[i] = CRGB::Black;
      }
      break;
    case MODE_STATIC:
      fxSolid(cfg, out, n, level);
      break;
    case MODE_RAINBOW:
      fxRainbow(cfg, ch, out, n, level);
      break;
    case MODE_BREATHE:
      fxBreathe(cfg, ch, out, n, level);
      break;
    case MODE_CHASE:
      fxChase(cfg, ch, out, n, level);
      break;
    case MODE_FIRE:
    default:
      fxFire(cfg, ch, out, offset, n, level);
      break;
  }
}

#endif  // CODI6_EFFECTS_H
