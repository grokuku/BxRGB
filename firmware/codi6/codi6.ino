// codi6.ino — firmware du contrôleur ARGB Gelid CODI6 (Arduino UNO / CH340).
//
// Matériel : ATmega328P @ 16 MHz, 32 Ko flash, 2 Ko SRAM, 1 Ko EEPROM.
// Connecteurs WS2812B (ordre GRB) : canaux 1..4 sur D6, D5, D3, D9
// (ventilo 1, ventilo 2, ventilo 3, façade Lian Li Lancool II) ; les
// canaux 5 et 6 sont réservés sur D10 et D11 (libres, non câblés par
// défaut) pour ne pas bloquer leur usage futur.
//
// MODÈLE MÉMOIRE : QUOTA DE LED TOTAL PARTAGÉ (voir state.h)
// Un seul tampon `leds[MAX_TOTAL_LEDS]` ; chaque canal possède une tranche
// DYNAMIQUE dont l'offset est la somme des `leds` des canaux précédents.
// Un canal qui déclare 18 LEDs n'en consomme que 18.
//
// Principe : le MCU rend les effets LUI-MÊME. Le daemon (ballistix/codi6.py)
// n'envoie que des paramètres (mode, couleurs, vitesse, luminosité, longueur
// de bande) — jamais de pixels. Le boîtier continue donc d'animer quand le
// daemon est arrêté (c'est le principe), et le lien série reste calme.
//
// Protocole : ASCII, 115200 8N1, une commande par ligne terminée par '\n',
// 95 caractères maximum, insensible à la casse. Voir README.md.
//
// Tailles paramétrables :
//     -DMAX_CHANNELS=6 -DMAX_TOTAL_LEDS=192 -DMAX_LEDS_PER_CHANNEL=90

#include <FastLED.h>

#include "state.h"
#include "effects.h"

// ── État global : DÉFINITIONS (state.h les déclare `extern`) ────────
// Sans ces deux définitions, l'édition de liens échoue :
//   undefined reference to `channels' / to `globalFps'
// `stateDefaults()` (state.h) écrase ensuite ces valeurs au démarrage.
ChannelConfig channels[MAX_CHANNELS];
uint8_t globalFps = CODI6_FPS_DEFAULT;

// ── Tampon de LEDs : UN SEUL, dimensionné par le quota total ───────
// 192 × 3 octets = 576 o de SRAM. Les tranches des canaux sont des vues
// de ce tampon (offset dynamique) — plus de tranches fixes de 48.
static CRGB leds[MAX_TOTAL_LEDS];

// ── Rendu par canal ────────────────────────────────────────────────
// FastLED 3.x : CLEDController::show(const CRGB*, int nLeds, uint8_t)
// n'allume QUE les n LEDs de la tranche du canal (les autres canaux ne
// sont pas réémis : on économise ~30 µs/LED d'interruptions coupées).
// Si cette surcharge n'existe pas dans la version installée, compiler avec
// -DCODI6_USE_GLOBAL_SHOW=1 : repli sur FastLED.show() (chaque contrôleur
// garde sa propre tranche — pointeur + longueur — donc le rendu reste
// correct).
// ⚠ Attention : cette surcharge prend TOUJOURS 3 arguments
// (données, nombre de LED, échelle 0..255) — la forme à 2 arguments
// n'existe pas en FastLED 3.3.3 (« no matching function for call to
// CLEDController::show(CRGB*, const uint8_t&) »). On passe 255 : la
// luminosité par canal est déjà appliquée par effects.h (nscale8_video),
// une seconde échelle l'écraserait.
#ifndef CODI6_USE_GLOBAL_SHOW
#define CODI6_USE_GLOBAL_SHOW 0
#endif

// Mise à jour À CHAUD des tranches : CLEDController::setLeds(CRGB*, int)
// réassigne le pointeur ET le nombre de LEDs d'un contrôleur. C'est la
// seule façon propre de changer une longueur sans ré-enregistrer un
// contrôleur (addLeds ne se retire pas : rappeler addLeds créerait un
// doublon). Si votre version de FastLED n'expose pas setLeds : compiler
// avec -DCODI6_USE_SETLEDS=0 → la longueur enregistrée au démarrage est
// FIGÉE : `CH n LEDS` répond `ERR BAD_VALUE` dès qu'il demande une autre
// longueur (il faut `SAVE` puis redémarrer le MCU — ouvrir le port série
// pulse DTR). Aucune incohérence de rendu dans les deux cas.
#ifndef CODI6_USE_SETLEDS
#define CODI6_USE_SETLEDS 1
#endif

