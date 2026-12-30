// FastLED.h — STUB hôte (x86) des seules primitives utilisées par le
// firmware CODI6. La sémantique reproduite est celle de FastLED 3.3.3 :
//   * scale8 / nscale8_video / lerp8by8 / sin8 / blend
//   * CRGB, CHSV (conversion implicite), FastLED[c].show(ptr, n, scale)
//
// Les valeurs numériques sont celles de la librairie (arrondis compris) :
// c'est ce qui permet de MESURER sur l'hôte la cadence réelle des effets.
#ifndef CODI6_HOST_FASTLED_H
#define CODI6_HOST_FASTLED_H

#include <stdint.h>
#include <math.h>

// ── Échelles 8 bits ────────────────────────────────────────────────

// scale8 : (i * scale) / 256, tronqué (comme FastLED).
static inline uint8_t scale8(uint8_t i, uint8_t scale) {
  return (uint8_t)(((uint16_t)i * (uint16_t)scale) >> 8);
}

// scale8_video : ne s'éteint jamais tant que i et scale sont non nuls.
static inline uint8_t scale8_video(uint8_t i, uint8_t scale) {
  return (uint8_t)((((uint16_t)i * (uint16_t)scale) >> 8)
                   + ((i && scale) ? 1 : 0));
}

// lerp8by8 : begin → end selon frac (0 → begin, 255 → end).
static inline uint8_t lerp8by8(uint8_t begin, uint8_t end, uint8_t frac) {
  int delta = (int)end - (int)begin;
  return (uint8_t)((int)begin + (delta * (int)frac) / 256);
}

// sin8 : sinusoïde 8 bits (sin8(0)=128, sin8(64)=255, sin8(192)=0).
static inline uint8_t sin8(uint8_t theta) {
  double angle = 2.0 * 3.14159265358979323846 * (double)theta / 256.0;
  long v = lround(127.5 + 127.5 * sin(angle));
  if (v < 0) v = 0;
  if (v > 255) v = 255;
  return (uint8_t)v;
}

// ── CRGB / CHSV ────────────────────────────────────────────────────

struct CRGB {
  uint8_t r, g, b;

  CRGB() : r(0), g(0), b(0) {}
  CRGB(uint8_t rr, uint8_t gg, uint8_t bb) : r(rr), g(gg), b(bb) {}

  uint8_t &operator[](int i) {
    return (i == 0) ? r : ((i == 1) ? g : b);
  }
  const uint8_t &operator[](int i) const {
    return (i == 0) ? r : ((i == 1) ? g : b);
  }

  CRGB &nscale8_video(uint8_t scaledown) {
    r = scale8_video(r, scaledown);
    g = scale8_video(g, scaledown);
    b = scale8_video(b, scaledown);
    return *this;
  }

  static const CRGB Black;
};

// Définition hors classe (le harnais est compilé en une seule UT).
const CRGB CRGB::Black(0, 0, 0);

struct CHSV {
  uint8_t h, s, v;
  CHSV(uint8_t hh, uint8_t ss, uint8_t vv) : h(hh), s(ss), v(vv) {}

  // Conversion HSV → RGB (secteurs 60°, comme FastLED).
  operator CRGB() const {
    if (s == 0) {
      return CRGB(v, v, v);
    }
    uint8_t region = (uint8_t)(h / 43);
    uint8_t remainder = (uint8_t)((h - (region * 43)) * 6);
    uint8_t p = scale8(v, (uint8_t)(255 - s));
    uint8_t q = scale8(v, (uint8_t)(255 - scale8(s, remainder)));
    uint8_t t = scale8(v,
        (uint8_t)(255 - scale8(s, (uint8_t)(255 - remainder))));
    switch (region) {
      case 0:  return CRGB(v, t, p);
      case 1:  return CRGB(q, v, p);
      case 2:  return CRGB(p, v, t);
      case 3:  return CRGB(p, q, v);
      case 4:  return CRGB(t, p, v);
      default: return CRGB(v, p, q);
    }
  }
};

// blend(a, b, frac) : interpolation linéaire par canal.
static inline CRGB blend(const CRGB &a, const CRGB &b, uint8_t frac) {
  return CRGB(lerp8by8(a.r, b.r, frac),
              lerp8by8(a.g, b.g, frac),
              lerp8by8(a.b, b.b, frac));
}

// ── Contrôleurs ────────────────────────────────────────────────────

enum EOrder { RGB = 0, GRB, BRG, RBG, GBR, BGR };

// Marqueur de chipset (seuls les paramètres de template comptent).
template <uint8_t DATA_PIN, EOrder RGB_ORDER> class WS2812B {
 public:
  WS2812B() {}
};

class CLEDController {
 public:
  CRGB *data;
  int count;
  uint8_t order;
  unsigned long shows;

  CLEDController() : data(NULL), count(0), order(0), shows(0) {}

  // FastLED 3.x : réassigne pointeur ET longueur du contrôleur.
  void setLeds(CRGB *newData, int nLeds) {
    data = newData;
    count = nLeds;
  }

  // show(const CRGB *data, int nLeds, uint8_t scale) : 3e argument
  // obligatoire en 3.3.3 (l'échelle matérielle, 255 = neutre).
  void show(const CRGB *leds, int nLeds, uint8_t scale) {
    (void)leds;
    (void)nLeds;
    (void)scale;
    shows++;
  }
};

class CFastLED {
 public:
  CLEDController controllers[8];
  uint8_t numControllers;
  uint8_t brightness;

  CFastLED() : numControllers(0), brightness(255) {}

  CLEDController &operator[](int index) { return controllers[index]; }

  template <template <uint8_t, EOrder> class CHIPSET, uint8_t DATA_PIN,
            EOrder RGB_ORDER>
  CLEDController &addLeds(CRGB *data, int nLedsOrOffset,
                          int nLedsIfOffset = 0) {
    CLEDController &ctrl = controllers[numControllers++];
    // addLeds(data, offset, count) : 2e arg = offset, 3e = compte.
    if (nLedsIfOffset) {
      ctrl.setLeds(data + nLedsOrOffset, nLedsIfOffset);
    } else {
      ctrl.setLeds(data, nLedsOrOffset);
    }
    ctrl.order = (uint8_t)RGB_ORDER;
    return ctrl;
  }

  void setBrightness(uint8_t scale) { brightness = scale; }
  void clear(bool writeData = false) {
    (void)writeData;
    for (uint8_t i = 0; i < numControllers; i++) {
      for (int j = 0; j < controllers[i].count; j++) {
        controllers[i].data[j] = CRGB(0, 0, 0);
      }
    }
  }
  void show() {
    for (uint8_t i = 0; i < numControllers; i++) {
      controllers[i].shows++;
    }
  }
};

extern CFastLED FastLED;

#endif  // CODI6_HOST_FASTLED_H
