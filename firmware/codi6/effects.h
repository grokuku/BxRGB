// effects.h — rendu des effets CODI6 : « PALETTE × ANIMATION ».
//
// Le modèle d'effet n'est plus une liste de 6 effets monolithiques mais la
// COMPOSITION de deux choix indépendants :
//
//   PALETTE   P(u) → CRGB : uni, deux, degrade, arcenciel, feu
//   ANIMATION a_i(t)      : off, static, pulse, incandescence, scroll
//
// Pour chaque LED i d'une bande de n LEDs (u_i = i/(n-1)) :
//
//     v_i    = wrap01(u_i − δu(t))          // δu = 0 sauf en `scroll`
//     out[i] = fxScale( P(v_i), (L * a_i(t)) / 255 )
//
// ce qui donne son sens à `depth` (0..100) : `low = depth * 255 / 100` est
// la luminosité MINIMALE de `pulse` / `incandescence`, et la profondeur de
// la TRAÎNE de `scroll`.
//
// ── Ce que la refonte a supprimé ────────────────────────────────────
//   * `fxHeat[90]` : la table de chaleur de l'ancien `fire` (Fire2012),
//     PARTAGÉE entre canaux (deux canaux en feu se marchaient dessus et le
//     champ évoluait N fois plus vite) ;
//   * `CRGBPalette16` (48 o de SRAM) : les arrêts de la palette « feu »
//     sont désormais lus directement en PROGMEM ;
//   * `fxRng` : plus de générateur à état — l'incandescence tire sa phase,
//     son amplitude et son scintillement d'un HASH DÉTERMINISTE de
//     (index de LED, numéro de canal) : 0 octet de table, et chaque LED a
//     sa propre vie (jamais deux LEDs en phase).
//
// Bilan SRAM : −90 (fxHeat) −48 (palette) −12 (fxRng) +12 (ChannelConfig
// passe de 11 à 13 o/canal) ≈ −138 o. Aucun état d'animation n'est
// partagé entre canaux : `fxPhase[c]` est PAR CANAL, `fxFrame` n'est
// qu'une base de temps en lecture seule.
//
// Chaque canal reçoit sa TRANCHE : `out = leds + offset`, `n = leds du
// canal` (offset = somme des leds des canaux précédents). Les fonctions
// n'écrivent JAMAIS au-delà de `n`.
#ifndef CODI6_EFFECTS_H
#define CODI6_EFFECTS_H

#include <Arduino.h>
#include <FastLED.h>
#include "state.h"

// ── État d'animation : PAR CANAL, aucune table partagée ────────────
// Phase 16 bits par canal (12 o) — l'incrément par trame est un uint16_t
// (64..1024 pour `scroll`, 16..128 pour `pulse`/`incandescence`).
static uint16_t fxPhase[MAX_CHANNELS];
// Base de temps GLOBALE en lecture seule (scintillement ~12 Hz à 25 i/s).
// Aucun canal ne la modifie : elle ne couple donc rien.
static uint8_t fxFrame = 0;

// Remise à zéro de l'état d'animation (au démarrage). Il n'y a PLUS de
// table partagée à effacer : l'ancien `effectsResetSlice()` (qui effaçait
// les premières cellules des AUTRES canaux en feu) a disparu avec `fxHeat`.
void effectsResetAll() {
  for (uint8_t c = 0; c < MAX_CHANNELS; c++) {
    fxPhase[c] = 0;
  }
  fxFrame = 0;
}

// Avance la base de temps (appelée une fois par trame par renderAndShow).
void effectsTick() {
  fxFrame++;
}

// ── Arrêts de la palette « feu » : en PROGMEM (0 octet de SRAM) ────
// 5 arrêts : noir → braise → rouge → orange → jaune-blanc. L'ancien
// `DEFINE_GRADIENT_PALETTE` coûtait 48 o de SRAM (CRGBPalette16).
static const uint8_t CODI6_FIRE_STOPS[5][3] PROGMEM = {
  {   0,   0,   0 },   // 0.00  noir
  { 110,   0,   0 },   // 0.25  braise
  { 220,  40,   0 },   // 0.50  rouge-orange
  { 255, 150,  20 },   // 0.75  orange clair
  { 255, 250, 180 }    // 1.00  jaune-blanc
};