static uint8_t fxDirty[MAX_CHANNELS];   // canal à réémettre même éteint

// Tranches courantes (offset de chaque canal dans le tampon partagé).
static uint16_t slices[MAX_CHANNELS];

void refreshSlices() {
  stateComputeOffsets(slices);
}

// Réassigne pointeur + longueur de chaque contrôleur (changement de
// longueur à chaud). Sans setLeds, on ne touche à rien : les contrôleurs
// gardent la tranche enregistrée au démarrage.
void syncControllers() {
  refreshSlices();
#if CODI6_USE_SETLEDS
  for (uint8_t c = 0; c < MAX_CHANNELS; c++) {
    FastLED[c].setLeds(leds + slices[c], (int)channels[c].leds);
  }
#endif
}

void showChannel(uint8_t c) {
  const uint8_t n = channels[c].leds;
  if (n == 0) {
    return;
  }
#if CODI6_USE_GLOBAL_SHOW
  (void)c;
  FastLED.show();
#else
  // 3e argument obligatoire en FastLED 3.3.x : échelle matérielle (255 =
  // neutre — la luminosité du canal est déjà appliquée dans leds[]).
  FastLED[c].show(leds + slices[c], (int)n, (uint8_t)255);
#endif
}

// Rend et pousse les canaux utiles.
void renderAndShow() {
  refreshSlices();
  for (uint8_t c = 0; c < MAX_CHANNELS; c++) {
    const uint8_t n = channels[c].leds;
    if (n == 0) {
      continue;
    }
    const bool animated = (channels[c].anim != ANIM_OFF);
    if (!animated && !fxDirty[c]) {
      continue;  // éteint et déjà poussé : rien à réémettre
    }
    effectRender(c, leds + slices[c], slices[c], n);
    showChannel(c);
    fxDirty[c] = 0;
  }
}

// ── Buffer de ligne (96 o : 95 caractères + le zéro terminal) ──────
#define CODI6_LINE_BUF 96
static char lineBuf[CODI6_LINE_BUF];
static uint8_t lineLen = 0;
static bool lineOverlong = false;
static uint32_t lastFrame = 0;

// ── Fenêtre de silence exigée avant un rendu ───────────────────────
// FastLED 3.3.3 sur AVR coupe les interruptions pendant TOUT le bit-bang
// d'une bande (platforms/avr/clockless_trinket.h : cli() … sei(),
// FASTLED_ALLOW_INTERRUPTS vaut 0 par défaut) : ~30 µs par LED, soit
// 0,54 ms pour les 18 LED d'un canal et ~2,2 ms pour les 4 canaux câblés.
// Or l'ATmega328P n'a qu'un tampon RX de 2 octets et, à 115200 bauds, il
// arrive un octet toutes les 87 µs : tout octet reçu pendant un `show()`
// est PERDU. La ligne en cours devient par exemple « CH 2 RIGHT 41 » et le
// parseur répond ERR UNKNOWN_CMD à une commande parfaitement valide
// (symptôme relevé sur le boîtier : `CH 2 BRIGHT 41 → ERR UNKNOWN_CMD`).
//
// Règle : on ne lance un rendu que si le lien est SILENCIEUX depuis au
// moins CODI6_QUIET_MS. Une rafale de commandes (une ligne toutes les
// ~1 ms) ne coïncide donc jamais avec un show(). Ce n'est pas une preuve
// contre la trame qui commence PILE au début d'un rendu : c'est le rôle de
// la reprise unique côté daemon (ballistix/codi6.py:_run_commands).
#define CODI6_QUIET_MS 5
static uint32_t lastSerialAt = 0;

// ── Utilitaires d'analyse ──────────────────────────────────────────

// Majuscules en place (le protocole est insensible à la casse).
void toUpperInPlace(char *s) {
  while (*s) {
    if (*s >= 'a' && *s <= 'z') {
      *s = (char)(*s - 32);
    }
    s++;
  }
}

