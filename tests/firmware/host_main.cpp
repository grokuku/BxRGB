// host_main.cpp — harnais HÔTE du firmware CODI6.
//
// Compile le VRAI sketch (firmware/codi6/codi6.ino, qui inclut state.h et
// effects.h) contre les stubs tests/firmware/stubs/*.h, et l'expose en
// ligne de commande :
//
//   codi6host --parse        lignes de commande sur stdin → réponses réelles
//                            (chemin complet readSerial() → handle_line())
//   codi6host --render ...   rend N trames d'un canal et écrit les niveaux
//                            par trame (mesure RÉELLE des périodes d'effet)
//   codi6host --eeprom       aller-retour EEPROM (stateSaveEeprom/Load)
//
// Build (une seule UT) :
//   g++ -std=c++11 -I tests/firmware/stubs tests/firmware/host_main.cpp

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <string>

#include "Arduino.h"
#include "FastLED.h"
#include "EEPROM.h"

HostSerial Serial;
HostEeprom EEPROM;
CFastLED FastLED;

static unsigned long g_millis = 0;

unsigned long millis() { return g_millis; }
void hostSetMillis(unsigned long value) { g_millis = value; }

// Le sketch réel : les .ino sont du C++ (prototypes déjà ordonnés ici).
#include "../../../firmware/codi6/codi6.ino"

// ── Mode --parse : le parseur réel, ligne par ligne ────────────────
static int runParse() {
  char buf[512];
  stateDefaults();
  refreshSlices();
  while (fgets(buf, (int)sizeof(buf), stdin)) {
    size_t len = strlen(buf);
    while (len && (buf[len - 1] == '\n' || buf[len - 1] == '\r')) {
      buf[--len] = '\0';
    }
    if (len == 0) {
      continue;
    }
    Serial.tx.clear();
    // Chemin RÉEL : les octets arrivent par le port série.
    Serial.rx = std::string(buf) + "\n";
    readSerial();
    std::string reply = Serial.tx;
    while (!reply.empty() && (reply[reply.size() - 1] == '\n'
                              || reply[reply.size() - 1] == '\r')) {
      reply.erase(reply.size() - 1);
    }
    printf("%s\t%s\n", buf, reply.c_str());
  }
  return 0;
}

// ── Mode --render : rendu réel d'un canal, trame par trame ─────────
static int runRender(int argc, char **argv) {
  uint8_t channel = 1;        // 1..MAX_CHANNELS (numéro du protocole)
  uint8_t anim = ANIM_INCANDESCENCE;
  uint8_t palette = PAL_FEU;
  uint8_t speed = 50;
  uint8_t depth = 30;
  uint8_t bright = 60;
  uint8_t leds = 18;
  uint8_t fps = 25;
  int frames = 125;
  std::string ledsOut = "0,1,2";

  for (int i = 1; i < argc; i++) {
    const char *a = argv[i];
    const char *v = (i + 1 < argc) ? argv[i + 1] : "";
    if (strcmp(a, "--channel") == 0)        { channel = (uint8_t)atoi(v); i++; }
    else if (strcmp(a, "--anim") == 0)      { anim = (uint8_t)atoi(v); i++; }
    else if (strcmp(a, "--palette") == 0)   { palette = (uint8_t)atoi(v); i++; }
    else if (strcmp(a, "--speed") == 0)     { speed = (uint8_t)atoi(v); i++; }
    else if (strcmp(a, "--depth") == 0)     { depth = (uint8_t)atoi(v); i++; }
    else if (strcmp(a, "--bright") == 0)    { bright = (uint8_t)atoi(v); i++; }
    else if (strcmp(a, "--leds") == 0)      { leds = (uint8_t)atoi(v); i++; }
    else if (strcmp(a, "--fps") == 0)       { fps = (uint8_t)atoi(v); i++; }
    else if (strcmp(a, "--frames") == 0)    { frames = atoi(v); i++; }
    else if (strcmp(a, "--leds-out") == 0)  { ledsOut = v; i++; }
  }

  if (channel < 1) channel = 1;
  if (channel > MAX_CHANNELS) channel = MAX_CHANNELS;
  if (leds > MAX_LEDS_PER_CHANNEL) leds = MAX_LEDS_PER_CHANNEL;
  if (fps < 1) fps = 1;
  if (fps > 60) fps = 60;

  // Index des LEDs à rapporter.
  int watch[64];
  int nWatch = 0;
  {
    size_t pos = 0;
    while (pos < ledsOut.size() && nWatch < 64) {
      size_t comma = ledsOut.find(',', pos);
      std::string tok = ledsOut.substr(
          pos, (comma == std::string::npos) ? std::string::npos : comma - pos);
      int idx = atoi(tok.c_str());
      if (idx >= 0 && idx < (int)leds) {
        watch[nWatch++] = idx;
      }
      if (comma == std::string::npos) break;
      pos = comma + 1;
    }
  }

  const uint8_t c = (uint8_t)(channel - 1);
  stateDefaults();
  channels[c].leds = leds;
  channels[c].anim = anim;
  channels[c].palette = palette;
  channels[c].speed = speed;
  channels[c].depth = depth;
  channels[c].brightness = bright;
  refreshSlices();
  effectsResetAll();

  CRGB out[MAX_LEDS_PER_CHANNEL];
  for (int f = 0; f < frames; f++) {
    effectRender(c, out, 0, leds);
    printf("%d", f);
    for (int w = 0; w < nWatch; w++) {
      const CRGB &px = out[watch[w]];
      uint8_t level = px.r;
      if (px.g > level) level = px.g;
      if (px.b > level) level = px.b;
      printf(" %d", (int)level);
    }
    printf("\n");
  }
  (void)fps;
  return 0;
}

// ── Mode --eeprom : persistance réelle (state.h) ───────────────────
static int runEeprom() {
  stateDefaults();
  channels[1].anim = ANIM_INCANDESCENCE;
  channels[1].brightness = 41;
  channels[1].depth = 12;
  channels[1].palette = PAL_FEU;
  channels[1].speed = 50;
  globalFps = 30;
  const bool saved = stateSaveEeprom();

  stateDefaults();
  const bool loaded = stateLoadEeprom();
  printf("saved=%d loaded=%d anim=%d bright=%d depth=%d palette=%d speed=%d fps=%d\n",
         (int)saved, (int)loaded, (int)channels[1].anim,
         (int)channels[1].brightness, (int)channels[1].depth,
         (int)channels[1].palette, (int)channels[1].speed, (int)globalFps);
  return 0;
}

int main(int argc, char **argv) {
  if (argc > 1 && strcmp(argv[1], "--parse") == 0) {
    return runParse();
  }
  if (argc > 1 && strcmp(argv[1], "--render") == 0) {
    return runRender(argc - 1, argv + 1);
  }
  if (argc > 1 && strcmp(argv[1], "--eeprom") == 0) {
    return runEeprom();
  }
  fprintf(stderr,
          "usage: codi6host --parse | --render [--anim N --palette N "
          "--speed N --depth N --bright N --leds N --frames N "
          "--leds-out 0,1,2] | --eeprom\n");
  return 2;
}
