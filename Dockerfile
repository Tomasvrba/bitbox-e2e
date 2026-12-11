# syntax=docker/dockerfile:1
# Runner image for bitbox-e2e: every native tool a twin starts, prebuilt and pinned, so CI and
# local runs use the same versions. Published to GHCR as bitbox-e2e:<version>; the checkout is
# mounted at run time. The simulator cache lives on the host: mount it at /cache/bitbox-e2e.
FROM ghcr.io/astral-sh/uv:0.9.17 AS uv
# Same image and tag as bitbox-wallet-app/scripts/run_regtest.sh.
FROM benma2/electrs:v0.10.10 AS electrs

FROM ubuntu:24.04
ARG GO_VERSION=1.26.10
ARG GO_SHA256=ccfe7ae822d2c2f41f4fe7c956199967a4dac22d0ee0d2b2bfdb440aab3b20c5
ARG FOUNDRY_VERSION=1.10.1
ARG FOUNDRY_SHA256=577ba5548f74748c7e75bd324a98084b8812b1a34001b5c9527c832975ad06bc
ARG BITCOIN_VERSION=28.1
ARG BITCOIN_SHA256=07f77afd326639145b9ba9562912b2ad2ccec47b8a305bd075b4f4cb127b7ed7
ENV DEBIAN_FRONTEND=noninteractive \
    RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo CARGO_TARGET_DIR=/opt/cargo-target \
    PATH=/opt/venv/bin:/usr/local/cargo/bin:/usr/local/go/bin:$PATH \
    LIBCLANG_PATH=/usr/lib/llvm-22/lib \
    UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    BITBOX_E2E_CACHE=/cache/bitbox-e2e
SHELL ["/bin/bash", "-euo", "pipefail", "-c"]

# LLVM 22 (bindgen for the firmware) and Node 26 (bitbox-wallet-app's engines) from their own
# signed apt repos; the rest from Ubuntu. The libGL/X libraries are what simulator-graphical dlopens.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
    && curl -fsSL https://apt.llvm.org/llvm-snapshot.gpg.key | gpg --dearmor -o /usr/share/keyrings/llvm.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/llvm.gpg] https://apt.llvm.org/noble/ llvm-toolchain-noble-22 main" \
       > /etc/apt/sources.list.d/llvm.list \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /usr/share/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/nodesource.gpg] https://deb.nodesource.com/node_26.x nodistro main" \
       > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update && apt-get install -y --no-install-recommends \
       clang-22 libclang-22-dev nodejs python3 build-essential cmake pkg-config git unzip xz-utils \
       libcmocka-dev protobuf-compiler xvfb iproute2 util-linux shellcheck libssl-dev \
       libfreetype6-dev libicu-dev libusb-1.0-0-dev libudev-dev libhidapi-dev \
       libegl1 libgl1 libgl1-mesa-dri libx11-xcb1 libxcursor1 libxi6 libxrender1 libxkbcommon-x11-0 \
    && rm -rf /var/lib/apt/lists/*

# Go as bitbox-wallet-app/go.mod asks; Rust stable for the driver (the firmware pins its own).
RUN curl -fsSL -o /tmp/go.tgz "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" \
    && echo "${GO_SHA256}  /tmp/go.tgz" | sha256sum -c - && tar -xzf /tmp/go.tgz -C /usr/local && rm /tmp/go.tgz \
    && curl -fsSL https://sh.rustup.rs | sh -s -- -y --no-modify-path --profile minimal \
       --default-toolchain stable -c clippy,rustfmt

# anvil for the EVM twin; bitcoind and electrs for BTC regtest.
RUN curl -fsSL -o /tmp/foundry.tgz \
       "https://github.com/foundry-rs/foundry/releases/download/v${FOUNDRY_VERSION}/foundry_v${FOUNDRY_VERSION}_linux_amd64.tar.gz" \
    && echo "${FOUNDRY_SHA256}  /tmp/foundry.tgz" | sha256sum -c - \
    && tar -xzf /tmp/foundry.tgz -C /usr/local/bin anvil && rm /tmp/foundry.tgz \
    && curl -fsSL -o /tmp/bitcoin.tgz \
       "https://bitcoincore.org/bin/bitcoin-core-${BITCOIN_VERSION}/bitcoin-${BITCOIN_VERSION}-x86_64-linux-gnu.tar.gz" \
    && echo "${BITCOIN_SHA256}  /tmp/bitcoin.tgz" | sha256sum -c - \
    && tar -xzf /tmp/bitcoin.tgz -C /usr/local/bin --strip-components=2 \
       "bitcoin-${BITCOIN_VERSION}/bin/bitcoind" "bitcoin-${BITCOIN_VERSION}/bin/bitcoin-cli" \
    && rm /tmp/bitcoin.tgz
COPY --from=electrs /electrs/electrs /usr/local/bin/electrs
COPY --from=uv /uv /uvx /usr/local/bin/

# The locked Python environment and the Chromium its Playwright version drives, with system deps.
WORKDIR /opt/bitbox-e2e
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project \
    && /opt/venv/bin/playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

# Only the driver's sources: a host driver/target or .venv never enters the build. The shared
# CARGO_TARGET_DIR keeps its compiled deps for later builds against a patched bitbox-api-rs.
COPY driver/Cargo.toml driver/Cargo.lock driver/
COPY driver/src driver/src
RUN cargo build --release --locked --manifest-path driver/Cargo.toml \
    && install -m 0755 "${CARGO_TARGET_DIR}/release/bitbox-e2e-driver" /usr/local/bin/bitbox-e2e-driver \
    && mkdir -p "${BITBOX_E2E_CACHE}"

# Settings.from_env() defaults to a per-user tools dir; in here the tools are system-wide.
ENV ANVIL=/usr/local/bin/anvil

# The checkout is mounted at /work. Installing the project editable from there gives it its
# metadata (bitbox_e2e reads its version from it) without baking in a copy of the sources.
WORKDIR /work
COPY pyproject.toml uv.lock ./
RUN mkdir bitbox_e2e && touch bitbox_e2e/__init__.py \
    && uv sync --frozen --no-cache \
    && rm -rf /work/bitbox_e2e /work/pyproject.toml /work/uv.lock
# /opt/venv is pre-synced; prevent `uv run` from attempting PyPI/venv writes in --network=none runs.
ENV UV_NO_SYNC=1