// Découpe sur les espaces. Retourne le nombre de jetons trouvés.
uint8_t tokenize(char *s, char **toks, uint8_t maxTok) {
  uint8_t n = 0;
  char *p = s;
  while (*p && n < maxTok) {
    while (*p == ' ' || *p == '\t') {
      p++;
    }
    if (!*p) {
      break;
    }
    toks[n++] = p;
    while (*p && *p != ' ' && *p != '\t') {
      p++;
    }
    if (*p) {
      *p = '\0';
      p++;
    }
  }
  return n;
}

// Entier décimal non signé (aucun signe, aucun chiffre non numérique).
bool parseUint(const char *s, uint16_t *out) {
  if (s == NULL || *s == '\0') {
    return false;
  }
  uint16_t v = 0;
  while (*s) {
    if (*s < '0' || *s > '9') {
      return false;
    }
    v = (uint16_t)(v * 10 + (uint8_t)(*s - '0'));
    if (v > 1000) {
      return false;  // aucune valeur du protocole ne dépasse 255
    }
    s++;
  }
  *out = v;
  return true;
}

// "r,g,b" → trois octets. La chaîne est tronquée en place (pas de copie).
bool parseColor(char *s, uint8_t *rgb) {
  uint16_t r, g, b;
  char *c1 = strchr(s, ',');
  if (c1 == NULL) {
    return false;
  }
  *c1 = '\0';
  char *c2 = strchr(c1 + 1, ',');
  if (c2 == NULL) {
    return false;
  }
  *c2 = '\0';
  if (!parseUint(s, &r) || !parseUint(c1 + 1, &g) || !parseUint(c2 + 1, &b)) {
    return false;
  }
  if (r > 255 || g > 255 || b > 255) {
    return false;
  }
  rgb[0] = (uint8_t)r;
  rgb[1] = (uint8_t)g;
  rgb[2] = (uint8_t)b;
  return true;
}

// Mode LEGACY (firmware 1.x) : identifiant numérique 0..5 ou nom
// (OFF/STATIC/RAINBOW/BREATHE/CHASE/FIRE), en majuscules.
bool parseMode(const char *s, uint8_t *out) {
  uint16_t v;
  if (parseUint(s, &v)) {
    if (v <= 5) {
      *out = (uint8_t)v;
      return true;
    }
    return false;
  }
  if (strcmp(s, "OFF") == 0)     { *out = 0; return true; }
  if (strcmp(s, "STATIC") == 0)  { *out = 1; return true; }
  if (strcmp(s, "RAINBOW") == 0) { *out = 2; return true; }
  if (strcmp(s, "BREATHE") == 0) { *out = 3; return true; }
  if (strcmp(s, "CHASE") == 0)   { *out = 4; return true; }
  if (strcmp(s, "FIRE") == 0)    { *out = 5; return true; }
  return false;
}

// Animation : identifiant 0..4 ou nom, en majuscules.
bool parseAnim(const char *s, uint8_t *out) {
  uint16_t v;
  if (parseUint(s, &v)) {
    if (v <= ANIM_SCROLL) {
      *out = (uint8_t)v;
      return true;
    }
    return false;
  }
  if (strcmp(s, "OFF") == 0)           { *out = ANIM_OFF;           return true; }
  if (strcmp(s, "STATIC") == 0)        { *out = ANIM_STATIC;        return true; }
  if (strcmp(s, "PULSE") == 0)         { *out = ANIM_PULSE;         return true; }
  if (strcmp(s, "INCANDESCENCE") == 0) { *out = ANIM_INCANDESCENCE; return true; }
  if (strcmp(s, "SCROLL") == 0)        { *out = ANIM_SCROLL;        return true; }
  return false;
}

// Palette : identifiant 0..4 ou nom, en majuscules.
bool parsePalette(const char *s, uint8_t *out) {
  uint16_t v;
  if (parseUint(s, &v)) {
    if (v <= PAL_FEU) {
      *out = (uint8_t)v;
      return true;
    }
    return false;
  }
  if (strcmp(s, "UNI") == 0)       { *out = PAL_UNI;       return true; }
  if (strcmp(s, "DEUX") == 0)      { *out = PAL_DEUX;      return true; }
  if (strcmp(s, "DEGRADE") == 0)   { *out = PAL_DEGRADE;   return true; }
  if (strcmp(s, "ARCENCIEL") == 0) { *out = PAL_ARCENCIEL; return true; }
  if (strcmp(s, "FEU") == 0)       { *out = PAL_FEU;       return true; }
  return false;
}

