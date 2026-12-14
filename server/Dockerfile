# Origen del publicador moq-cli. "release" (por defecto): el binario publicado, fijado abajo. "git": compilado
# desde el commit MOQ_CLI_COMMIT, para medir versiones aún no publicadas. Docker solo construye la etapa que se
# elige, así que con "release" no se compila nada. Se pasa desde docker-compose.yml (variables del .env).
ARG MOQ_CLI_FROM=release

# Herramienta vmaf de Netflix, compilada aparte: Debian no la empaqueta y el FFmpeg de Debian no trae
# libvmaf. Así el FFmpeg que codifica la fuente no cambia. Solo se usa para la QoE (qoe.py), con la
# emisión parada. v3.0.0; el modelo vmaf_v0.6.1 va dentro del binario.
FROM python:3.12-slim AS vmaf
ARG VMAF_VERSION=3.0.0
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential meson ninja-build nasm xxd curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL "https://github.com/Netflix/vmaf/archive/refs/tags/v${VMAF_VERSION}.tar.gz" | tar -xz -C /tmp && \
    cd /tmp/vmaf-${VMAF_VERSION}/libvmaf && \
    meson setup build --buildtype=release --default-library=static -Denable_tests=false -Denable_docs=false && \
    ninja -C build && \
    install -m 755 build/tools/vmaf /usr/local/bin/vmaf

FROM python:3.12-slim AS moqcli-release
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
# Descargar e instalar el binario dinámico oficial de moq-cli para Linux (soporta amd64 y arm64). La versión se
# puede cambiar con MOQ_CLI_VERSION en el .env, para probar otra publicada sin tocar este fichero.
# 0.14.7. Con un espectador, una calidad: entrada del publicador sin esperas (máx.
# 37 ms) y MoQ sin congelados; tres calidades: sin retraso acumulado, con picos de hasta 2 s como con 0.14.3.
# Versiones descartadas: con 0.14.4 el publicador lee su entrada más despacio que el ritmo de la fuente y
# acumula retraso sin parar (16-18 s de espera al minuto y medio). Con 0.14.5 aguanta
# sin espectadores, pero con uno se queda atrás (tres calidades: 3 s de espera mediana y MoQ
# a 2 s de latencia; con una calidad, 49 congelados en 85 s frente a 13 con 0.14.3).
ARG MOQ_CLI_VERSION=latest
RUN set -e; \
    VER="${MOQ_CLI_VERSION}"; \
    if [ "$VER" = "latest" ] || [ -z "$VER" ]; then \
        VER=$(python3 -c 'import json, re, urllib.request; \
            data = json.load(urllib.request.urlopen("https://api.github.com/repos/moq-dev/moq/releases?per_page=100")); \
            rx = re.compile(r"^moq-cli-v(\d+)\.(\d+)\.(\d+)$"); \
            vers = [(tuple(map(int, m.groups())), f"{m.group(1)}.{m.group(2)}.{m.group(3)}") \
                    for r in data if not r.get("prerelease") and (m := rx.match(r["tag_name"]))]; \
            print(max(vers)[1])'); \
    fi; \
    ARCH=$(uname -m); \
    if [ "$ARCH" = "aarch64" ]; then TRIPLE=aarch64-unknown-linux-gnu; else TRIPLE=x86_64-unknown-linux-gnu; fi; \
    URL="https://github.com/moq-dev/moq/releases/download/moq-cli-v${VER}/moq-cli-v${VER}-${TRIPLE}.tar.gz"; \
    echo "Descargando moq-cli oficial ${VER} desde $URL..."; \
    curl -fsSL "$URL" -o /tmp/moq.tar.gz; \
    tar -xzf /tmp/moq.tar.gz -C /tmp; \
    mv /tmp/moq-cli-*/bin/moq /usr/local/bin/moq; \
    chmod +x /usr/local/bin/moq; \
    rm -rf /tmp/moq*; \
    mkdir -p /usr/local/share && : > /usr/local/share/moq-cli-build