static inline uint8_t fxStop(uint8_t row, uint8_t col) {
  return pgm_read_byte(&CODI6_FIRE_STOPS[row][col]);
}

// ── Helpers de couleur ─────────────────────────────────────────────
static inline CRGB fxColor(const uint8_t *rgb) {
  return CRGB(rgb[0], rgb[1], rgb[2]);
}

// Applique une échelle 0..255 sans jamais éteindre complètement aux
// faibles valeurs (nscale8_video conserve un rendu visible).
static inline CRGB fxScale(CRGB c, uint8_t level) {
  c.nscale8_video(level);
  return c;
}

// ── PALETTES : P(u) → CRGB, u ∈ 0..255 (0 = début, 255 = fin) ──────
static CRGB fxPalette(const ChannelConfig *cfg, uint8_t u) {
  switch (cfg->palette) {
    case PAL_DEUX:
      // coupure franche à u = 0.5
      return (u < 128) ? fxColor(cfg->color) : fxColor(cfg->color2);
    case PAL_DEGRADE:
      return blend(fxColor(cfg->color), fxColor(cfg->color2), u);
    case PAL_ARCENCIEL:
      // la teinte de départ est le canal rouge de `color`
      return CHSV((uint8_t)(cfg->color[0] + u), 255, 255);
    case PAL_FEU: {
      // interpolation linéaire entre deux arrêts PROGMEM (4 segments)
      const uint8_t seg = (uint8_t)(u >> 6);            // 0..3
      const uint8_t frac = (uint8_t)((u & 0x3F) << 2);  // 0..252 ≈ 0..1
      const uint8_t red = lerp8by8(fxStop(seg, 0), fxStop(seg + 1, 0), frac);
      const uint8_t green = lerp8by8(fxStop(seg, 1), fxStop(seg + 1, 1), frac);
      const uint8_t blue = lerp8by8(fxStop(seg, 2), fxStop(seg + 1, 2), frac);
      return CRGB(red, green, blue);
    }
    case PAL_UNI:
    default:
      return fxColor(cfg->color);
  }
}

// ── Hash déterministe (index, canal, sel) → 0..255 ─────────────────
// C'est CE qui remplace la table de chaleur : chaque LED tire de ce hash
// sa phase, son amplitude et sa phase de scintillement. Déterministe
// (deux trames ne « sautent » pas), sans état, sans table, sans division.
static inline uint8_t fxHash(uint8_t i, uint8_t ch, uint8_t salt) {
  uint16_t h = (uint16_t)((uint16_t)i * 0x9E37u)
             ^ (uint16_t)((uint16_t)ch * 0x1F3Du)
             ^ (uint16_t)((uint16_t)salt * 0x7B1Fu);
  h = (uint16_t)(h + ((uint16_t)i << 5));
  h ^= (uint16_t)(h >> 7);
  h = (uint16_t)(h * 0x2545u);
  h ^= (uint16_t)(h >> 9);
  return (uint8_t)(h & 0xFFu);
}

// ── Incréments de phase par trame (calibrés, sans division) ────────
// `scroll` défile vite (64..1024), `pulse`/`incandescence` respirent
// lentement (16..128).
static inline uint16_t fxIncrement(const ChannelConfig *cfg) {
  if (cfg->anim == ANIM_SCROLL) {
    return (uint16_t)(64 + ((uint16_t)cfg->speed * 960) / 100);
  }
  return (uint16_t)(16 + ((uint16_t)cfg->speed * 112) / 100);
}