// Noms pour la réponse STATE (chaînes en flash via F()).
void printAnimName(uint8_t anim) {
  switch (anim) {
    case ANIM_STATIC:        Serial.print(F("static"));        break;
    case ANIM_PULSE:         Serial.print(F("pulse"));         break;
    case ANIM_INCANDESCENCE: Serial.print(F("incandescence")); break;
    case ANIM_SCROLL:        Serial.print(F("scroll"));        break;
    case ANIM_OFF:
    default:                 Serial.print(F("off"));           break;
  }
}

void printPaletteName(uint8_t palette) {
  switch (palette) {
    case PAL_DEUX:      Serial.print(F("deux"));      break;
    case PAL_DEGRADE:   Serial.print(F("degrade"));   break;
    case PAL_ARCENCIEL: Serial.print(F("arcenciel")); break;
    case PAL_FEU:       Serial.print(F("feu"));       break;
    case PAL_UNI:
    default:            Serial.print(F("uni"));       break;
  }
}

void printDirName(uint8_t dir) {
  switch (dir) {
    case DIR_REV:    Serial.print(F("rev"));    break;
    case DIR_BOUNCE: Serial.print(F("bounce")); break;
    case DIR_FWD:
    default:         Serial.print(F("fwd"));    break;
  }
}

// ── Réponses ───────────────────────────────────────────────────────

// STATE v2 :
// STATE 1:18,incandescence,uni,255,80,0,255,0,0,50,60,fwd,30;…;FPS=25
//        id:leds,anim,palette,r,g,b,r2,g2,b2,speed,brightness,dir,depth
//
// Tout ce que le daemon écrit est relisible ici : c'est ce qui permet le
// readback (comparer l'état RÉEL du MCU à l'état désiré).
void emitState() {
  Serial.print(F("STATE "));
  for (uint8_t c = 0; c < MAX_CHANNELS; c++) {
    Serial.print((int)c + 1);
    Serial.print(':');
    Serial.print((int)channels[c].leds);
    Serial.print(',');
    printAnimName(channels[c].anim);
    Serial.print(',');
    printPaletteName(channels[c].palette);
    Serial.print(',');
    Serial.print((int)channels[c].color[0]);
    Serial.print(',');
    Serial.print((int)channels[c].color[1]);
    Serial.print(',');
    Serial.print((int)channels[c].color[2]);
    Serial.print(',');
    Serial.print((int)channels[c].color2[0]);
    Serial.print(',');
    Serial.print((int)channels[c].color2[1]);
    Serial.print(',');
    Serial.print((int)channels[c].color2[2]);
    Serial.print(',');
    Serial.print((int)channels[c].speed);
    Serial.print(',');
    Serial.print((int)channels[c].brightness);
    Serial.print(',');
    printDirName(channels[c].direction);
    Serial.print(',');
    Serial.print((int)channels[c].depth);
    Serial.print(';');
  }
  Serial.print(F("FPS="));
  Serial.println((int)globalFps);
}

