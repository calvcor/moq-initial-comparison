"""Rama de publicación de las pruebas de carga (docs/load-testing.md).

Lee la salida UDP 5006 de la fuente maestra, la misma emisión que las otras ramas, y la publica con moq-cli en un relay
externo y configurable: MoQ Transport draft 18 y empaquetado CMAF (un fragmento por objeto). moq-cli solo publica CMAF
desde MP4 fragmentado (`import fmp4 --cmaf`; `import ts` publica siempre legacy), así que el MPEG-TS se pasa antes a
MP4 fragmentado, sin recodificar. El moq-cli de esta rama es otro binario (moq-load, una release fijada con
MOQ_LOAD_CLI_VERSION), de la misma familia que los relays externos: el de la comparación no se toca.

En modo carga solo corre esta rama: los empaquetadores de DASH, MoQ y WebRTC se paran. La fuente maestra es la misma
en los dos modos (el tee siempre emite a 5006; sin nadie escuchando, el núcleo descarta los datagramas).
"""
import json
import logging
import os
import re
import subprocess
from typing import Optional

from pydantic import BaseModel, Field, field_validator

from .source import VIDEO_FILE

logger = logging.getLogger("orchestrator")

# Salida de la fuente maestra que lee esta rama
LOAD_PORT = 5006
# Estado guardado junto a la configuración de la emisión, para que el modo sobreviva a los reinicios del orquestador
LOAD_FILE = os.path.join(os.path.dirname(VIDEO_FILE), "load-config.json")
# Versión de MoQ Transport con la que se conecta el publicador (docs/load-testing.md)
CONNECT_VERSION = "moq-transport-18"
# El moq-cli de esta rama, aparte del de la comparación (`moq`): una release fijada con MOQ_LOAD_CLI_VERSION
# (server/Dockerfile), de la misma familia que los relays externos
LOAD_CLI = "moq-load"

# moqt://host[:puerto][/ruta] (QUIC directo) o https://host[:puerto][/ruta] (WebTransport). Sin puerto se guarda con el
# 443, para que la URL publicada no dependa del puerto por defecto de cada esquema en moq-cli
RELAY_URL_RE = re.compile(r"^(moqt|https)://([A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::(\d{1,5}))?(/[^\s'\"]*)?$")
DEFAULT_RELAY_PORT = 443
# Campos del namespace separados por "/": moq-cli publica el broadcast con ese path, y en MoQ Transport cada campo es
# un elemento de la tupla del namespace
NAMESPACE_RE = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")


class LoadConfig(BaseModel):
    """Relay en el que se publica y namespace de la emisión de carga."""
    relay_url: str = Field("", max_length=300)
    # Con la extensión .hang, moq-cli y @moq/watch saben que el catálogo es el de hang (sin ella, moq-cli lo avisa)
    namespace: str = Field("testbed/load.hang", min_length=1, max_length=200)

    @field_validator("relay_url")
    @classmethod
    def check_relay_url(cls, value: str) -> str:
        value = value.strip()
        if value:
            match = RELAY_URL_RE.match(value)
            if not match:
                raise ValueError("el relay debe ser una URL https://host[:puerto][/ruta] (WebTransport) o moqt://host[:puerto][/ruta] (QUIC directo)")
            scheme, host, port, path = match.groups()
            if port is None:
                port = str(DEFAULT_RELAY_PORT)
            elif not 0 < int(port) < 65536:
                raise ValueError(f"puerto del relay fuera de rango: {port}")
            value = f"{scheme}://{host}:{port}{path or ''}"
        return value

    @field_validator("namespace")
    @classmethod
    def check_namespace(cls, value: str) -> str:
        value = value.strip()
        if not NAMESPACE_RE.match(value):
            raise ValueError("el namespace debe ser campos de letras, números, '.', '_' o '-' separados por '/'")
        return value


class LoadState:
    """Modo carga (active) y su configuración, guardados en LOAD_FILE."""

    def __init__(self):
        self.active = False
        self.config = LoadConfig()
        try:
            with open(LOAD_FILE) as f:
                data = json.load(f)
            self.active = bool(data.get("active"))
            self.config = LoadConfig(**data.get("config", {}))
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning(f"No se pudo leer {LOAD_FILE}: {e}; modo carga desactivado")
            self.active = False

    def save(self):
        tmp = LOAD_FILE + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump({"active": self.active, "config": self.config.model_dump()}, f)
            os.replace(tmp, LOAD_FILE)
        except OSError as e:
            logger.warning(f"No se pudo guardar {LOAD_FILE}: {e}")


