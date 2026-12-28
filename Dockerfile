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
RUN cargo build --release --locked \
    && cargo test --release --locked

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
# Auto-test des fonctions pures : valide le binaire dans l'image finale.
RUN krakenctl --self-test
RUN mkdir -p /root/.config/ballistix
CMD ["python", "-m", "ballistix.server"]