// ── Traitement d'une ligne complète ────────────────────────────────
// Répond AVANT de retourner ; aucune allocation ; aucune attente.
void handle_line(char *line) {
  toUpperInPlace(line);

  char *tok[6];
  uint8_t ntok = tokenize(line, tok, 6);
  if (ntok == 0) {
    return;  // ligne vide (séparateurs en trop) : silence
  }

  const char *cmd = tok[0];

  // ── Commandes sans argument ──────────────────────────────────────
  if (strcmp(cmd, "PING") == 0 && ntok == 1) {
    Serial.println(F("PONG 1"));
    return;
  }
  if (strcmp(cmd, "VERSION") == 0 && ntok == 1) {
    Serial.println(F("VERSION " CODI6_FIRMWARE_VERSION));
    return;
  }
  if (strcmp(cmd, "STATE") == 0 && ntok == 1) {
    emitState();
    return;
  }
  if (strcmp(cmd, "APPLY") == 0 && ntok == 1) {
    // « Figer » : idempotent, les réglages sont déjà appliqués en RAM.
    Serial.println(F("OK APPLY"));
    return;
  }
  if (strcmp(cmd, "SAVE") == 0 && ntok == 1) {
    if (stateSaveEeprom()) {
      Serial.println(F("OK SAVE"));
    } else {
      // CRC relu ≠ CRC calculé : écriture EEPROM non confirmée.
      Serial.println(F("ERR BAD_VALUE"));
    }
    return;
  }

  // ── GLOBAL FPS <n> ───────────────────────────────────────────────
  if (strcmp(cmd, "GLOBAL") == 0) {
    uint16_t fps;
    if (ntok == 3 && strcmp(tok[1], "FPS") == 0 && parseUint(tok[2], &fps)
        && fps >= CODI6_FPS_MIN && fps <= CODI6_FPS_MAX) {
      globalFps = (uint8_t)fps;
      Serial.print(F("OK GLOBAL FPS "));
      Serial.println((int)globalFps);
    } else {
      Serial.println(F("ERR BAD_VALUE"));
    }
    return;
  }

  // ── CH <1..MAX_CHANNELS> … ───────────────────────────────────────
  if (strcmp(cmd, "CH") == 0) {
    uint16_t ch;
    if (ntok < 3 || !parseUint(tok[1], &ch)) {
      Serial.println(F("ERR BAD_CH"));
      return;
    }
    if (ch < 1 || ch > MAX_CHANNELS) {
      Serial.println(F("ERR BAD_CH"));
      return;
    }
    const uint8_t c = (uint8_t)(ch - 1);
    const char *field = tok[2];

    if (strcmp(field, "LEDS") == 0) {
      uint16_t v;
      if (ntok != 4 || !parseUint(tok[3], &v) || v > MAX_LEDS_PER_CHANNEL) {
        Serial.println(F("ERR BAD_VALUE"));
        return;
      }
      // QUOTA TOTAL : la somme des canaux ne doit pas dépasser
      // MAX_TOTAL_LEDS. Refus SANS toucher à l'état (aucune corruption).
      if (stateWouldOverflow(c, v)) {
        Serial.println(F("ERR BAD_VALUE"));
        return;
      }
#if !CODI6_USE_SETLEDS
      // Sans setLeds, la longueur enregistrée au boot ne peut pas changer.
      if ((uint8_t)v != channels[c].leds) {
        Serial.println(F("ERR BAD_VALUE"));
        return;
      }
#endif
      channels[c].leds = (uint8_t)v;
      fxDirty[c] = 1;
      syncControllers();   // réassigne pointeur + longueur du contrôleur
      Serial.print(F("OK CH "));
      Serial.print((int)(c + 1));
      Serial.print(F(" LEDS "));
      Serial.println((int)channels[c].leds);
      return;
    }

    if (strcmp(field, "ANIM") == 0) {
      uint8_t a;
      if (ntok != 4 || !parseAnim(tok[3], &a)) {
        Serial.println(F("ERR BAD_VALUE"));
        return;
      }
      channels[c].anim = a;
      fxDirty[c] = 1;
      Serial.print(F("OK CH "));
      Serial.print((int)(c + 1));
      Serial.print(F(" ANIM "));
      Serial.println((int)channels[c].anim);
      return;
    }

    if (strcmp(field, "PALETTE") == 0) {
      uint8_t p;
      if (ntok != 4 || !parsePalette(tok[3], &p)) {
        Serial.println(F("ERR BAD_VALUE"));
        return;
      }
      channels[c].palette = p;
      fxDirty[c] = 1;
      Serial.print(F("OK CH "));
      Serial.print((int)(c + 1));
      Serial.print(F(" PALETTE "));
      Serial.println((int)channels[c].palette);
      return;
    }

    if (strcmp(field, "DEPTH") == 0) {
      uint16_t v;
      if (ntok != 4 || !parseUint(tok[3], &v) || v > 100) {
        Serial.println(F("ERR BAD_VALUE"));
        return;
      }
      channels[c].depth = (uint8_t)v;
      fxDirty[c] = 1;
      Serial.print(F("OK CH "));
      Serial.print((int)(c + 1));
      Serial.print(F(" DEPTH "));
      Serial.println((int)channels[c].depth);
      return;
    }

    // ALIAS LEGACY (firmware 1.x) : `MODE <id|nom>` écrit le couple
    // (anim, palette) selon la table de migration — un daemon plus ancien
    // ou la sonde continuent de fonctionner.
    if (strcmp(field, "MODE") == 0) {
      uint8_t m;
      if (ntok != 4 || !parseMode(tok[3], &m)) {
        Serial.println(F("ERR BAD_VALUE"));
        return;
      }
      uint8_t a, p;
      stateLegacyMode(m, &a, &p);
      channels[c].anim = a;
      channels[c].palette = p;
      fxDirty[c] = 1;
      // La réponse garde la forme 1.x (`OK CH n MODE <id>`) : c'est le
      // contrat des clients legacy.
      Serial.print(F("OK CH "));
      Serial.print((int)(c + 1));
      Serial.print(F(" MODE "));
      Serial.println((int)m);
      return;
    }

    if (strcmp(field, "COLOR") == 0) {
      if (ntok != 4 || !parseColor(tok[3], channels[c].color)) {
        Serial.println(F("ERR BAD_VALUE"));
        return;
      }
      fxDirty[c] = 1;
      Serial.print(F("OK CH "));
      Serial.print((int)(c + 1));
      Serial.println(F(" COLOR"));
      return;
    }

    if (strcmp(field, "COLOR2") == 0) {
      if (ntok != 4 || !parseColor(tok[3], channels[c].color2)) {
        Serial.println(F("ERR BAD_VALUE"));
        return;
      }
      fxDirty[c] = 1;
      Serial.print(F("OK CH "));
      Serial.print((int)(c + 1));
      Serial.println(F(" COLOR2"));
      return;
    }

    if (strcmp(field, "SPEED") == 0) {
      uint16_t v;
      if (ntok != 4 || !parseUint(tok[3], &v) || v > 100) {
        Serial.println(F("ERR BAD_VALUE"));
        return;
      }
      channels[c].speed = (uint8_t)v;
      fxDirty[c] = 1;
      Serial.print(F("OK CH "));
      Serial.print((int)(c + 1));
      Serial.print(F(" SPEED "));
      Serial.println((int)channels[c].speed);
      return;
    }

    if (strcmp(field, "BRIGHT") == 0) {
      uint16_t v;
      if (ntok != 4 || !parseUint(tok[3], &v) || v > 100) {
        Serial.println(F("ERR BAD_VALUE"));
        return;
      }
      channels[c].brightness = (uint8_t)v;
      fxDirty[c] = 1;
      Serial.print(F("OK CH "));
      Serial.print((int)(c + 1));
      Serial.print(F(" BRIGHT "));
      Serial.println((int)channels[c].brightness);
      return;
    }

    if (strcmp(field, "DIR") == 0) {
      if (ntok != 4) {
        Serial.println(F("ERR BAD_VALUE"));
        return;
      }
      if (strcmp(tok[3], "FWD") == 0) {
        channels[c].direction = DIR_FWD;
      } else if (strcmp(tok[3], "REV") == 0) {
        channels[c].direction = DIR_REV;
      } else if (strcmp(tok[3], "BOUNCE") == 0) {
        channels[c].direction = DIR_BOUNCE;
      } else {
        Serial.println(F("ERR BAD_VALUE"));
        return;
      }
      fxDirty[c] = 1;
      Serial.print(F("OK CH "));
      Serial.print((int)(c + 1));
      Serial.print(F(" DIR "));
      printDirName(channels[c].direction);
      Serial.println();
      return;
    }

    Serial.println(F("ERR UNKNOWN_CMD"));
    return;
  }

  Serial.println(F("ERR UNKNOWN_CMD"));
}

