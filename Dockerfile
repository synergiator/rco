# RCO application image only; NOT the isolated candidate verification backend.
# Builds the optional PyO3 ranking extension into the image so `scorer: rust`
# works without a separate wheel install.
FROM rust:1.101.0-slim-bookworm AS rust-toolchain

FROM python:3.12-slim-bookworm AS native-builder
COPY --from=rust-toolchain /usr/local/cargo /usr/local/cargo
COPY --from=rust-toolchain /usr/local/rustup /usr/local/rustup
ENV RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH=/usr/local/cargo/bin:$PATH \
    PYO3_PYTHON=/usr/local/bin/python3.12 \
    PYO3_BUILD_EXTENSION_MODULE=1
RUN apt-get update && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir maturin==1.17.1
WORKDIR /build
COPY native/ranking ./native/ranking
RUN maturin build --locked --release --manifest-path native/ranking/Cargo.toml \
    -i /usr/local/bin/python3.12 --out /wheels

FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .
COPY --from=native-builder /wheels/*.whl /tmp/wheels/
RUN pip install --no-cache-dir /tmp/wheels/*.whl && rm -rf /tmp/wheels

# Reports, state and worktrees are written here; mount it from the host.
RUN mkdir -p /out
ENTRYPOINT ["rco"]
CMD ["--help"]
