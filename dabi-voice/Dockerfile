# ---- Stage 1: build Rhubarb Lip Sync ---------------------------------------
# No official ARM64 release binaries exist, so we compile from source.
# This stage is slow on a Pi (~15-30 min) but only runs on first build /
# version bump — Docker caches it afterwards.
FROM debian:bookworm-slim AS rhubarb

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates git cmake g++ make libboost-dev \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 --branch v1.14.0 \
        https://github.com/DanielSWolf/rhubarb-lip-sync.git /src

WORKDIR /src
# Rhubarb sets policy CMP0167 (only known to CMake >= 3.30) to silence a
# FindBoost deprecation warning; bookworm's CMake 3.25 errors on it. The
# behaviour it selects (legacy FindBoost) is 3.25's default, so drop the line.
RUN sed -i '/CMP0167/d' rhubarb/CMakeLists.txt \
    && cmake -B build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build build --target rhubarb -j"$(nproc)"

# The binary lands next to its res/ resource folder somewhere under build/ —
# locate it robustly and collect the whole directory.
RUN mkdir -p /opt/rhubarb \
    && BIN="$(find build -type f -name rhubarb | head -n1)" \
    && cp -r "$(dirname "$BIN")"/. /opt/rhubarb/ \
    && /opt/rhubarb/rhubarb --version

# ---- Stage 2: OpenSAPI4 (Dabi's voice) --------------------------------------
# The SAPI 4 voices rebuilt in Go (https://github.com/phyce/OpenSAPI4): Dabi speaks
# with L&H TruVoice's Adult Male #1 (see shared/opensapi4_engine.py). A release
# archive is the program plus its voice data; the checksums are the release's
# own SHA256SUMS. The voice data is converted from the original L&H files, so
# it's downloaded at build time and never committed.
FROM debian:bookworm-slim AS opensapi4

ARG OPENSAPI4_VERSION=v0.2.0
ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN ARCH="${TARGETARCH:-$(dpkg --print-architecture)}" \
    && case "$ARCH" in \
         arm64) NAME=linux-arm64; SUM=93e19a8f0421b5e79750f13d15031bd10bd44d428ee40f02dcb6c128816d393b ;; \
         amd64) NAME=linux-x64;   SUM=5412d5b5bb4985408f9ba7937aa087a3a40701a3ced7b5c5761786bb6cb9021a ;; \
         *) echo "no OpenSAPI4 build for $ARCH" >&2; exit 1 ;; \
       esac \
    && curl -fsSL -o /tmp/opensapi4.tar.gz \
         "https://github.com/phyce/OpenSAPI4/releases/download/${OPENSAPI4_VERSION}/opensapi4-${OPENSAPI4_VERSION}-${NAME}.tar.gz" \
    && echo "$SUM  /tmp/opensapi4.tar.gz" | sha256sum -c - \
    && mkdir -p /opt/opensapi4 \
    && tar -xzf /tmp/opensapi4.tar.gz -C /opt/opensapi4 --strip-components=1 \
    && /opt/opensapi4/opensapi4 voices | grep -q "Adult Male #1"

# ---- Stage 3: runtime -------------------------------------------------------
FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY --from=rhubarb /opt/rhubarb /opt/rhubarb
ENV RHUBARB_BIN=/opt/rhubarb/rhubarb

COPY dabi-voice/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --from=opensapi4 /opt/opensapi4 /opt/opensapi4
ENV OPENSAPI4_BIN=/opt/opensapi4/opensapi4

COPY shared/ ./shared/
COPY dabi-voice/ .

EXPOSE 8090
CMD ["python", "app.py"]