// ── Lecture non bloquante du port série ────────────────────────────
void readSerial() {
  while (Serial.available() > 0) {
    int ch = Serial.read();
    if (ch < 0) {
      break;
    }
    // Trace de l'activité du lien : c'est elle qui interdit un show()
    // pendant qu'une ligne est en vol (cf. CODI6_QUIET_MS).
    lastSerialAt = millis();
    if (ch == '\n' || ch == '\r') {
      if (lineOverlong) {
        Serial.println(F("ERR TOO_LONG"));
      } else if (lineLen > 0) {
        lineBuf[lineLen] = '\0';
        handle_line(lineBuf);
      }
      lineLen = 0;
      lineOverlong = false;
      continue;
    }
    if (lineLen < CODI6_LINE_BUF - 1) {
      lineBuf[lineLen++] = (char)ch;
    } else {
      lineOverlong = true;  // on jette jusqu'au prochain '\n'
    }
  }
}

// ── setup ──────────────────────────────────────────────────────────
void setup() {
  Serial.begin(115200);
  // Le daemon cherche ce marqueur pour savoir que le MCU vient de démarrer.
  Serial.println(F("BOOT " CODI6_FIRMWARE_VERSION));

  // État : EEPROM si magie + version + CRC valides, sinon TOUS ÉTEINTS
  // (on n'affiche jamais un effet que l'utilisateur n'a pas demandé), puis
  // les tranches dynamiques sont calculées.
  stateDefaults();
  stateLoadEeprom();
  refreshSlices();

  // 6 contrôleurs WS2812B, un par canal. La PIN est une constante de
  // compilation (paramètre de template) ; l'OFFSET et le COUNT sont des
  // entiers d'EXÉCUTION : `addLeds(leds, offset, count)` = « ce contrôleur
  // pilote les `count` LEDs qui commencent à `leds + offset` ». (Dans le
  // sketch d'origine, (18,36) puis (36,54)… étaient faux : le 2ᵉ argument
  // est un compte, pas un index de fin, et le 3ᵉ l'emporte quand il est
  // non nul.)
  //
  // Un canal à 0 LED est tout de même enregistré (count 0) pour que
  // `FastLED[c]` reste l'index du canal `c` ; `setLeds()` lui donnera sa
  // tranche s'il est activé plus tard.
  FastLED.addLeds<WS2812B, CODI6_PIN_CH1, GRB>(leds, channels[0].leds ? slices[0] : 0, (int)channels[0].leds);
  FastLED.addLeds<WS2812B, CODI6_PIN_CH2, GRB>(leds, channels[1].leds ? slices[1] : 0, (int)channels[1].leds);
  FastLED.addLeds<WS2812B, CODI6_PIN_CH3, GRB>(leds, channels[2].leds ? slices[2] : 0, (int)channels[2].leds);
  FastLED.addLeds<WS2812B, CODI6_PIN_CH4, GRB>(leds, channels[3].leds ? slices[3] : 0, (int)channels[3].leds);
  FastLED.addLeds<WS2812B, CODI6_PIN_CH5, GRB>(leds, channels[4].leds ? slices[4] : 0, (int)channels[4].leds);
  FastLED.addLeds<WS2812B, CODI6_PIN_CH6, GRB>(leds, channels[5].leds ? slices[5] : 0, (int)channels[5].leds);

  // La luminosité est appliquée PAR CANAL dans effects.h : le contrôleur
  // global reste à 255.
  FastLED.setBrightness(255);
  FastLED.clear(true);

  effectsResetAll();
  for (uint8_t c = 0; c < MAX_CHANNELS; c++) {
    fxDirty[c] = 1;
  }
  lastFrame = millis();
  lastSerialAt = millis();
}

// ── loop ───────────────────────────────────────────────────────────
void loop() {
  readSerial();

  // Fiabilité du lien : FastLED coupe les interruptions ~30 µs par LED.
  // À 115200 bauds (87 µs/octet) et avec un tampon RX matériel de
  // 2 octets, tout octet reçu pendant un `show()` est perdu. Deux règles :
  //   1. tant qu'un octet est disponible ou qu'une ligne est en cours
  //      d'accumulation, on saute le rendu ;
  //   2. on exige en plus CODI6_QUIET_MS de silence depuis le dernier
  //      octet reçu — c'est cette seconde règle qui couvre le cas où la
  //      trame arrive PENDANT le rendu (la première ne voit rien venir).
  if (Serial.available() > 0 || lineLen > 0) {
    return;
  }
  if ((uint32_t)(millis() - lastSerialAt) < CODI6_QUIET_MS) {
    return;
  }

  const uint32_t now = millis();
  const uint16_t interval = (uint16_t)(1000UL / (uint32_t)globalFps);
  if ((uint32_t)(now - lastFrame) < interval) {
    return;
  }
  lastFrame = now;
  renderAndShow();
}
