// Arduino.h — STUB hôte (x86) pour compiler le VRAI firmware CODI6
// (firmware/codi6/codi6.ino + state.h + effects.h) hors AVR.
//
// But : exécuter le PARSEUR et le RENDU réels du firmware dans les tests
// (tests/test_codi6_firmware.py) sans matériel ni avr-gcc. Ce n'est PAS
// un émulateur AVR : seules les primitives utilisées par le sketch sont
// reproduites, avec la sémantique documentée de la librairie Arduino.
#ifndef CODI6_HOST_ARDUINO_H
#define CODI6_HOST_ARDUINO_H

#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <string>

// Sur AVR, F() place la chaîne en flash ; sur l'hôte c'est un no-op.
#ifndef F
#define F(x) (x)
#endif
#ifndef PROGMEM
#define PROGMEM
#endif

static inline uint8_t pgm_read_byte(const void *p) {
  return *(const uint8_t *)p;
}

// Port série minimal : `rx` = octets reçus par le MCU, `tx` = tout ce que
// le firmware a écrit (les tests y lisent les réponses).
class HostSerial {
 public:
  std::string rx;
  std::string tx;

  void begin(long) {}
  int available() { return (int)rx.size(); }

  int read() {
    if (rx.empty()) {
      return -1;
    }
    int c = (unsigned char)rx[0];
    rx.erase(0, 1);
    return c;
  }

  void print(const char *s) { tx += s; }
  void print(char c) { tx += c; }
  void print(int v) { tx += std::to_string(v); }
  void print(unsigned int v) { tx += std::to_string(v); }
  void print(long v) { tx += std::to_string(v); }
  void print(unsigned long v) { tx += std::to_string(v); }
  void println() { tx += "\n"; }
  void println(const char *s) { tx += s; tx += "\n"; }
  void println(char c) { tx += c; tx += "\n"; }
  void println(int v) { tx += std::to_string(v); tx += "\n"; }
  void println(unsigned int v) { tx += std::to_string(v); tx += "\n"; }
  void println(long v) { tx += std::to_string(v); tx += "\n"; }
  void println(unsigned long v) { tx += std::to_string(v); tx += "\n"; }
};

extern HostSerial Serial;

// Base de temps : pilotée par le harnais (déterministe).
unsigned long millis();
void hostSetMillis(unsigned long value);

#endif  // CODI6_HOST_ARDUINO_H