// ── Point d'entrée : rendu d'un canal dans SA tranche ──────────────
// `out` = leds + offset, `offset` = position absolue dans le tampon
// partagé (non utilisée : aucune table n'est indexée par l'offset),
// `n` = nombre de LEDs déclarées par ce canal.
void effectRender(uint8_t ch, CRGB *out, uint16_t offset, uint8_t n) {
  (void)offset;
  const ChannelConfig *cfg = &channels[ch];
  if (n == 0) {
    return;  // canal non piloté : on ne touche pas à la tranche
  }

  // L = luminosité du canal (0..255), low = plancher de `depth` (0..255).
  const uint8_t L = (uint8_t)(((uint16_t)cfg->brightness * 255) / 100);
  const uint8_t low = (uint8_t)(((uint16_t)cfg->depth * 255) / 100);

  // ── Éteint : noir franc ──────────────────────────────────────────
  if (cfg->anim == ANIM_OFF) {
    for (uint8_t i = 0; i < n; i++) {
      out[i] = CRGB::Black;
    }
    return;
  }

  // Pas de LED unique : u_i = i/(n-1) n'a de sens qu'à partir de 2.
  const uint8_t span = (n > 1) ? (uint8_t)(255 / (n - 1)) : 0;

  // ── Fixe : la palette déployée sur la bande, sans temps ──────────
  if (cfg->anim == ANIM_STATIC) {
    for (uint8_t i = 0; i < n; i++) {
      const uint8_t u = (uint8_t)(i * span);
      out[i] = fxScale(fxPalette(cfg, u), L);
    }
    return;
  }

  // ── Animations temporelles : la phase avance d'un pas par trame ───
  fxPhase[ch] = (uint16_t)(fxPhase[ch] + fxIncrement(cfg));
  // t = base de temps 8 bits : chaque pas d'incrément avance t de 1/16.
  const uint8_t t = (uint8_t)(fxPhase[ch] >> 4);

  // δu(t) : décalage de palette. Seul `scroll` en a un.
  uint8_t du = 0;
  if (cfg->anim == ANIM_SCROLL) {
    if (cfg->direction == DIR_REV) {
      du = (uint8_t)(0 - t);            // u + t : défilement inverse
    } else if (cfg->direction == DIR_BOUNCE) {
      // Aller-retour par COMPLÉMENT À 1 de la phase (aucune division) :
      // la seconde moitié du cycle rejoue la phase à l'envers
      // (t = 0..127 → 0..127 ; t = 128..255 → 127..0), puis ×2 pour
      // couvrir toute la palette.
      du = (uint8_t)((uint8_t)((t & 0x80) ? (uint8_t)(~t) : t) << 1);
    } else {
      du = t;                           // u − t : défilement avant
    }
  }

  for (uint8_t i = 0; i < n; i++) {
    const uint8_t u = (uint8_t)(i * span);
    const uint8_t v = (uint8_t)(u - du);   // wrap01 (débordement uint8)
    uint8_t a = 255;                       // amplitude 0..255

    switch (cfg->anim) {
      case ANIM_PULSE: {
        // Sinusoïde sur toute la bande (toutes les LEDs ensemble),
        // plancher = `low` : la bande ne s'éteint jamais complètement.
        const uint8_t wave = sin8(t);
        a = lerp8by8(low, 255, wave);
        break;
      }
      case ANIM_INCANDESCENCE: {
        // L'effet des barrettes de RAM : par LED, DEUX ondes sinusoïdales
        // désynchronisées (phases et vitesses distinctes, tirées du hash)
        // + un scintillement ~12 Hz (sin8 d'une phase qui avance d'un
        // demi-cycle par trame à 25 i/s). Jamais deux LEDs en phase,
        // jamais toute la bande noire : l'amplitude est bornée par `low`.
        const uint8_t h1 = fxHash(i, ch, 0x11);
        const uint8_t h2 = fxHash(i, ch, 0x53);
        const uint8_t h3 = fxHash(i, ch, 0x9B);
        const uint8_t w1 = sin8((uint8_t)(t + h1));
        const uint8_t w2 = sin8((uint8_t)((uint8_t)(t << 1) + h2));
        uint8_t m = (uint8_t)(((uint16_t)w1 + (uint16_t)w2) >> 1);
        const uint8_t flicker = sin8((uint8_t)((uint8_t)(fxFrame << 7) + h3));
        // m reste le moteur (80 %), le scintillement ajoute 20 %.
        m = (uint8_t)(scale8(m, 204) + scale8(flicker, 51));
        a = lerp8by8(low, 255, m);
        break;
      }
      case ANIM_SCROLL:
      default: {
        // Traîne : l'amplitude décroît de la tête (v = 0) vers la queue
        // (v = 255). depth = 0 → pas de traîne (255 partout), depth = 100
        // → la queue s'éteint complètement.
        a = (uint8_t)(255 - (uint8_t)(((uint16_t)low * v) >> 8));
        break;
      }
    }

    const uint8_t level = (uint8_t)scale8(L, a);   // (L * a) / 255
    out[i] = fxScale(fxPalette(cfg, v), level);
  }
}

#endif  // CODI6_EFFECTS_H
