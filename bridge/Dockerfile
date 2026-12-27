# Hiro Bridge — Yuki source plugin companion
# Build: docker build -t hiro-bridge:0.1.0 .
FROM python:3.12-slim

ARG HIRO_REF=66683851702b6b3660b2b15ea63a2a1fa48b213a
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/data \
    HIRO_STATE_DIR=/data/hiro-state \
    HIRO_CACHE_DIR=/data/hiro-cache \
    HIRO_BRIDGE_PORT=8765

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Hiro is installed from its upstream repository at a pinned commit.
# It performs the Apple Music account login, key acquisition and local decryption.
RUN pip install --no-cache-dir "git+https://github.com/SyngUp/Hiro.git@${HIRO_REF}"

RUN useradd --uid 10001 --home-dir /data --no-create-home --shell /usr/sbin/nologin bridge \
    && mkdir -p /app /data/hiro-state /data/hiro-cache \
    && chown -R 10001:10001 /data

WORKDIR /app
COPY --chown=10001:10001 bridge.py /app/bridge.py

USER bridge
VOLUME ["/data"]
EXPOSE 8765

# The token must be provided at runtime (HIRO_BRIDGE_TOKEN); bridge.py exits if it is missing.
CMD ["python", "/app/bridge.py"]
