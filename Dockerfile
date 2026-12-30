# ── Étage 1 : binaire natif krakenctl (écran LCD Kraken Z) ──────────────
# Remplace le sous-processus liquidctl (ballistix/kraken.py). GPL-3.0-or-later,
# dérivé de liquidctl : voir krakenctl/LICENSE et krakenctl/README.md.
# `rust:1-slim-bookworm` fournit gcc + libc6-dev, nécessaires pour compiler
# libusb-1.0 depuis ses sources embarquées (feature `vendored` de rusb).
FROM rust:1-slim-bookworm AS krakenctl
WORKDIR /src

# 1) Dépendances seules, sur un main.rs factice : la couche est mise en cache
#    tant que Cargo.toml / Cargo.lock ne changent pas.
COPY krakenctl/Cargo.toml krakenctl/Cargo.lock ./
RUN mkdir -p src \
    && echo 'fn main() {}' > src/main.rs \
    && cargo build --release --locked \
    && rm -rf src

# 2) Sources réelles : build + tests unitaires (fonctions pures et fixtures).
COPY krakenctl/src ./src
COPY krakenctl/tests ./tests
# ⚠ Le `touch` n'est PAS cosmétique : `COPY` préserve les mtimes du contexte
# (un checkout git ou une archive produit des dates souvent ANTÉRIEURES à
# l'artefact compilé à l'étape 1). Cargo décide de la fraîcheur en comparant
# ces mtimes au fingerprint de l'étape 1 : il jugeait alors la 2ᵉ compilation
# « fraîche », ne recompilait rien, et `/src/target/release/krakenctl` restait
# le binaire factice `fn main() {}` (muet, code 0, aucune sortie) — l'image
# déployée contenait donc un krakenctl inopérant. On force ici des mtimes
# strictement postérieurs à l'artefact du stub : la recompilation devient
# inconditionnelle, quel que soit l'âge des sources dans le contexte.
RUN find src -name '*.rs' -exec touch {} + \
    && cargo build --release --locked \
    && cargo test --release --locked \
    && ./target/release/krakenctl --self-test > /tmp/krakenctl-selftest.txt 2>&1 \
    && cat /tmp/krakenctl-selftest.txt \
    && grep -q "krakenctl self-test: OK (" /tmp/krakenctl-selftest.txt

# ── Étage 1 bis : firmware CODI6 (Arduino UNO / ATmega328P) ──────────
# Le boîtier CODI6 est un Arduino UNO à CH340 : sans IDE Arduino chez
# l'utilisateur, le firmware est compilé ICI et embarqué dans l'image, puis
# flashé par le daemon via avrdude (POST /api/codi6/firmware/flash).
# Même leçon que pour krakenctl : le code retour du compilateur ne prouve
# rien, d'où le garde-fou BLOQUANT sur la SORTIE (scripts/build_codi6_info.py
# relit « Global variables use N bytes » ≤ 1 600 o et « Sketch uses N bytes »
# ≤ 89 % de 32 256 o ; ligne absente = échec).
FROM debian:bookworm-slim AS codi6-firmware
# Version d'arduino-cli : épinglée (reproductibilité du binaire embarqué).
ARG ARDUINO_CLI_VERSION=1.0.4
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl python3 \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL -o /tmp/arduino-cli.tar.gz \
        "https://downloads.arduino.cc/arduino-cli/arduino-cli_${ARDUINO_CLI_VERSION}_Linux_64bit.tar.gz" \
    && tar -xzf /tmp/arduino-cli.tar.gz -C /usr/local/bin arduino-cli \
    && rm -f /tmp/arduino-cli.tar.gz \
    && arduino-cli version
# Core AVR (contient avr-gcc + l'AVR-libc) et la bibliothèque FastLED 3.3.3
# — dernière version compatible AVR/UNO (les 3.4+ exigent C++11 étendu et
# gonflent la flash au-delà du budget de 89 %).
RUN arduino-cli config init --overwrite \
    && arduino-cli core update-index \
    && arduino-cli core install arduino:avr \
    && arduino-cli lib install "FastLED@3.3.3" \
    && arduino-cli core list \
    && arduino-cli lib list
