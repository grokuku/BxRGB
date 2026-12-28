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

# ── Étage 2 : image finale ──────────────────────────────────────────────
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends i2c-tools build-essential bash procps libusb-1.0-0 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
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