# moq-cli compilado desde un commit, con MOQ_CLI_FROM=git. Perfil release con LTO thin: el LTO completo del
# proyecto no cabe en una máquina virtual de Docker con 7,7 GB de memoria. Solo el transporte
# QUIC, que es el que usa el testbed hacia el relay; las demás funcionalidades por defecto (WebRTC, almacenes
# en la nube, NVIDIA...) no se usan. En commits posteriores (p. ej. c19c723) el transporte QUIC no es una
# feature, sino que va siempre: con MOQ_CLI_FEATURES=auto se pide la feature quic solo si el commit la define.
# Las cachés de Cargo persisten entre construcciones: cambiar de commit reutiliza las dependencias compiladas.
# El binario se identifica como git@<commit> en el panel de versiones y en el CSV (ver versions.py).
FROM rust:1.98.1-bookworm AS moqcli-git
ARG MOQ_CLI_COMMIT=bc64b9c52561209322dcb8dec9992bf867f499f7
ARG MOQ_CLI_FEATURES=auto
RUN apt-get update && apt-get install -y --no-install-recommends cmake clang \
    && rm -rf /var/lib/apt/lists/*
RUN mkdir /src && curl -fsSL "https://codeload.github.com/moq-dev/moq/tar.gz/${MOQ_CLI_COMMIT}" | tar -xz -C /src --strip-components=1
RUN --mount=type=cache,target=/usr/local/cargo/registry --mount=type=cache,target=/target \
    cd /src && features="${MOQ_CLI_FEATURES}" && \
    if [ "$features" = auto ]; then features=$(grep -qE '^quic *=' rs/moq-cli/Cargo.toml && echo quic || true); fi && \
    CARGO_TARGET_DIR=/target CARGO_PROFILE_RELEASE_LTO=thin CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16 \
    cargo build --release --locked -p moq-cli --no-default-features ${features:+--features "$features"} && \
    install -m 755 /target/release/moq /usr/local/bin/moq && \
    mkdir -p /usr/local/share && printf 'git@%.7s' "${MOQ_CLI_COMMIT}" > /usr/local/share/moq-cli-build

FROM moqcli-${MOQ_CLI_FROM} AS moqcli

# moq-cli de la rama de carga (docs/load-testing.md), aparte del publicador de la comparación: un binario publicado,
# fijado por versión (MOQ_LOAD_CLI_VERSION en el .env), instalado como moq-load. Va de la mano de la versión de los
# relays externos: moq-cli marca el tiempo de cada objeto con una extensión propia de moq-dev que cambia entre
# versiones, y con un relay de otra (p. ej. moq-cli c19c723 frente a moq-relay 0.22.0) los objetos CMAF llegan al
# reproductor con timestamp 0. Necesita `import fmp4 --cmaf`. Cambiarlo no toca la comparación.
FROM python:3.12-slim AS moqcli-load
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ARG MOQ_LOAD_CLI_VERSION=0.22.3
RUN set -e; \
    VER="${MOQ_LOAD_CLI_VERSION}"; \
    case "$(uname -m)" in aarch64) TRIPLE=aarch64-unknown-linux-gnu ;; *) TRIPLE=x86_64-unknown-linux-gnu ;; esac; \
    URL="https://github.com/moq-dev/moq/releases/download/moq-cli-v${VER}/moq-cli-v${VER}-${TRIPLE}.tar.gz"; \
    echo "Descargando moq-cli ${VER} para la rama de carga desde $URL..."; \
    curl -fsSL "$URL" -o /tmp/moq.tar.gz; \
    tar -xzf /tmp/moq.tar.gz -C /tmp; \
    install -m 755 /tmp/moq-cli-*/bin/moq /usr/local/bin/moq-load; \
    rm -rf /tmp/moq*; \
    mkdir -p /usr/local/share && printf '%s' "${VER}" > /usr/local/share/moq-load-cli-build

# Generador de carga (loadgen/ en la raíz del repositorio, contexto adicional `loadgen` en docker-compose.yml). Lo sirve el
# orquestador a los agentes generadores (docs/load-testing.md), que corren en otras máquinas: estático con musl, para
# que funcione en cualquier distribución sin depender de su glibc, y sin símbolos (se descarga). La arquitectura es la
# del servidor
FROM rust:1.98.1-bookworm AS loadgen
RUN apt-get update && apt-get install -y --no-install-recommends musl-tools \
    && rm -rf /var/lib/apt/lists/*
COPY --from=loadgen-src . /src
# Las fuentes se tocan antes: con el target en caché, cargo no ve que han cambiado (COPY no les da una fecha nueva)
RUN --mount=type=cache,target=/usr/local/cargo/registry --mount=type=cache,target=/target-loadgen \
    set -e; TRIPLE="$(uname -m)-unknown-linux-musl"; rustup target add "$TRIPLE"; \
    cd /src && find src -type f -exec touch {} + && CARGO_TARGET_DIR=/target-loadgen CARGO_PROFILE_RELEASE_DEBUG=0 CARGO_PROFILE_RELEASE_STRIP=true cargo build --release --locked --target "$TRIPLE" && \
    install -m 755 "/target-loadgen/$TRIPLE/release/moq-loadgen" /usr/local/bin/moq-loadgen && \
    mkdir -p /usr/local/share && grep -m1 '^version' Cargo.toml | cut -d'"' -f2 > /usr/local/share/moq-loadgen-build

FROM python:3.12-slim

# Instalar FFmpeg, fuentes tipográficas para drawtext, openssl, ca-certificates y tar
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    fonts-dejavu-core \
    openssl \
    curl \
    ca-certificates \
    tar \
    gzip \
    && rm -rf /var/lib/apt/lists/*

# moq-cli: el publicador de MoQ, de una de las dos etapas de arriba según MOQ_CLI_FROM
COPY --from=moqcli /usr/local/bin/moq /usr/local/bin/moq
COPY --from=moqcli /usr/local/share/moq-cli-build /usr/local/share/moq-cli-build
# moq-load: el moq-cli de la rama de carga, de la etapa moqcli-load
COPY --from=moqcli-load /usr/local/bin/moq-load /usr/local/bin/moq-load
COPY --from=moqcli-load /usr/local/share/moq-load-cli-build /usr/local/share/moq-load-cli-build

COPY --from=vmaf /usr/local/bin/vmaf /usr/local/bin/vmaf
COPY --from=loadgen /usr/local/bin/moq-loadgen /usr/local/bin/moq-loadgen
COPY --from=loadgen /usr/local/share/moq-loadgen-build /usr/local/share/moq-loadgen-build

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
