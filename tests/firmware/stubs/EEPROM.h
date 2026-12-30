// EEPROM.h — STUB hôte : EEPROM AVR simulée par un tableau de 1024 o.
// `update()` n'écrit que si la valeur diffère (comme la librairie AVR).
#ifndef CODI6_HOST_EEPROM_H
#define CODI6_HOST_EEPROM_H

#include <stdint.h>

class HostEeprom {
 public:
  static const int SIZE = 1024;
  uint8_t cell[SIZE];
  unsigned long writes;

  HostEeprom() : writes(0) {
    for (int i = 0; i < SIZE; i++) {
      cell[i] = 0xFF;
    }
  }

  uint8_t read(int address) {
    if (address < 0 || address >= SIZE) {
      return 0xFF;
    }
    return cell[address];
  }

  void update(int address, uint8_t value) {
    if (address < 0 || address >= SIZE) {
      return;
    }
    if (cell[address] != value) {
      cell[address] = value;
      writes++;
    }
  }

  void write(int address, uint8_t value) {
    if (address < 0 || address >= SIZE) {
      return;
    }
    cell[address] = value;
    writes++;
  }
};

extern HostEeprom EEPROM;

#endif  // CODI6_HOST_EEPROM_H