state = LoadState()


# Fragmentos de 1 ms: FFmpeg cierra el de cada pista al llegar su siguiente frame, así que cada uno lleva un frame.
# No frag_every_frame: con varias pistas (escalera o audio), el muxer MP4 de FFmpeg repite el tfdt de una pista en cada
# keyframe ("Packet duration: -1500 ... pts has no value") y moq-cli corta la publicación ("fragment decode time ...
# does not advance"). Medido con la escalera de tres calidades: con 1 ms ningún fragmento sale más tarde que con
# frag_every_frame (con este, el de 1080p salía un frame tarde).
FRAG_DURATION_US = 1000


def command(tsgate: str, config: LoadConfig, audio: bool, probe_s: float) -> str:
    """Compuerta -> FFmpeg (MPEG-TS a MP4 fragmentado, sin recodificar) -> moq-cli (`import fmp4 --cmaf`).

    Un fragmento por frame (FRAG_DURATION_US) y un moof por pista (separate_moof): moq-cli publica cada fragmento entero
    como un objeto CMAF, así que cada objeto lleva un frame, como en las otras ramas, y ninguno espera a que acabe su GOP.
    El vídeo conserva la base de tiempos del MPEG-TS (90 kHz). Todas las calidades de la escalera se publican.
    """
    maps = "-map 0:v " + ("-map 0:a:0 " if audio else "")
    remux = (
        f"ffmpeg -hide_banner -loglevel warning -fflags nobuffer -analyzeduration {int(probe_s * 1_000_000)} -i pipe:0 "
        f"{maps}-c copy -video_track_timescale 90000 "
        f"-movflags +empty_moov+default_base_moof+separate_moof -frag_duration {FRAG_DURATION_US} -flush_packets 1 -f mp4 pipe:1"
    )
    publisher = (
        f"{LOAD_CLI} --connect '{config.relay_url}' --connect-version {CONNECT_VERSION} "
        f"--broadcast '{config.namespace}' import fmp4 --cmaf"
    )
    # Cada etapa anota en el log su código de salida al terminar (a stderr: stdout es el flujo), para saber cuál cae
    # primero cuando el supervisor relanza la rama
    def stage(label: str, cmd: str) -> str:
        return f'{{ {cmd}; rc=$?; echo "[rama de carga] {label} terminó con código $rc" >&2; exit $rc; }}'
    return " | ".join([stage("compuerta", f"python3 -u {tsgate} {LOAD_PORT} load"), stage("FFmpeg", remux),
                       stage("moq-cli", publisher)])


def cli_env() -> dict:
    """Entorno de moq-cli sin las variables MOQ_* del orquestador: el de main se niega a arrancar con las que no lee."""
    return {k: v for k, v in os.environ.items() if not k.startswith("MOQ_")}


_cmaf_support: Optional[bool] = None


def cmaf_supported() -> bool:
    """Si la imagen tiene el moq-cli de la rama de carga (moq-load) y este tiene `import fmp4 --cmaf`."""
    global _cmaf_support
    if _cmaf_support is None:
        try:
            out = subprocess.run([LOAD_CLI, "import", "fmp4", "--help"], capture_output=True, text=True, timeout=10, env=cli_env())
            _cmaf_support = "--cmaf" in out.stdout + out.stderr
        except Exception as e:
            logger.warning(f"No se pudo consultar la ayuda de moq-cli: {e}")
            return False
    return _cmaf_support


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def log_tail(path: str, lines: int = 300) -> list[str]:
    """Últimas líneas del log de la rama (compuerta, FFmpeg y moq-cli), para ver por qué no publica."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 131072))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    # moq-cli colorea su log aunque escriba en un fichero: fuera los códigos ANSI
    text = ANSI_RE.sub("", text)
    return [line for line in re.split(r"[\r\n]+", text) if line.strip()][-lines:]