WORKDIR /src
# Le dossier du sketch doit s'appeler comme le .ino (codi6/codi6.ino).
COPY firmware/codi6 ./firmware/codi6
COPY scripts/build_codi6_info.py ./scripts/build_codi6_info.py
# Compilation + garde-fou bloquant sur la SORTIE (RAM/flash) + génération de
# codi6.info.json (built:true, sha256 du .hex, built_at, tailles réelles).
RUN arduino-cli compile --fqbn arduino:avr:uno --warnings default \
        --output-dir /src/firmware/codi6/build /src/firmware/codi6 \
        > /tmp/codi6-build.log 2>&1 \
    || { cat /tmp/codi6-build.log; echo "❌ compilation du firmware CODI6 échouée"; exit 1; }
RUN cat /tmp/codi6-build.log \
    && python3 scripts/build_codi6_info.py \
        --log /tmp/codi6-build.log \
        --hex /src/firmware/codi6/build/codi6.ino.hex \
        --base /src/firmware/codi6/codi6.info.json \
        --source /src/firmware/codi6/codi6.ino \
        --out /src/codi6.info.json

# ── Étage 2 : image finale ──────────────────────────────────────────────
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
# avrdude : flash du firmware CODI6 depuis l'UI (POST /api/codi6/firmware/flash).
RUN apt-get update && apt-get install -y --no-install-recommends i2c-tools build-essential bash procps libusb-1.0-0 avrdude && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Firmware CODI6 compilé (étage codi6-firmware). Le .hex va à l'emplacement lu
# par ballistix/codi6.py (FIRMWARE_HEX_CANDIDATES = build/codi6.ino.hex) et les
# métadonnées écrasent le "built": false du dépôt.
COPY --from=codi6-firmware /src/firmware/codi6/build/codi6.ino.hex /app/firmware/codi6/build/codi6.ino.hex
COPY --from=codi6-firmware /src/codi6.info.json /app/firmware/codi6/codi6.info.json
# Garde-fou BLOQUANT : les métadonnées doivent décrire un binaire RÉELLEMENT
# compilé (sinon le bouton « Installer le firmware » serait grisé à vie) et
# avrdude doit être présent.
RUN python3 -c "import json, pathlib, sys; d = json.loads(pathlib.Path('/app/firmware/codi6/codi6.info.json').read_text()); hexf = pathlib.Path('/app/firmware/codi6/build/codi6.ino.hex'); ok = bool(d.get('built')) and bool(d.get('sha256')) and bool(d.get('flash_bytes')) and hexf.is_file() and hexf.stat().st_size > 0; print('codi6 firmware:', d.get('version'), '| flash', d.get('flash_bytes'), 'o | RAM', d.get('ram_bytes'), 'o | sha256', str(d.get('sha256'))[:16], '| hex', hexf.stat().st_size if hexf.is_file() else 0, 'o'); sys.exit(0 if ok else 'codi6.info.json non compilé : le flash depuis l UI serait indisponible')" \
    && command -v avrdude
# Binaire natif de l'écran LCD (substitution de liquidctl quand il est présent).
COPY --from=krakenctl /src/target/release/krakenctl /usr/local/bin/krakenctl
# Garde-fou BLOQUANT : `krakenctl --self-test` doit réussir ET imprimer son
# verdict. Un binaire factice (`fn main() {}`) sort en code 0 sans rien écrire :
# le seul code de retour ne prouve donc rien, d'où le `grep` sur la sortie
# (« krakenctl self-test: OK (25/25 vérifications) »).
RUN krakenctl --self-test > /tmp/krakenctl-selftest.txt 2>&1 \
    && cat /tmp/krakenctl-selftest.txt \
    && grep -q "krakenctl self-test: OK (" /tmp/krakenctl-selftest.txt \
    && rm -f /tmp/krakenctl-selftest.txt
RUN mkdir -p /root/.config/ballistix
CMD ["python", "-m", "ballistix.server"]
