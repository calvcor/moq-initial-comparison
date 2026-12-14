import json
import math
import os
import re
import shlex
import signal
import subprocess
import threading
import logging
import time
from typing import Literal, Optional
from urllib.parse import urlsplit
import requests
from pydantic import BaseModel, Field, model_validator
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, Response

from . import i18n, inspector, load, moqauth, qoe, source, trace, versions
from .loadagents import Heartbeat as LoadAgentBeat, LoadTarget, agents as load_agents, BINARY as LOADGEN_BINARY
from .relayhost import HostBeat, HostUpload, relay_hosts
from .campaign import WORKER_NAME, campaigns
from . import compare as campaign_compare
from . import analysis as campaign_analysis
from . import campaign_versus
from .origin import origin, router as origin_router
from .source import VIDEO_FILE

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("orchestrator")

app = FastAPI(
    title="MoQ vs LL-DASH Testbed Orchestrator (Docker)",
    description="Control API para gestión de fuentes de vídeo, codificación, DASH y MoQ",
    version="1.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(origin_router)

# Los empaquetadores publican en el origen en memoria de este mismo proceso (ver origin.py)
DASH_PUBLISH_URL = "http://127.0.0.1:8000/media/dash/manifest.mpd"
# Agente del router que emula la red entre el navegador y los servidores finales (ver router/agent.py)
ROUTER_URL = os.getenv("ROUTER_URL", "http://router:9000")
# Marca de "detenido a mano", junto al vídeo para que sobreviva a reinicios del contenedor
STOPPED_MARKER = os.path.join(os.path.dirname(VIDEO_FILE), ".stopped")
# load_pipeline: la rama de las pruebas de carga (load.py). Solo corre en modo carga, y entonces las otras tres no.
# inspect_pipeline: la del inspector de MoQ (inspector.py), igual en modo inspección
PACKAGERS = ("dash_pipeline", "moq_pipeline", "rtc_pipeline", "load_pipeline", "inspect_pipeline")
# Con MediaMTX, la compuerta envía el MPEG-TS por UDP directamente a MediaMTX, sin FFmpeg intermedio.
# MediaMTX fija las pistas de un path UDP la primera vez que lo lee y no las vuelve a leer: con y sin audio
# van a paths distintos, cada uno en su puerto (ver docker-compose.yml).
RTC_UDP_HOST = os.getenv("RTC_UDP_HOST", "mediamtx")
# Servidor de la rama WebRTC. "mediasoup" (por defecto): SFU con simulcast, cada espectador recibe la capa que elige
# mediasoup. "mediamtx": una sola calidad sin adaptación. Para usarlo basta RTC_SERVER=mediamtx en
# el .env y recrear el router y el orquestador (docs/architecture.md): los dos servidores están siempre levantados.
RTC_SERVER = "mediamtx" if os.getenv("RTC_SERVER", "mediasoup").strip().lower() == "mediamtx" else "mediasoup"
SFU_URL = os.getenv("SFU_URL", "http://sfu:8890")
SFU_HOST = urlsplit(SFU_URL).hostname
RTPRELAY = os.path.join(os.path.dirname(__file__), "rtprelay.py")
# Ingesta de mediasoup: un puerto RTP y su RTCP por pista, en este proceso, hacia el relay
RTP_FIRST_PORT = 5020
# Ritmo del pacer de la ingesta (rtc_pacing) respecto al bitrate de cada calidad: el de libwebrtc (kDefaultPaceMultiplier)
RTC_PACING_FACTOR = float(os.getenv("RTC_PACING_FACTOR", "2.5"))
RTP_VIDEO_PAYLOAD, RTP_AUDIO_PAYLOAD = 96, 111
RTP_FIRST_SSRC, RTP_AUDIO_SSRC = 0x11110000, 0x11119999

def rtc_path() -> str:
    """Path de MediaMTX que lleva la emisión de WebRTC con la configuración actual."""
    return "liveudpa" if current_config.stream_audio else "liveudp"
TSGATE = os.path.join(os.path.dirname(__file__), "tsgate.py")
# Reloj que usará dash.js; debe ser el mismo con el que se calcula el availabilityStartTime. Lo sirve el origen
# (origin.py), y la URL es relativa al manifiesto: dash.js la pide por el router, como el vídeo
UTC_TIMING_URL = os.getenv("UTC_TIMING_URL", "/media/dash/utc")

# Nombre DNS de este servidor (docs/deployment.md), al que el navegador pide DASH, MoQ y la señalización de mediasoup,
# todos con el certificado de ese nombre. Vacío en local: el host de la página y, para DASH, HTTP.
SERVER_HOST = os.getenv("SERVER_HOST", "").strip()
# DASH va siempre al router, como MoQ y WebRTC, nunca por nginx-web: con SERVER_HOST, por HTTPS al 8443; sin él, solo
# desde páginas HTTP, por HTTP al 8080. Los dos los reenvía el router a nginx-dash.
DASH_PORT, DASH_HTTP_PORT, MOQ_PORT = 8443, 8080, 4433

# Cámara RTSP como fuente alternativa al bucle. La URL suele llevar usuario y contraseña: solo vive en el
# .env y nunca sale por la API ni al CSV. CAMERA_FPS fuerza la cadencia si la cámara no la anuncia bien.
CAMERA_RTSP_URL = os.getenv("CAMERA_RTSP_URL", "").strip()
CAMERA_FPS = os.getenv("CAMERA_FPS", "").strip()
# Calidad de la referencia que se emite con la cámara para el VMAF (qoe.py). Medido sobre 5 s de Big Buck
# Bunny: qp 10 da 99 Mbit/s y VMAF 98,8 frente a 99,3 de la copia sin pérdidas (qp 0,
# 238 Mbit/s), con PSNR de luma de 51,5 dB.
REFERENCE_QP = 10

def dash_url() -> Optional[str]:
    """URL del manifiesto con SERVER_HOST; sin él, None: la arma el navegador con su host y DASH_HTTP_PORT (web/src/lib/dashUrl.ts)."""
    return f"https://{SERVER_HOST}:{DASH_PORT}/media/dash/manifest.mpd" if SERVER_HOST else None

# MoQ relay URL dentro de la red docker
MOQ_RELAY_URL = os.getenv("MOQ_RELAY_URL", "https://moq-relay:4433/anon")

# Estado de los subprocesos de FFmpeg y sincronización de reloj
processes = {
    "master_source": None,
    "dash_pipeline": None,
    "moq_pipeline": None,
    "rtc_pipeline": None,
    "load_pipeline": None,
    "inspect_pipeline": None,
}
master_start_time: float = time.time()

# Ciclo de vida: las órdenes de la API y el supervisor no deben pisarse. Por ejemplo, si la API pide reiniciar la fuente mientras el supervisor la relanza, se puede quedar un proceso huérfano que emite en paralelo con el nuevo. El supervisor solo actúa si no hay órdenes de la API.
lifecycle = threading.RLock()
# Evita que el supervisor relance la fuente si la API la ha detenido a mano.
desired_running = False
# Identificador de cada emisión. Cambia cada vez que arranca su empaquetador, lo provoque quien lo provoque:
# así cualquier dashboard abierto sabe que debe reconectar ese reproductor.
stream_ids = {"dash": 0, "moq": 0, "rtc": 0, "load": 0, "inspect": 0}
started_at = {"dash": 0.0, "moq": 0.0, "rtc": 0.0, "load": 0.0, "inspect": 0.0}
# Reinicios automáticos hechos por el supervisor (procesos caídos o colgados)
restarts = {"master": 0, "dash": 0, "moq": 0, "rtc": 0, "load": 0, "inspect": 0}
# Ambos empaquetadores leen la fuente a través de tsgate.py, que abre el paso justo en un IDR.
# Así el sondeo inicial de FFmpeg (5 s por defecto) puede acortarse a 1 s.
PROBE_S = 1.0

class Rendition(BaseModel):
    """Una calidad de la escalera: altura en píxeles (16:9) y bitrate de vídeo objetivo."""
    height: int = Field(..., ge=144, le=1080)
    bitrate_kbps: int = Field(..., ge=150, le=20000)

    @property
    def width(self) -> int:
        return round(self.height * 16 / 9 / 2) * 2 # Calcula el ancho 16:9 y lo redondea a par

def default_ladder() -> list[Rendition]:
    return [Rendition(height=1080, bitrate_kbps=4000), Rendition(height=720, bitrate_kbps=2000), Rendition(height=360, bitrate_kbps=700)]

class StreamConfig(BaseModel):
    # Fuente: Big Buck Bunny en bucle ("file"), Tears of Steel en bucle ("tos") o la cámara RTSP de
    # CAMERA_RTSP_URL ("camera"). Los vídeos están en source.VIDEOS.
    source: Literal["file", "tos", "camera"] = "file"
    gop_size: int = 60           # 1 segundo a 60 fps
    # Con un vídeo en bucle, la suya (60 Big Buck Bunny, 24 Tears of Steel). Con la cámara la fija el servidor
    # al arrancar: la de la cámara.
    fps: int = Field(60, ge=1, le=60)
    # Audio en la emisión (Opus 128 kbit/s desde la fuente maestra para las tres ramas). Desactivado por defecto:
    # sin audio los tres flujos van solo con vídeo; con audio, los tres reproductores lo descargan y sincronizan
    # (en WebRTC y MoQ eso sube el búfer objetivo al del audio; docs/architecture.md).
    stream_audio: bool = False
    # Pacer en la ingesta de mediasoup: el relay reparte el RTP de cada calidad a RTC_PACING_FACTOR veces su bitrate,
    # como un publicador WebRTC, en vez de soltar cada frame de golpe. Experimento declarado, desactivado por defecto
    # (docs/architecture.md); las campañas que no lo indican van sin él. Con MediaMTX no hace nada.
    rtc_pacing: bool = False
    seg_duration: float = 2.0    # Segundos por segmento DASH
    # Duración de los fragmentos CMAF de LL-DASH, en segundos. 0 = un frame por fragmento (-frag_type every_frame):
    # 16,7 ms a 60 fps, y lo que dure un frame con la cámara.
    frag_duration: float = Field(0.1, ge=0)
    # Escalera de calidades que se codifica en vivo, de mayor a menor. Una sola entrada = sin adaptación.
    renditions: list[Rendition] = Field(default_factory=default_ladder, min_length=1, max_length=5)

    @model_validator(mode="before")
    @classmethod
    def migrate_audio_field(cls, data):
        # Compatibilidad con configuraciones y planes guardados antes de unificar el selector (rtc_audio -> stream_audio)
        if isinstance(data, dict) and "stream_audio" not in data and "rtc_audio" in data:
            return {**data, "stream_audio": data["rtc_audio"]}
        return data

    @model_validator(mode="after")
    def sort_ladder(self):
        if self.source in source.VIDEOS:
            self.fps = source.VIDEOS[self.source]["fps"]
        # El primer stream es siempre la calidad más alta; no se admiten dos calidades idénticas
        self.renditions = sorted(self.renditions, key=lambda r: (r.height, r.bitrate_kbps), reverse=True)
        if len({(r.height, r.bitrate_kbps) for r in self.renditions}) != len(self.renditions):
            raise ValueError("Hay calidades repetidas en la escalera")
        return self

# Última configuración de la emisión, junto al vídeo para que sobreviva a reinicios del orquestador: al arrancar, la
# emisión sigue con ella y no con la escalera por defecto
CONFIG_FILE = os.path.join(os.path.dirname(VIDEO_FILE), "stream-config.json")

def load_config() -> StreamConfig:
    try:
        with open(CONFIG_FILE) as f:
            return StreamConfig(**json.load(f))
    except FileNotFoundError:
        return StreamConfig()
    except Exception as e:
        logger.warning(f"Configuración guardada no válida ({e}): se usa la de por defecto")
        return StreamConfig()

def save_config(config: StreamConfig):
    tmp = CONFIG_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(config.model_dump(), f)
        os.replace(tmp, CONFIG_FILE)
    except OSError as e:
        logger.warning(f"No se pudo guardar la configuración de la emisión: {e}")

current_config = load_config()

class LinkProfile(BaseModel):
    rate_kbit: Optional[int] = Field(None, ge=100, le=1_000_000)  # None = sin límite
    delay_ms: float = Field(0, ge=0, le=2000)
    jitter_ms: float = Field(0, ge=0, le=500)
    loss_pct: float = Field(0, ge=0, le=50)
    queue_ms: int = Field(300, ge=10, le=5000)  # cola del cuello de botella; solo actúa con rate_kbit. 300 ms, la de RFC 8867
    # Cómo limita el caudal el router; solo actúa con rate_kbit (docs/network-emulation.md). tbf (por defecto): cubo de fichas de un
    # paquete; netem: experimento declarado, netem rate retrasa cada paquete lo que tarda en salir
    shaper: Literal["tbf", "netem"] = "tbf"

class NetworkProfile(BaseModel):
    down: LinkProfile = LinkProfile()  # servidor -> navegador
    up: LinkProfile = LinkProfile()    # navegador -> servidor

class CampaignNetwork(BaseModel):
    """Una condición de red de la campaña: el perfil del router y un nombre para los resultados."""
    label: str = Field(..., min_length=1, max_length=80)
    profile: NetworkProfile

class CampaignTarget(BaseModel):
    """Una latencia objetivo, en el mando de cada reproductor tal como lo entiende su implementación
    (liveDelay de dash.js, delay de @moq/watch, jitterBufferTarget de WebRTC). None: su valor por defecto."""
    label: str = Field(..., min_length=1, max_length=80)
    dash_ms: Optional[int] = Field(None, ge=0, le=10000)
    moq_ms: Optional[int] = Field(None, ge=0, le=10000)
    rtc_ms: Optional[int] = Field(None, ge=0, le=10000)

class PlayerOptions(BaseModel):
    """Ajustes de los reproductores, iguales en todas las pruebas de la campaña. Por defecto, los del dashboard al
    abrirse: reglas ABR de fábrica de dash.js y adaptación y cambio de calidad de @moq/watch. Los otros valores de
    MoQ son los experimentos de docs/adaptation-and-experiments.md: una campaña con ellos es un experimento declarado."""
    dash_abr: Literal["default", "l2a", "l2afix", "lolp"] = "default"  # l2afix: experimento (docs/adaptation-and-experiments.md)
    # liveCatchup.maxDrift de dash.js: desvío a partir del cual salta al directo (0 = nunca)
    dash_max_drift_s: float = Field(1.5, ge=0, le=10)
    # liveCatchup.playbackBufferMin de dash.js (LoL+): 0 = no frenar nunca por búfer; 0,5 s es el de fábrica
    dash_playback_buffer_min_s: float = Field(0, ge=0, le=2)
    moq_abr: Literal["watch", "probe", "probe2"] = "watch"
    # Cambio de calidad hacia abajo (opción switching del parche de web/patches); sin el parche no tiene efecto
    moq_switching: Literal["seamless", "cancel", "priority"] = "seamless"

class CampaignRequest(BaseModel):
    """Plan de una campaña de medida (ver campaign.py)."""
    name: str = Field(..., min_length=1, max_length=120)
    # Texto libre (qué se quiere ver, hipótesis, cambios respecto a otras): se puede cambiar en cualquier estado
    description: str = Field("", max_length=20000)
    streams: list[StreamConfig] = Field(..., min_length=1, max_length=10)
    networks: list[CampaignNetwork] = Field(..., min_length=1, max_length=200)
    # La primera es también la de las pruebas de control
    targets: list[CampaignTarget] = Field(..., min_length=1, max_length=50)
    players: list[Literal["dash", "moq", "rtc"]] = Field(["dash", "moq", "rtc"], min_length=1)
    # together: los reproductores a la vez en cada prueba; each: una prueba por reproductor (control de la
    # interferencia entre ellos en el navegador)
    player_mode: Literal["together", "each"] = "together"
    # None: un solo trabajador monta todos los reproductores (la pestaña o el script sin --name). Si no, el trabajador
    # independiente (por su nombre) que monta cada reproductor; cada uno reproduce uno solo a la vez, así que con
    # player_mode together son distintos, y con each pueden repetirse (docs/campaigns.md, trabajadores independientes)
    workers: Optional[dict[Literal["dash", "moq", "rtc"], str]] = None
    # Pruebas en paralelo (en lugar de workers): los trabajadores independientes que puede usar la campaña. Cada prueba
    # toma uno libre cualquiera, y se ejecutan a la vez las pendientes de la misma emisión, red y objetivo, de
    # protocolos distintos, mientras haya trabajadores libres (docs/campaigns.md, trabajadores independientes)
    worker_pool: Optional[list[str]] = Field(None, max_length=50)
    parallel: bool = False
    # None: la adaptación de cada reproductor; una altura fija la desactiva
    quality: Optional[int] = Field(None, ge=144, le=1080)
    player_options: PlayerOptions = PlayerOptions()
    repetitions: int = Field(3, ge=1, le=50)
    warmup_s: float = Field(30, ge=5, le=600)
    measure_s: float = Field(120, ge=10, le=3600)
    # Una prueba de control (sin restricción de red) cada tantas; 0 = ninguna
    control_every: int = Field(10, ge=0, le=1000)
    max_attempts: int = Field(2, ge=1, le=5)
    # continuous: la fuente sigue emitiendo entre pruebas y cada una ve el tramo del bucle que toque; restart:
    # se reinicia antes de cada prueba y todas ven el vídeo desde el principio (con la cámara no hay contenido
    # que repetir y se emite de continuo)
    content: Literal["continuous", "restart"] = "continuous"
    # Margen tras reiniciar la emisión antes de montar los reproductores
    stream_settle_s: float = Field(15, ge=0, le=120)
    seed: Optional[int] = None

    @model_validator(mode="after")
    def check(self):
        for network in self.networks:
            p = network.profile
            if p.down.jitter_ms > p.down.delay_ms or p.up.jitter_ms > p.up.delay_ms:
                raise ValueError(f"{network.label}: el jitter no puede superar el retardo")
        if len(set(self.players)) != len(self.players):
            raise ValueError("Reproductores repetidos")
        if self.workers is not None:
            missing = [p for p in self.players if not self.workers.get(p)]
            if missing:
                raise ValueError(f"Sin trabajador para: {', '.join(missing)}")
            bad = [w for w in self.workers.values() if not re.fullmatch(WORKER_NAME, w)]
            if bad:
                raise ValueError(f"Nombre de trabajador no válido: {', '.join(bad)}")
            # Solo los de los reproductores de la campaña
            self.workers = {p: w for p, w in self.workers.items() if p in self.players}
            # Un trabajador independiente reproduce un solo protocolo a la vez: a la vez, uno por reproductor; de uno
            # en uno, pueden compartirlo (sus pruebas se hacen una tras otra en él)
            if self.player_mode == "together" and len(set(self.workers.values())) < len(self.workers):
                raise ValueError("Con los reproductores a la vez, cada uno necesita su propio trabajador independiente")
        if self.parallel or self.worker_pool:
            if self.workers is not None:
                raise ValueError("Con pruebas en paralelo, los trabajadores se eligen como grupo (worker_pool), no por reproductor")
            if not self.parallel or not self.worker_pool:
                raise ValueError("Las pruebas en paralelo necesitan el grupo de trabajadores (worker_pool), y al revés")
            bad = [w for w in self.worker_pool if not re.fullmatch(WORKER_NAME, w)]
            if bad:
                raise ValueError(f"Nombre de trabajador no válido: {', '.join(bad)}")
            self.worker_pool = sorted(set(self.worker_pool))
            # El router tiene 8 plazas por cola para clientes con red propia (router/agent.py, MAX_CLIENTS)
            if len(self.worker_pool) > 8:
                raise ValueError("Con pruebas en paralelo, como mucho 8 trabajadores en el grupo (plazas del router)")
            # A la vez, cada prueba lleva todos los reproductores: uno por trabajador
            if self.player_mode == "together" and len(self.worker_pool) < len(self.players):
                raise ValueError("Con los reproductores a la vez hacen falta al menos tantos trabajadores como reproductores")
        return self

def campaign_guard():
    """Con una campaña en marcha, la emisión y la red las lleva ella: los cambios a mano la falsearían."""
    running = campaigns.running()
    if running and running["state"] == "running":
        raise HTTPException(status_code=409, detail=f"Hay una campaña en marcha ({running['name']}): ponla en pausa antes")

def load_guard():
    """En modo carga (docs/load-testing.md) solo corre la rama de carga, y en modo inspección solo la del inspector: lo
    que arrancaría las otras ramas se rechaza."""
    if load.state.active:
        raise HTTPException(status_code=409, detail="La emisión está en modo carga (página Campañas de carga): detén la fuente de carga antes")
    inspect_guard()

def inspect_guard():
    """En modo inspección (inspector.py) solo corre la rama del inspector."""
    if inspector.state.active:
        raise HTTPException(status_code=409, detail=i18n.INSPECT["inspect_active"])

def router_clients(clients: dict) -> None:
    """Perfiles propios por cliente en el router ({IP: perfil}; {} los quita): pruebas en paralelo de una campaña."""
    for profile in clients.values():
        if any(profile[d]["jitter_ms"] > profile[d]["delay_ms"] for d in ("down", "up")):
            raise ValueError("El jitter no puede superar el retardo")
    result = requests.post(f"{ROUTER_URL}/clients", json=clients, timeout=10).json()
    if "error" in result:
        raise RuntimeError(result["error"])

def router_call(profile: Optional[NetworkProfile] = None) -> Optional[dict]:
    """Lee (o aplica) el perfil de red del router. None si el router no responde."""
    try:
        if profile is None:
            return requests.get(ROUTER_URL, timeout=1).json()
        return requests.post(ROUTER_URL, json=profile.model_dump(), timeout=5).json()
    except Exception as e:
        logger.warning(f"Router de red no disponible: {e}")
        return None

# Timecode binario quemado en el vídeo: reloj de pared del servidor en ms (mod 2^TC_BITS), en código Gray.
# Es la referencia común para medir latencia glass-to-glass en ambos reproductores leyendo píxeles.
# Disposición (celdas alineadas a macrobloque): [blanco][negro][bit MSB..LSB][negro][blanco]
# Se quema en cada calidad después de escalarla, con un tamaño de celda propio: escalar un timecode
# pensado para 1080p deja celdas de pocos píxeles que la compresión emborrona y el lector falla.
TC_BITS = 20

def timecode_layout(width: int, height: int) -> dict:
    cells = TC_BITS + 4
    cell = 32 if width >= (cells + 2) * 32 else 16
    return {
        "bits": TC_BITS,
        "cell": cell,
        "x": 2 * cell,
        "y": (height - 2 * cell - cell // 2) // 16 * 16,
        "width": width,
        "height": height,
    }

def timecode_filter(layout: dict, stream: int) -> str:
    n = TC_BITS + 4
    size, x0, y0, pad = layout["cell"], layout["x"], layout["y"], layout["cell"] // 2
    cell = lambda i: f"x={x0 + i * size}:y={y0}:w={size}:h={size}:color=white:t=fill"
    parts = [
        f"drawbox=x={x0 - pad}:y={y0 - pad}:w={n * size + 2 * pad}:h={size + 2 * pad}:color=black:t=fill",
        f"drawbox={cell(0)}",
        f"drawbox={cell(n - 1)}",
    ]
    ms = "time(0)*1000"
    for bit in range(TC_BITS):
        # Gray con una sola lectura de reloj por bit: si el ms cambia entre dos drawbox el error es de 1 ms como máximo
        if bit == TC_BITS - 1:
            # De paso, FFmpeg escribe en su log la marca exacta de este frame y a qué frame y calidad
            # pertenece (print). El orquestador lo lee y así puede identificar después cualquier frame
            # por su timecode y seguirle la pista por las etapas (ver trace.py).
            expr = f"mod(floor(print({ms})/{2 ** bit}),2)+0*print(n*10+{stream})"
        else:
            expr = f"mod(floor(({ms}+{2 ** bit})/{2 ** (bit + 1)}),2)"
        parts.append(f"drawbox={cell(2 + TC_BITS - 1 - bit)}:enable='{expr}'")
    return ",".join(parts)

# Anomalías de ingesta en los logs de FFmpeg (pérdida UDP interna, paquetes corruptos): invalidan la comparación
ANOMALY_RE = re.compile(rb"buffer overrun|corrupt|continuity check|non[- ]monoton", re.I)
log_state = {name: {"offset": 0, "count": 0, "lock": threading.Lock()} for name in ("master", "dash", "moq", "rtc", "load", "inspect")}
# La búsqueda retiene el GIL: por trozos, para no parar el origen DASH ni la API con un log grande por leer
ANOMALY_CHUNK = 256 * 1024

def count_anomalies(name: str) -> int:
    """Anomalías en el log de ese proceso desde que arrancó. Solo se lee lo nuevo desde la llamada anterior.

    De uno en uno: se llama desde varios hilos a la vez (cada GET /api/status y el planificador de campañas). Sin el
    cerrojo, dos que coincidan suman dos veces el mismo avance, el desplazamiento pasa del final del fichero, parece un
    log truncado y se relee entero; con logs de días, las relecturas se solapan, se repiten sin fin y bloquean el proceso.
    """
    st = log_state[name]
    with st["lock"]:
        try:
            with open(f"/tmp/ffmpeg_{name}.log", "rb") as f:
                size = os.fstat(f.fileno()).st_size
                if size < st["offset"]:
                    st["offset"], st["count"] = 0, 0  # log truncado: el proceso se ha reiniciado
                f.seek(st["offset"])
                while st["offset"] < size:
                    data = f.read(min(ANOMALY_CHUNK, size - st["offset"]))
                    if not data:
                        break  # truncado mientras se leía: se detecta en la llamada siguiente
                    # Hasta el último fin de línea (FFmpeg separa con \r las de progreso), para no partir un mensaje
                    end = max(data.rfind(b"\n"), data.rfind(b"\r")) + 1
                    if not end:
                        if len(data) < ANOMALY_CHUNK:
                            break  # línea a medio escribir: en la llamada siguiente
                        end = len(data)
                    st["count"] += len(ANOMALY_RE.findall(data[:end]))
                    st["offset"] += end
                    f.seek(st["offset"])
        except OSError:
            pass
        return st["count"]

def get_font_path() -> str:
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    if not os.path.exists(font_path):
        font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    return font_path

def kill_proc(proc: Optional[subprocess.Popen]):
    """Termina el grupo de procesos y no vuelve hasta que ha muerto entero.

    Con SIGTERM el shell muere al instante pero FFmpeg puede seguir emitiendo mientras cierra: al reiniciar
    la fuente convivían dos emisiones en los mismos puertos UDP y los empaquetadores las recibían mezcladas.
    Se da un margen al cierre ordenado (el publicador MoQ debe despedirse del relay o la emisión siguiente
    queda tapada por la sesión muerta) y después se fuerza.
    """
    if proc and proc.poll() is None:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            deadline = time.time() + 1.5
            while time.time() < deadline:
                proc.poll()
                try:
                    os.killpg(pgid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.02)
            else:
                os.killpg(pgid, signal.SIGKILL)
            proc.wait(timeout=3)
        except Exception as e:
            logger.warning(f"No se pudo terminar el proceso {proc.pid}: {e}")

# Lo que se sabe de la cámara, sin la URL: si está configurada, a qué host apunta y qué anunció al sondearla
camera_state = {
    "configured": bool(CAMERA_RTSP_URL),
    "host": urlsplit(CAMERA_RTSP_URL).hostname if CAMERA_RTSP_URL else None,
    "probe": None,
    "error": None,
}

def frame_rate(value: Optional[str]) -> Optional[float]:
    try:
        num, den = (value or "").split("/")
        rate = int(num) / int(den)
    except (ValueError, ZeroDivisionError):
        return None
    return rate if 1 <= rate <= 120 else None

def probe_camera() -> dict:
    """Resolución, cadencia y audio que anuncia la cámara. Abre una sesión RTSP propia, con tiempo máximo."""
    if not CAMERA_RTSP_URL:
        raise RuntimeError("No hay cámara configurada (CAMERA_RTSP_URL en el .env)")
    try:
        done = subprocess.run(
            ["ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-timeout", "5000000",
             "-show_entries", "stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate",
             "-of", "json", CAMERA_RTSP_URL],
            capture_output=True, text=True, timeout=20,
        )
    except subprocess.TimeoutExpired:
        done = None
    # Los mensajes de FFmpeg repiten la URL, con la contraseña: no salen de aquí
    if done is None or done.returncode != 0:
        detail = (done.stderr if done else "sin respuesta en 20 s").replace(CAMERA_RTSP_URL, "<cámara>").strip()
        camera_state.update(probe=None, error=f"No se pudo abrir la cámara: {detail[-300:]}")
        raise RuntimeError(camera_state["error"])
    streams = json.loads(done.stdout).get("streams", [])
    video = next((st for st in streams if st.get("codec_type") == "video"), None)
    if video is None:
        camera_state.update(probe=None, error="La cámara no ofrece vídeo")
        raise RuntimeError(camera_state["error"])
    fps = float(CAMERA_FPS) if CAMERA_FPS else frame_rate(video.get("avg_frame_rate")) or frame_rate(video.get("r_frame_rate"))
    if fps is None:
        camera_state.update(probe=None, error="La cámara no anuncia su cadencia: fíjala con CAMERA_FPS en el .env")
        raise RuntimeError(camera_state["error"])
    probe = {
        "codec": video.get("codec_name"),
        "width": video.get("width"),
        "height": video.get("height"),
        "fps": round(fps, 3),
        "audio": any(st.get("codec_type") == "audio" for st in streams),
    }
    camera_state.update(probe=probe, error=None)
    return probe

def ensure_master_source(force_restart: bool = False):
    """Mantiene la fuente FFmpeg maestra emitiendo sin parar: un vídeo en bucle o la cámara RTSP."""
    global master_start_time
    if force_restart or processes["master_source"] is None or processes["master_source"].poll() is not None:
        kill_proc(processes.get("master_source"))
        master_start_time = time.time()
        # Números de frame y marcas empiezan de nuevo, y el retraso de la fuente se mide a esta cadencia
        trace.frame_log.master_restarted(current_config.fps)
        start_epoch_sec = int(master_start_time)
        font_path = get_font_path()
        fps = current_config.fps
        camera = current_config.source == "camera"
        with_audio = current_config.stream_audio
        if camera:
            # Cámara: sin -re (ya llega a su ritmo). El filtro fps deja una cadencia constante con las marcas
            # de tiempo de la propia cámara, duplicando o descartando frames si faltan o sobran; después
            # todo se lleva a 1920x1080 (16:9, con bandas si hace falta), como el vídeo del bucle.
            inputs = (
                f"-rtsp_transport tcp -timeout 5000000 -fflags nobuffer -flags low_delay "
                f"-i {shlex.quote(CAMERA_RTSP_URL)} "
            )
            prepare = (
                f"fps={fps},scale=1920:1080:force_original_aspect_ratio=decrease,"
                f"pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,setpts=N/({fps}*TB)"
            )
            # Audio de la cámara, en su propio grafo, pasado a 48 kHz estéreo para el Opus de la escalera. Con las
            # marcas de tiempo de la cámara (async rellena o recorta si se desvían), como el vídeo, que pasa
            # por el filtro fps con las suyas. Si la cámara no tiene micrófono, silencio. La referencia lleva
            # su propio silencio (ver abajo).
            if with_audio:
                if (camera_state["probe"] or {}).get("audio"):
                    audio_graph = "[0:a:0]aresample=48000:async=1:first_pts=0,aformat=sample_fmts=fltp:channel_layouts=stereo[a]"
                else:
                    audio_graph = "anullsrc=r=48000:cl=stereo,asetpts=N/(SR*TB)[a]"
            else:
                audio_graph = ""
        else:
            # Con audio, vídeo y audio se leen por entradas separadas: el fichero los intercala en bloques de 0,5 s y
            # con una sola entrada a ritmo real el audio llega a ráfagas, el muxer retiene el vídeo hasta tenerlo y
            # las ramas reciben los frames a trompicones y con retardo añadido. Sin audio basta una entrada.
            video = source.VIDEOS[current_config.source]
            inputs = f"-re -stream_loop -1 -i '{video['path']}' " + (f"-re -stream_loop -1 -i '{video['path']}' " if with_audio else "")
            # A la cadencia del fichero, sin convertirla; Tears of Steel (1920x800) se lleva a 1920x1080 con
            # bandas negras, como la cámara
            prepare = (f"{video['prepare']}," if video["prepare"] else "") + f"setpts=N/({fps}*TB)"
            # El audio va en un grafo de filtros propio. En el mismo grafo que el vídeo, FFmpeg pide frames a
            # las dos entradas por turnos según sus marcas de tiempo, y el vídeo avanza al compás de los
            # frames de audio de la fuente (24 ms) en vez de al suyo (16,7 ms).
            # El de Tears of Steel va a 44,1 kHz y Opus solo admite 48 kHz y divisores: se remuestrea.
            audio_graph = ("[1:a:0]" + ("aresample=48000," if current_config.source == "tos" else "") + "asetpts=N/(SR*TB)[a]") if with_audio else ""
        clock = (
            f"drawtext=fontfile={font_path}:text='%{{pts\\:hms}}.%{{eif\\:mod(t*1000\\,1000)\\:d\\:3}}':"
            f"fontsize=48:fontcolor=white:box=1:boxcolor=black@0.8:x=60:y=60"
        )

        # Escalera de calidades: cada una se escala y recibe su propio timecode. Mismo GOP y sin cortes
        # de escena en todas, para que sus keyframes coincidan y se pueda conmutar entre ellas.
        ladder = current_config.renditions
        if camera:
            # Con la cámara no hay original guardado: se aparta una copia de cada frame tal como entra en
            # la escalera, antes de dibujar nada encima, para el VMAF (salida "reference", más abajo)
            graph = f"[0:v]{prepare},split=2[reference][base];[base]{clock},split={len(ladder)}"
        else:
            graph = f"[0:v]{prepare},{clock},split={len(ladder)}"
        graph += "".join(f"[s{i}]" for i in range(len(ladder)))
        maps, rates = "", ""
        for i, r in enumerate(ladder):
            # Etiqueta con la calidad, arriba a la derecha: deja ver de un vistazo cuál se está reproduciendo
            size = max(14, r.height // 22)
            label = (
                f"drawtext=fontfile={font_path}:text='{r.height}p {r.bitrate_kbps} kbps':fontsize={size}:"
                f"fontcolor=white:box=1:boxcolor=black@0.8:boxborderw={size // 3}:x=w-tw-{size}:y={size}"
            )
            graph += f";[s{i}]scale={r.width}:{r.height},{label},{timecode_filter(timecode_layout(r.width, r.height), i)}[v{i}]"
            maps += f"-map '[v{i}]' "
            # Tope de tasa (VBV de 1 s): sin él los picos de x264 superan con mucho el bitrate nominal
            # y ni la emulación de red ni la adaptación de calidad tendrían una referencia fiable.
            rates += f"-b:v:{i} {r.bitrate_kbps}k -maxrate:v:{i} {int(r.bitrate_kbps * 1.2)}k -bufsize:v:{i} {r.bitrate_kbps}k "

        # pes_payload_size=0: un PES por frame de audio. Por defecto MPEG-TS agrupa ~180 ms de audio y los
        # empaquetadores retienen el vídeo ese tiempo al intercalar.
        # Emite continuamente por UDP 5001 (DASH), 5002 (MoQ) y 5003 (WebRTC) con cabeceras repetidas para sincronización en caliente,
        # por 5004 al grabador de las pruebas de QoE (qoe.py), que solo escucha mientras graba, y por 5006 a la rama de las
        # pruebas de carga (load.py), que solo escucha en modo carga. La fuente es la misma en los dos modos.
        master_cmd = (
            f"ffmpeg {inputs}"
            f"-filter_complex \"{graph}\" "
            + (f"-filter_complex \"{audio_graph}\" " if with_audio else "")
            # Silencio aparte para la referencia cuando la escalera lleva audio: solo sirve para que sus PTS se
            # desplacen como los de la escalera (ver abajo), y así no depende del micrófono de la cámara. Sin audio en
            # la escalera tampoco hace falta.
            + ("-filter_complex \"anullsrc=r=48000:cl=stereo,asetpts=N/(SR*TB)[reference_audio]\" " if camera and with_audio else "")
            + f"{maps}" + ("-map '[a]' " if with_audio else "")
            + f"-c:v libx264 -preset ultrafast -tune zerolatency -threads 4 "
            f"-x264opts \"repeat-headers=1\" "
            f"{rates}-g {current_config.gop_size} -keyint_min {current_config.gop_size} -sc_threshold 0 "
            f"-r {fps} " + ("-c:a libopus -ac 2 -b:a 128k " if with_audio else "")
            # Sin esto el multiplexor retiene cada frame de vídeo hasta tener un paquete de audio posterior,
            # para escribirlos en orden estricto de tiempo, y los frames salen a ráfagas: uno de cada ocho
            # con el doble de separación y huecos de más de 50 ms cada segundo. Con 1 µs escribe cada
            # paquete en cuanto lo tiene.
            + f"-max_interleave_delta 1 "
            f"-f tee \"[f=mpegts:pes_payload_size=0]udp://127.0.0.1:5001?pkt_size=1316|[f=mpegts:pes_payload_size=0]udp://127.0.0.1:5002?pkt_size=1316|[f=mpegts:pes_payload_size=0]udp://127.0.0.1:5003?pkt_size=1316|[f=mpegts:pes_payload_size=0]udp://127.0.0.1:5004?pkt_size=1316|[f=mpegts:pes_payload_size=0]udp://127.0.0.1:{load.LOAD_PORT}?pkt_size=1316\""
        )
        if camera:
            # Referencia para el VMAF: casi sin pérdidas (REFERENCE_QP), mismo GOP y mismos PTS que la
            # escalera, así que su frame n es el frame n de cada calidad. Va a UDP 5005 y solo la escucha el
            # grabador mientras dura una prueba; el resto del tiempo se descarta sin tocar el disco.
            # Datagramas grandes (348 paquetes TS): pueden ser ~100 Mbit/s por loopback.
            # -tune zerolatency, como la escalera: sin él, x264 reparte los frames entre hilos y entrega cada
            # uno varios frames después, y FFmpeg, que hace avanzar todas las salidas a la par, retenía la
            # escalera a su ritmo. Medido con la cámara a 15 fps (marca quemada -> compuerta):
            # p50 76-106 ms y p95 207-245 ms con la referencia sin zerolatency; 5,4-5,7 y 9,7-9,9 ms con él,
            # lo mismo que sin referencia (5,8-5,9 y 9,8-11,0 ms).
            # Cuando la escalera lleva audio, la referencia lleva un Opus equivalente solo para que sus PTS coincidan:
            # FFmpeg desplaza cada salida para que nada empiece en negativo, y el codificador de audio empieza unas
            # muestras antes (Opus, 312). Sin audio en ninguna de las dos, los PTS ya coinciden.
            # Por lo mismo, sin muxdelay ni muxpreload: FFmpeg los suma a los PTS de una salida MPEG-TS
            # (0,7 + 0,5 s), pero no a las del tee. Con ellos la referencia va 36 frames por delante a 30 fps.
            master_cmd += (
                f" -map '[reference]' " + ("-map '[reference_audio]' " if with_audio else "")
                + f"-c:v libx264 -preset ultrafast -tune zerolatency -qp {REFERENCE_QP} -threads 4 "
                f"-x264opts \"repeat-headers=1\" -g {current_config.gop_size} -keyint_min {current_config.gop_size} "
                f"-sc_threshold 0 -r {fps} " + ("-c:a libopus -ac 2 -b:a 128k " if with_audio else "") + "-max_interleave_delta 1 "
                f"-muxdelay 0 -muxpreload 0 -f mpegts -pes_payload_size 0 "
                f"'udp://127.0.0.1:{qoe.REFERENCE_PORT}?pkt_size={188 * 348}'"
            )
        logger.info(f"Iniciando Fuente Maestra Continua FFmpeg con reloj en vivo (epoch {start_epoch_sec})...")
        processes["master_source"] = subprocess.Popen(
            master_cmd,
            shell=True,
            preexec_fn=os.setsid,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE
        )
        threading.Thread(target=pump_master_log, args=(processes["master_source"],), daemon=True).start()

PRINTED_VALUE = re.compile(rb"\d+\.\d{6}")

def pump_master_log(proc: subprocess.Popen):
    """Copia el log de la fuente a su fichero, apartando las marcas de frame que escribe el filtro del timecode."""
    stamp_ms = None
    pending = b""
    with open("/tmp/ffmpeg_master.log", "wb") as log:
        while True:
            chunk = os.read(proc.stderr.fileno(), 65536) # Leer lo que FFmpeg ha escrito
            if not chunk:
                return # FFmpeg ha terminado y cerrado stderr
            *lines, pending = re.split(rb"[\r\n]", pending + chunk)
            for line in lines:
                if not PRINTED_VALUE.fullmatch(line): # Si no es una marca de frame, la escribimos en el log
                    if line:
                        log.write(line + b"\n")
                    continue
                value = float(line)
                if value > 1e11: # Si el número es muy grande, es la marca de tiempo del frame (epoch en ms)
                    stamp_ms = value  # reloj de pared en ms: la marca quemada
                elif stamp_ms is not None: # Si no, es el número de frame (los primeros dígitos son el número de frame, y el último es el flujo de la calidad)
                    trace.frame_log.add_stamp(int(value) % 10, int(value) // 10, stamp_ms)
                    stamp_ms = None
            log.flush()

@app.get("/api/time")
async def get_time():
    """Reloj del servidor (el mismo que FFmpeg quema en el timecode) para sincronizar el navegador."""
    return {"t_ms": time.time() * 1000}

@app.get("/api/versions")
def get_versions():
    """Versiones desplegadas de los componentes de terceros y la última publicada de cada uno."""
    return versions.report()

def alive(name: str) -> bool:
    return processes[name] is not None and processes[name].poll() is None

def source_lag_now() -> Optional[float]:
    if not alive("master_source"):
        return None
    now = time.time() * 1000
    return trace.frame_log.source_lag(now - 2000, now)

@app.get("/api/router")
def get_router():
    """Estado del router de emulación (perfil, clientes con plaza, contadores y árbol de tc), sin el resto de /api/status:
    lo lee el esquema del router de la página de campañas (docs/network-emulation.md)."""
    state = router_call()
    if state is None:
        raise HTTPException(status_code=503, detail="El router de red no responde")
    return state

def current_mode() -> str:
    return "load" if load.state.active else "inspect" if inspector.state.active else "comparison"

@app.get("/api/status")
def get_status():
    return {
        "status": "running" if desired_running else "stopped",
        "config": current_config,
        "master_start_time_ms": int(master_start_time * 1000),
        "processes": {
            "master_source": alive("master_source"),
            "dash_pipeline": alive("dash_pipeline"),
            "moq_pipeline": alive("moq_pipeline"),
            "rtc_pipeline": alive("rtc_pipeline"),
            "load_pipeline": alive("load_pipeline"),
            "inspect_pipeline": alive("inspect_pipeline"),
            "pipeline": desired_running,
        },
        # Modo de la emisión: "comparison" (DASH, MoQ y WebRTC), "load" (solo la rama de carga; docs/load-testing.md) o
        # "inspect" (solo la rama del inspector de MoQ; inspector.py)
        "mode": current_mode(),
        "stream_ids": stream_ids,
        # Estado de Big Buck Bunny (el que hace falta para arrancar) y de cada vídeo
        "source": source.state,
        "sources": source.states,
        "camera": camera_state,
        "restarts": restarts,
        # El navegador pide DASH siempre directamente a este servidor por el router: con SERVER_HOST, por HTTPS a
        # dash_url; sin él, por HTTP a dash_http_port del host de la página (solo en páginas HTTP).
        # dash_path "proxy" (a través del punto de entrada, un proxy) solo puede venir de medidas guardadas con otra configuración.
        "dash_url": dash_url(),
        "dash_http_port": DASH_HTTP_PORT,
        "dash_path": "direct",
        # Servidor de WebRTC, su ingesta y, con MediaMTX, el path que debe pedir el reproductor por WHEP
        "rtc_server": RTC_SERVER,
        "rtc_ingest": "rtp" if RTC_SERVER == "mediasoup" else "udp",
        "rtc_path": rtc_path(),
        # La señalización (WebSocket de mediasoup o WHEP de MediaMTX) va directa al puerto TCP de WebRTC, por el router.
        # En HTTPS, con TLS y el certificado de SERVER_HOST; en HTTP, sin TLS al host de la página
        "rtc_signal_port": 8189,
        "rtc_tls_host": SERVER_HOST or None,
        "moq_port": MOQ_PORT,
        # SERVER_HOST, el nombre del certificado del relay; vacío (en local), el host de la página
        "moq_host": SERVER_HOST or None,
        "timecodes": [timecode_layout(r.width, r.height) for r in current_config.renditions],
        "ingest_anomalies": {name: count_anomalies(name) for name in log_state},
        # Cuánto va la fuente por detrás del tiempo real en los últimos 2 s (trace.FrameLog.source_lag)
        "source_lag_ms": source_lag_now(),
        "dash_availability_drift_ms": origin.drift_ms,
        "network": router_call(),
        "campaign": campaigns.running(),
        # Vista previa de una prueba con su red y su emisión aplicadas (docs/campaigns.md)
        "campaign_preview": campaigns.preview_view(),
    }

@app.post("/api/network")
def post_network(profile: NetworkProfile):
    campaign_guard()
    return set_network(profile)

def set_network(profile: NetworkProfile):
    """Aplica el mismo perfil de red a las tres ramas en el router."""
    if profile.down.jitter_ms > profile.down.delay_ms or profile.up.jitter_ms > profile.up.delay_ms:
        raise HTTPException(status_code=422, detail="El jitter no puede superar el retardo")
    result = router_call(profile)
    if result is None or "error" in result:
        raise HTTPException(status_code=502, detail=(result or {}).get("error", "Router de red no disponible"))
    logger.info(f"Perfil de red aplicado: {profile.model_dump()}")
    return result

def launch(name: str, cmd: str, log: str, env: Optional[dict] = None, append: bool = False):
    processes[name] = subprocess.Popen(
        cmd,
        shell=True,
        env=env,
        preexec_fn=os.setsid,
        stdout=subprocess.DEVNULL,
        stderr=open(log, "a" if append else "w")
    )

def frag_options(frag_duration: float) -> str:
    """Opciones de fragmentación de FFmpeg: un frame por fragmento con 0, o fragmentos de esa duración."""
    if frag_duration == 0:
        return "-frag_type every_frame "
    # -frag_type duration es necesario para que -frag_duration tenga efecto
    return f"-frag_type duration -frag_duration {frag_duration} "

def start_dash():
    """Empaquetador LL-DASH: lee de UDP 5001 y publica fragmentos CMAF por HTTP PUT chunked."""
    kill_proc(processes.get("dash_pipeline"))
    trace.frame_log.reset("dash")
    # Vaciar el origen para no mezclar segmentos de la emisión anterior
    origin.reset(current_config.seg_duration, PROBE_S)

    # Sin SegmentTimeline el manifiesto anuncia availabilityTimeOffset y el cliente pide el segmento en curso.
    window = math.ceil(30 / current_config.seg_duration)
    # Todas las calidades van en un único AdaptationSet para que dash.js conmute entre ellas.
    # El bitrate se declara porque con -c copy FFmpeg no lo conoce y el manifiesto lo necesita.
    declared = "".join(f"-b:v:{i} {r.bitrate_kbps}k " for i, r in enumerate(current_config.renditions))
    audio_map = "-map 0:a:0 -c:a copy " if current_config.stream_audio else ""
    adaptation_sets = "id=0,streams=v id=1,streams=a" if current_config.stream_audio else "id=0,streams=v"
    dash_cmd = (
        f"python3 -u {TSGATE} 5001 dash | "
        f"ffmpeg -y -analyzeduration {int(PROBE_S * 1_000_000)} -i pipe:0 "
        f"-map 0:v -c:v copy {audio_map}-tag:v avc1 {declared}"
        # MP4 (CMAF) también para el audio: con Opus, FFmpeg elegiría WebM para esa pista
        f"-f dash -dash_segment_type mp4 -adaptation_sets '{adaptation_sets}' -seg_duration {current_config.seg_duration} "
        f"{frag_options(current_config.frag_duration)}"
        f"-streaming 1 -ldash 1 -use_template 1 -use_timeline 0 "
        f"-utc_timing_url '{UTC_TIMING_URL}' "
        f"-window_size {window} -extra_window_size {window} "
        f"-method PUT -http_persistent 1 '{DASH_PUBLISH_URL}'"
    )
    logger.info("Iniciando Empaquetador LL-DASH...")
    launch("dash_pipeline", dash_cmd, "/tmp/ffmpeg_dash.log")
    started_at["dash"] = time.time()
    stream_ids["dash"] = int(started_at["dash"] * 1000)

def start_moq():
    """Empaquetador MoQ: lee de UDP 5002 y publica a moq-relay, sin remultiplexado intermedio."""
    kill_proc(processes.get("moq_pipeline"))
    trace.frame_log.reset("moq")
    # Con el token del publicador: sin él, el relay solo deja suscribirse (moqauth.py)
    moq_cmd = (
        f"python3 -u {TSGATE} 5002 moq | "
        f"moq --connect '{MOQ_RELAY_URL}?jwt={moqauth.token()}' --connect-tls-insecure --broadcast live.hang import ts"
    )
    logger.info("Iniciando Empaquetador MoQ hacia moq-relay...")
    # Sin las variables MOQ_* del orquestador (MOQ_RELAY_URL, MOQ_RELAY_VERSION...): moq-cli de main (desde ffcb7cd)
    # se niega a arrancar con variables MOQ_* que no lee. Las suyas no se usan: todo va en la orden.
    env = {k: v for k, v in os.environ.items() if not k.startswith("MOQ_")}
    launch("moq_pipeline", moq_cmd, "/tmp/ffmpeg_moq.log", env)
    started_at["moq"] = time.time()
    stream_ids["moq"] = int(started_at["moq"] * 1000)

def start_rtc_mediasoup():
    """Lleva a mediasoup todas las calidades de UDP 5003, sin recodificar: FFmpeg pasa el MPEG-TS a RTP y el relay junta
    las pistas en un socket.

    El orden es el de mediasoup, de la calidad más baja a la más alta; la más alta es el primer vídeo del MPEG-TS. Cada
    calidad es una salida de FFmpeg: en una sola, el muxer retendría los paquetes para intercalarlas.
    """
    count = len(current_config.renditions)
    ssrcs = [RTP_FIRST_SSRC + i for i in range(count)]
    body = {"cname": "testbed", "video": {"payloadType": RTP_VIDEO_PAYLOAD, "ssrcs": ssrcs[::-1]}}
    if current_config.stream_audio:
        body["audio"] = {"payloadType": RTP_AUDIO_PAYLOAD, "ssrc": RTP_AUDIO_SSRC}
    try:
        answer = requests.post(f"{SFU_URL}/ingest", json=body, timeout=5)
        answer.raise_for_status()
        port = answer.json()["port"]
    except (requests.RequestException, KeyError, ValueError) as e:
        # Lo habitual al levantar todo a la vez: el supervisor lo reintenta
        logger.warning(f"mediasoup no acepta la ingesta todavía: {e}")
        return
    # Puertos del relay: el RTP de cada calidad lleva su bitrate, con el que el pacer le da ritmo (rtc_pacing)
    ports, outputs = [], ""
    def output(mapping: str, ssrc: int, payload: int, kbps: int = 0) -> str:
        rtp = RTP_FIRST_PORT + len(ports)
        ports.extend([f"{rtp}:{kbps}" if kbps else str(rtp), str(rtp + 1)])
        return f"-map {mapping} -c copy -f rtp -ssrc {ssrc} -payload_type {payload} 'rtp://127.0.0.1:{rtp}?pkt_size=1200&rtcpport={rtp + 1}' "
    for i in range(count):
        outputs += output(f"0:v:{i}", ssrcs[i], RTP_VIDEO_PAYLOAD, current_config.renditions[i].bitrate_kbps)
    if current_config.stream_audio:
        outputs += output("0:a:0", RTP_AUDIO_SSRC, RTP_AUDIO_PAYLOAD)
    pace = f"--pace {RTC_PACING_FACTOR} " if current_config.rtc_pacing else ""
    # Si cae cualquiera de las dos partes, cae el grupo entero y el supervisor rehace la ingesta
    rtc_cmd = (
        f"(python3 -u {TSGATE} 5003 rtc | "
        f"ffmpeg -y -fflags nobuffer -analyzeduration {int(PROBE_S * 1_000_000)} -i pipe:0 {outputs}; kill 0) & "
        f"python3 -u {RTPRELAY} {pace}{SFU_HOST}:{port} {' '.join(ports)}; kill 0"
    )
    logger.info(f"Iniciando Empaquetador WebRTC hacia mediasoup ({count} calidades, puerto {port})...")
    launch("rtc_pipeline", rtc_cmd, "/tmp/ffmpeg_rtc.log")

def start_rtc():
    """Empaquetador WebRTC: lleva a MediaMTX la calidad más alta de UDP 5003, sin recodificar.

    El vídeo va tal cual. El audio, el Opus de la fuente, también tal cual cuando stream_audio está activo; sin él,
    solo vídeo. La compuerta filtra las pistas y envía el MPEG-TS por UDP a MediaMTX, sin FFmpeg intermedio.
    """
    kill_proc(processes.get("rtc_pipeline"))
    trace.frame_log.reset("rtc")
    if RTC_SERVER == "mediasoup":
        started_at["rtc"] = time.time()
        stream_ids["rtc"] = int(started_at["rtc"] * 1000)
        start_rtc_mediasoup()
        return
    target, audio = (f"{RTC_UDP_HOST}:5013", " --audio") if current_config.stream_audio else (f"{RTC_UDP_HOST}:5003", "")
    rtc_cmd = f"python3 -u {TSGATE} 5003 rtc --udp {target} --first-video{audio}"
    logger.info("Iniciando Empaquetador WebRTC hacia MediaMTX...")
    launch("rtc_pipeline", rtc_cmd, "/tmp/ffmpeg_rtc.log")
    started_at["rtc"] = time.time()
    stream_ids["rtc"] = int(started_at["rtc"] * 1000)

LOAD_LOG = "/tmp/ffmpeg_load.log"
# Tope del log de la rama de carga, que se conserva entre relanzamientos del supervisor
LOAD_LOG_MAX = 4 * 1024 * 1024

def start_load(relaunch: bool = False):
    """Rama de las pruebas de carga: lee UDP 5006 y publica en el relay externo con moq-cli (load.py).

    relaunch: la relanza el supervisor tras una caída. Entonces el log se conserva (para ver por qué cayó) y se marca
    el relanzamiento; en un arranque normal se empieza un log nuevo.
    """
    previous = processes.get("load_pipeline")
    exit_code = previous.poll() if previous else None
    kill_proc(previous)
    trace.frame_log.reset("load")
    config = load.state.config
    if not config.relay_url:
        logger.warning("Modo carga sin relay configurado: la rama de carga no arranca")
        return
    cmd = load.command(TSGATE, config, current_config.stream_audio, PROBE_S)
    logger.info(f"Iniciando la rama de carga hacia {config.relay_url} (namespace {config.namespace})...")
    append = relaunch and os.path.exists(LOAD_LOG) and os.path.getsize(LOAD_LOG) < LOAD_LOG_MAX
    if append:
        with open(LOAD_LOG, "a") as f:
            f.write(f"\n===== {time.strftime('%H:%M:%S')} relanzada por el supervisor "
                    f"(la anterior terminó con código {exit_code}) =====\n")
    launch("load_pipeline", cmd, LOAD_LOG, load.cli_env(), append=append)
    started_at["load"] = time.time()
    stream_ids["load"] = int(started_at["load"] * 1000)

class TraceQuery(BaseModel):
    """Frames que el dashboard acaba de pintar, identificados por la marca de tiempo quemada en ellos (ms)."""
    dash_stream: int = 0
    dash_stamps_ms: list[float] = []
    moq_stream: int = 0
    moq_stamps_ms: list[float] = []
    rtc_stream: int = 0  # con MediaMTX, siempre la calidad más alta (stream 0); con mediasoup, la capa que se ve
    rtc_stamps_ms: list[float] = []

@app.post("/api/trace")
def trace_frames(query: TraceQuery):
    """Horas del servidor (ms epoch) a las que cada frame pasó por los puntos de medida, o null si no consta.

    stamp_ms: marca exacta que se quemó en el frame antes de codificarlo.
    encoded_ms: su último paquete llegó a la compuerta de su rama (hora del kernel), ya codificado y multiplexado.
    forwarded_ms: la compuerta lo leyó y lo reenvió al empaquetador; se retrasa si este no acepta datos.
    packaged_ms (solo DASH): el fragmento CMAF que lo contiene quedó completo en el origen.
    """
    ms = lambda seconds: None if seconds is None else round(seconds * 1000, 1)
    log = trace.frame_log
    ticks = 90000 // current_config.fps

    def follow(branch: str, stream: int, stamp: float):
        frame = log.frame_for_stamp(stream, stamp) # Número de frame y marca exacta de tiempo quemada en él, según el log de FFmpeg.
        base = log.pts_base.get(stream)
        if frame is None or base is None:
            return None, None, None, None
        number, exact_stamp = frame
        pts = base + number * ticks
        times = log.lookup(branch, stream, pts)
        # Un frame tarda en codificarse decenas de ms: si no cuadra, la referencia de PTS no es fiable
        if times is None or not 0 <= times[0] * 1000 - exact_stamp < 1000:
            return exact_stamp, None, None, pts
        return exact_stamp, times[0], times[1], pts

    dash, moq, rtc = [], [], []
    for stamp in query.dash_stamps_ms:
        exact_stamp, encoded, forwarded, pts = follow("dash", query.dash_stream, stamp)
        packaged = None
        first_pts = log.first_pts["dash"].get(query.dash_stream)
        first_media = origin.first_media_time.get(query.dash_stream)
        if encoded is not None and first_pts is not None and first_media is not None:
            # FFmpeg resta a todo el flujo su instante inicial: el tiempo de medios y el PTS avanzan a la par
            packaged = origin.fragment_time(query.dash_stream, first_media + (pts - first_pts) / 90000)
        dash.append({"stamp_ms": exact_stamp, "encoded_ms": ms(encoded), "forwarded_ms": ms(forwarded), "packaged_ms": ms(packaged)})
    for stamp in query.moq_stamps_ms:
        exact_stamp, encoded, forwarded, _ = follow("moq", query.moq_stream, stamp)
        moq.append({"stamp_ms": exact_stamp, "encoded_ms": ms(encoded), "forwarded_ms": ms(forwarded)})
    for stamp in query.rtc_stamps_ms:
        exact_stamp, encoded, forwarded, _ = follow("rtc", query.rtc_stream, stamp)
        rtc.append({"stamp_ms": exact_stamp, "encoded_ms": ms(encoded), "forwarded_ms": ms(forwarded)})
    return {"dash": dash, "moq": moq, "rtc": rtc}

def start_all(restart_master: bool):
    """Arranca los empaquetadores del modo actual y, si hace falta, la fuente.

    Modo comparación: DASH, MoQ y WebRTC. Modo carga (load.py): solo la rama de carga. Modo inspección
    (inspector.py): solo la rama del inspector.
    """
    # Detener los empaquetadores antes de tocar la fuente, para que no mezclen emisiones
    for name in PACKAGERS:
        kill_proc(processes.get(name))
        processes[name] = None
    if restart_master:
        kill_proc(processes.get("master_source"))
        processes["master_source"] = None
        trace.frame_log.master_restarted()
    if load.state.active:
        # El origen DASH, vacío: en modo carga nadie publica en él
        origin.reset(current_config.seg_duration, 0)
        start_load()
    elif inspector.state.active:
        origin.reset(current_config.seg_duration, 0)
        start_inspect()
    else:
        start_dash()
        start_moq()
        start_rtc()
    if restart_master:
        # Las compuertas ya están escuchando cuando la fuente emite su primer frame: su primer PTS es
        # entonces el del frame 0, la referencia para pasar de número de frame a PTS.
        time.sleep(0.4)
        ensure_master_source()

def load_view() -> dict:
    """Estado de la rama de carga para su página (docs/load-testing.md)."""
    return {
        "active": load.state.active,
        "config": load.state.config.model_dump(),
        "running": alive("load_pipeline"),
        "source_running": alive("master_source"),
        "stream_id": stream_ids["load"],
        "started_ms": int(started_at["load"] * 1000) if started_at["load"] else None,
        "restarts": restarts["load"],
        "anomalies": count_anomalies("load"),
        "connect_version": load.CONNECT_VERSION,
        "port": load.LOAD_PORT,
        "cmaf_supported": load.cmaf_supported(),
        "publisher": versions.installed.get("moq_load_cli"),
        "stream": {"renditions": [r.model_dump() for r in current_config.renditions], "audio": current_config.stream_audio,
                   "fps": current_config.fps, "gop_size": current_config.gop_size, "source": current_config.source},
        "log": load.log_tail(LOAD_LOG),
        "agents": load_agents.view(),
        "relay_hosts": relay_hosts.view(),
    }

@app.get("/api/load")
def get_load():
    return load_view()

@app.put("/api/load/config")
def put_load_config(config: load.LoadConfig):
    """Relay y namespace de la rama de carga. Con la rama en marcha, se relanza con ellos."""
    with lifecycle:
        load.state.config = config
        load.state.save()
        if load.state.active and desired_running:
            start_load()
    return load_view()

@app.post("/api/load/start")
def post_load_start(config: Optional[load.LoadConfig] = None):
    """Pasa a modo carga: para DASH, MoQ y WebRTC y publica la emisión actual en el relay configurado.

    La fuente maestra no se toca si ya emite (es la misma en los dos modos); si estaba parada, arranca con la
    configuración guardada (start_pipeline, que también sondea la cámara y comprueba que el vídeo esté descargado).
    """
    running = campaigns.running()
    if running or campaigns.preview_view():
        raise HTTPException(status_code=409, detail="Hay una campaña de medida en marcha, en pausa o en vista previa: termínala antes de pasar a modo carga")
    inspect_guard()
    if not load.cmaf_supported():
        raise HTTPException(status_code=409, detail="La imagen no tiene el moq-cli de la rama de carga (moq-load) con «import fmp4 --cmaf»: reconstruye el orquestador (MOQ_LOAD_CLI_VERSION; docs/load-testing.md)")
    config = config or load.state.config
    if not config.relay_url:
        raise HTTPException(status_code=422, detail="Falta el relay en el que publicar")
    with lifecycle:
        was_active = load.state.active
        load.state.config = config
        load.state.active = True
        try:
            start_pipeline()
        except Exception:
            load.state.active = was_active
            raise
        finally:
            load.state.save()
    logger.info(f"Modo carga: publicando en {config.relay_url}")
    return load_view()

# --- Generadores de carga (agentes con moq-loadgen; docs/load-testing.md) ---

@app.post("/api/load/agents/heartbeat")
def load_agent_heartbeat(beat: LoadAgentBeat, request: Request):
    """El agente sube las líneas de su moq-loadgen y recibe lo que debe generar y la versión del binario."""
    return load_agents.heartbeat(beat, client_ip(request))

@app.get("/api/load/agents")
def get_load_agents():
    return load_agents.view()

@app.put("/api/load/agents/target")
def put_load_target(target: LoadTarget):
    """Total de espectadores y modelo de calidades; los generadores elegidos se reparten N a partes iguales."""
    if target.active and not (load.state.active and alive("load_pipeline")):
        raise HTTPException(status_code=409, detail="La rama de carga no está publicando: arráncala antes de generar carga")
    try:
        load_agents.set_target(target)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=f"Generador desconocido: {e}")
    return load_agents.view()

@app.get("/api/load/agents/{name}/reports")
def get_load_agent_reports(name: str):
    """Los últimos informes por segundo de un generador (hasta 2 min)."""
    try:
        return load_agents.reports(name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Generador desconocido: {name}")

@app.delete("/api/load/agents/{name}")
def delete_load_agent(name: str):
    try:
        load_agents.forget(name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Generador desconocido: {name}")
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return load_agents.view()

@app.get("/api/load/agents/binary")
def get_loadgen_binary():
    """El moq-loadgen de la imagen (Linux, la arquitectura del servidor), para que los agentes lo descarguen."""
    if not load_agents.binary.get("available"):
        raise HTTPException(status_code=404, detail="La imagen no tiene moq-loadgen: reconstruye el orquestador")
    return FileResponse(LOADGEN_BINARY, media_type="application/octet-stream", filename="moq-loadgen",
                        headers={"X-Loadgen-Version": load_agents.binary["version"]})

# --- Muestreadores del relay y escalones (docs/load-testing.md) ---

@app.post("/api/load/relay-hosts/heartbeat")
def relay_host_heartbeat(beat: HostBeat, request: Request):
    """Latido lento del muestreador (cada 10 s, sin datos): responde la hora del orquestador y las subidas pendientes."""
    return relay_hosts.heartbeat(beat, client_ip(request))

@app.post("/api/load/relay-hosts/upload")
def relay_host_upload(up: HostUpload):
    """Muestras del relay de un escalón, en trozos; con last, se guardan y se resumen."""
    try:
        return relay_hosts.upload(up)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Subida desconocida: {up.upload_id}")

@app.get("/api/load/relay-hosts")
def get_relay_hosts():
    return relay_hosts.view()

@app.delete("/api/load/relay-hosts/{name}")
def delete_relay_host(name: str):
    try:
        relay_hosts.forget(name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Muestreador desconocido: {name}")
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return relay_hosts.view()

@app.get("/api/load/steps/{sid}")
def get_load_step(sid: str):
    try:
        return relay_hosts.step(sid)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Escalón desconocido: {sid}")

@app.get("/api/load/steps/{sid}/relay/{name}")
def get_load_step_relay(sid: str, name: str):
    """Las muestras del relay de un escalón, con su hora en el reloj del orquestador (server_t_ms)."""
    try:
        return relay_hosts.relay_samples(sid, name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Sin muestras de {name} en el escalón {sid}")

@app.post("/api/load/stop")
def post_load_stop():
    """Sale del modo carga y para la emisión entera, fuente incluida. Las otras ramas vuelven con POST /api/start.

    Fuera del modo carga no hace nada: no debe parar una emisión de comparación.
    """
    with lifecycle:
        if not load.state.active:
            return load_view()
        load.state.active = False
        load.state.save()
        stop_pipeline()
    # Sin emisión no hay carga que generar; al volver al modo carga hay que aplicarla otra vez
    load_agents.stop()
    logger.info("Modo carga terminado: emisión detenida")
    return load_view()

INSPECT_LOG = "/tmp/ffmpeg_inspect.log"
INSPECT_LOG_MAX = 4 * 1024 * 1024
# Si el último intento de arrancar la rama del inspector no lanzó nada (sin relay o sin publicador listo), el
# supervisor espera más antes de reintentar, para no llenar el log con el mismo aviso
INSPECT_IDLE_RETRY_S = 30
inspect_idle = False

def inspect_backoff() -> float:
    return INSPECT_IDLE_RETRY_S if inspect_idle else 0

def inspect_chain(config: inspector.InspectConfig) -> tuple[str, str, dict]:
    """(versión, formato, capacidades) con que correría la rama; HTTPException si la cadena no se puede montar.

    Los textos salen en el idioma de la petición en curso (i18n.language)."""
    msg = i18n.INSPECT
    if not config.relay_url:
        raise HTTPException(status_code=422, detail=msg["no_relay"])
    version, fmt = inspector.resolved(config, versions.installed.get("moq_load_cli"))
    if not version:
        raise HTTPException(status_code=409, detail=msg["no_version"])
    download = inspector.download_state(version)
    if download["state"] != "ready":
        raise HTTPException(status_code=409, detail=msg["not_downloaded"].format(version=version, state=download["state"]))
    caps = inspector.capabilities(version)
    if not caps.get("usable"):
        raise HTTPException(status_code=409, detail=msg["unusable"].format(version=version, problems="; ".join(caps.get("problems") or [])))
    if not fmt:
        raise HTTPException(status_code=409, detail=msg["no_format"].format(version=version))
    if fmt not in caps["formats"]:
        raise HTTPException(status_code=409, detail=msg["format_unsupported"].format(version=version, format=fmt, formats=", ".join(caps["formats"])))
    offered = caps.get("connect_versions") or []
    if config.connect_version and (not caps.get("version_option") or (offered and config.connect_version not in offered)):
        raise HTTPException(status_code=409, detail=msg["connect_version_unsupported"].format(
            version=version, connect_version=config.connect_version, versions=", ".join(offered) or "--"))
    return version, fmt, caps

def start_inspect(relaunch: bool = False):
    """Rama del inspector de MoQ: lee UDP 5006 y publica con el moq-cli elegido en el tap, que reenvía al relay
    (inspector.py). Con relaunch, como en start_load: el log se conserva y se marca el relanzamiento."""
    global inspect_idle
    previous = processes.get("inspect_pipeline")
    exit_code = previous.poll() if previous else None
    kill_proc(previous)
    processes["inspect_pipeline"] = None
    trace.frame_log.reset("load")  # la compuerta del inspector usa el nombre de rama de la de carga
    started_at["inspect"] = time.time()
    config = inspector.state.config
    try:
        version, fmt, _ = inspect_chain(config)
    except HTTPException as e:
        if not inspect_idle:
            logger.warning(f"Modo inspección: la rama no arranca: {e.detail}")
        inspect_idle = True
        return
    inspect_idle = False
    # El tap puede haberse reiniciado y olvidado el relay: se le repite en cada arranque
    inspector.tap_upstream(config.relay_url)
    cmd = inspector.command(TSGATE, config, version, fmt, current_config.stream_audio, PROBE_S)
    versions.installed["moq_inspect_cli"] = version
    logger.info(f"Iniciando la rama del inspector: moq-cli {version} ({fmt}) -> tap -> {config.relay_url} (namespace {config.namespace})...")
    append = relaunch and os.path.exists(INSPECT_LOG) and os.path.getsize(INSPECT_LOG) < INSPECT_LOG_MAX
    with open(INSPECT_LOG, "a" if append else "w") as f:
        if append:
            f.write(f"\n===== {time.strftime('%H:%M:%S')} relanzada por el supervisor "
                    f"(la anterior terminó con código {exit_code}) =====\n")
        f.write(f"$ {cmd}\n")
    launch("inspect_pipeline", cmd, INSPECT_LOG, load.cli_env(), append=True)
    started_at["inspect"] = time.time()
    stream_ids["inspect"] = int(started_at["inspect"] * 1000)

def inspect_view() -> dict:
    """Estado de la rama del inspector para su página."""
    config = inspector.state.config
    version, fmt = inspector.resolved(config, versions.installed.get("moq_load_cli"))
    caps = inspector.capabilities(version) if version else {}
    publisher = None
    if config.relay_url and version and fmt and caps.get("usable") and fmt in caps.get("formats", []):
        publisher = inspector.publisher_command(config, version, fmt, caps)
    return {
        "active": inspector.state.active,
        "config": config.model_dump(),
        # Lo que de verdad se usa: la versión y el formato de la configuración o, vacíos, los de por defecto
        "publisher_version": version,
        "input_format": fmt,
        "publisher_download": inspector.download_state(version) if version else None,
        "capabilities": caps or None,
        "publisher_command": publisher,
        "resume_comparison": inspector.state.resume_comparison,
        "running": alive("inspect_pipeline"),
        "source_running": alive("master_source"),
        "stream_id": stream_ids["inspect"],
        "started_ms": int(started_at["inspect"] * 1000) if started_at["inspect"] and alive("inspect_pipeline") else None,
        "restarts": restarts["inspect"],
        "anomalies": count_anomalies("inspect"),
        "port": load.LOAD_PORT,
        # El tap: a dónde se conecta el publicador (red interna), su API, el último PUT /upstream y su puerto público
        # (los reproductores externos se conectan a SERVER_HOST:puerto; sin SERVER_HOST, al host de la página)
        "tap": {
            "publisher_url": inspector.tap_url(config.relay_url) if config.relay_url else None,
            "api": inspector.TAP_API_URL,
            "public_host": SERVER_HOST or None,
            "public_port": inspector.TAP_PORT,
            **inspector.tap_state,
        },
        "stream": {"renditions": [r.model_dump() for r in current_config.renditions], "audio": current_config.stream_audio,
                   "fps": current_config.fps, "gop_size": current_config.gop_size, "source": current_config.source},
        "log": load.log_tail(INSPECT_LOG),
    }

@app.get("/api/inspect")
def get_inspect(lang: str = "es"):
    with i18n.language(lang):
        return inspect_view()

@app.put("/api/inspect/config")
def put_inspect_config(config: inspector.InspectConfig, lang: str = "es"):
    """Cadena del inspector. Se pasa al tap el relay nuevo y, con la rama en marcha, se relanza con ella y la captura
    empieza de cero, como al iniciar: el tap cierra las sesiones de la cadena anterior (los reproductores vuelven a
    conectar, ya con la nueva). Parado no se toca la captura, que se puede seguir revisando."""
    with i18n.language(lang), lifecycle:
        running = inspector.state.active and desired_running
        if running:
            inspect_chain(config)  # que no se guarde una cadena que no puede correr y pare la que corre
        inspector.state.config = config
        inspector.state.save()
        if config.relay_url:
            inspector.tap_upstream(config.relay_url)
        if running:
            inspector.tap_reset()
            start_inspect()
        return inspect_view()

@app.post("/api/inspect/start")
def post_inspect_start(config: Optional[inspector.InspectConfig] = None, lang: str = "es"):
    """Pasa a modo inspección: para las otras ramas y publica la emisión con el moq-cli elegido, a través del tap.

    La fuente maestra no se toca si ya emite; si estaba parada, arranca con la configuración guardada. Se recuerda si la
    comparación estaba en marcha para volver a ella al salir (POST /api/inspect/stop)."""
    with i18n.language(lang):
        if campaigns.running() or campaigns.preview_view():
            raise HTTPException(status_code=409, detail=i18n.INSPECT["campaign_active"])
        if load.state.active:
            raise HTTPException(status_code=409, detail=i18n.INSPECT["load_active"])
        config = config or inspector.state.config
        version, fmt, _ = inspect_chain(config)
        # Se guarda lo que se va a usar, no lo de por defecto: la cadena no cambia sola si sale otra release
        config = config.model_copy(update={"publisher_version": version, "input_format": fmt})
        with lifecycle:
            was_active = inspector.state.active
            if not was_active:
                inspector.state.resume_comparison = desired_running
            inspector.state.config = config
            inspector.state.active = True
            # Cada inicio empieza la captura de cero: sin las sesiones de la vez anterior
            inspector.tap_reset()
            try:
                start_pipeline()
            except Exception:
                inspector.state.active = was_active
                raise
            finally:
                inspector.state.save()
        logger.info(f"Modo inspección: moq-cli {version} ({fmt}) publicando a través del tap en {config.relay_url}")
        return inspect_view()

@app.post("/api/inspect/restart")
def post_inspect_restart(lang: str = "es"):
    """Reinicia toda la cadena del inspector con la configuración guardada: el tap cierra todas sus sesiones y empieza la
    captura de cero, y la fuente maestra, la compuerta y el publicador vuelven a arrancar (el vídeo, desde el
    principio). Los reproductores conectados al tap vuelven a conectar con una sesión nueva."""
    with i18n.language(lang):
        if not inspector.state.active:
            raise HTTPException(status_code=409, detail=i18n.INSPECT["not_active"])
        with lifecycle:
            kill_proc(processes.get("inspect_pipeline"))
            processes["inspect_pipeline"] = None
            inspector.tap_reset()
            start_pipeline(restart_source=True)
        logger.info("Modo inspección: cadena reiniciada (fuente, publicador y captura)")
        return inspect_view()

@app.post("/api/inspect/stop")
def post_inspect_stop(lang: str = "es"):
    """Sale del modo inspección. Si la comparación estaba en marcha al entrar, vuelve a ella; si no, para la emisión
    entera, fuente incluida. Fuera del modo inspección no hace nada."""
    with i18n.language(lang), lifecycle:
        if not inspector.state.active:
            return inspect_view()
        resume = inspector.state.resume_comparison
        inspector.state.active = False
        inspector.state.resume_comparison = False
        inspector.state.save()
        kill_proc(processes.get("inspect_pipeline"))
        processes["inspect_pipeline"] = None
        if resume:
            start_pipeline()
            logger.info("Modo inspección terminado: vuelve la emisión de comparación")
        else:
            stop_pipeline()
            logger.info("Modo inspección terminado: emisión detenida")
        return inspect_view()

@app.get("/api/inspect/versions")
def get_inspect_versions(refresh: bool = False, lang: str = "es"):
    """Releases de moq-cli publicadas y descargadas, con su estado de descarga y los formatos que admite cada una."""
    with i18n.language(lang):
        if refresh:
            inspector.releases(force=True)
        return inspector.versions_view(versions.installed.get("moq_load_cli"))

@app.post("/api/inspect/versions/{ver}/download")
def post_inspect_download(ver: str, lang: str = "es"):
    """Descarga esa release en segundo plano; su estado se sigue en GET /api/inspect/versions."""
    with i18n.language(lang):
        ver = ver.strip().lstrip("v")
        if not inspector.VERSION_RE.match(ver):
            raise HTTPException(status_code=422, detail=i18n.INSPECT["bad_version"])
        listed = {r["version"]: r for r in inspector.releases()["list"]}
        if ver not in listed and ver not in inspector.downloaded():
            # Puede ser una release nueva que la caché aún no conoce
            listed = {r["version"]: r for r in inspector.releases(force=True)["list"]}
        if not (listed.get(ver, {}).get("available") or ver in inspector.downloaded()):
            raise HTTPException(status_code=404, detail=i18n.INSPECT["unknown_version"].format(version=ver))
        return {"version": ver, **inspector.start_download(ver)}

@app.api_route("/api/inspect/tap/{path:path}", methods=["GET", "POST", "DELETE"])
def inspect_tap(path: str, request: Request, lang: str = "es"):
    """Reenvía la consulta a la API interna del tap, que no sale de la red interna: sesiones, mensajes, pistas y objetos
    (GET), capturar el siguiente grupo de una pista (POST .../capture) y olvidar las sesiones cerradas (DELETE)."""
    with i18n.language(lang):
        params = [(k, v) for k, v in request.query_params.multi_items() if k != "lang"]
        try:
            resp = inspector.tap_forward(path, params, request.method)
        except Exception as e:
            raise HTTPException(status_code=502, detail=i18n.INSPECT["tap_unreachable"].format(error=e))
        return Response(content=resp.content, status_code=resp.status_code,
                        media_type=resp.headers.get("content-type", "application/json"))

@app.get("/api/camera")
def get_camera():
    """Sondea la cámara (resolución, cadencia, audio). Con ella emitiendo, devuelve lo último que se supo."""
    with lifecycle:
        if current_config.source == "camera" and alive("master_source"):
            return camera_state
        try:
            probe_camera()
        except RuntimeError:
            pass
        return camera_state

@app.post("/api/start")
def post_start(config: Optional[StreamConfig] = None):
    campaign_guard()
    load_guard()
    return start_pipeline(config)

def start_pipeline(config: Optional[StreamConfig] = None, restart_source: bool = False):
    """restart_source reinicia la fuente aunque la configuración no cambie (el vídeo vuelve al principio)."""
    global current_config, desired_running
    wanted = config.source if config else current_config.source
    if wanted in source.VIDEOS and source.states[wanted]["state"] != "ready":
        label = source.VIDEOS[wanted]["label"]
        if source.states[wanted]["state"] == "error":
            # Un fallo anterior: se vuelve a intentar
            source.fetch_in_background(wanted)
            raise HTTPException(status_code=409, detail=f"No se pudo descargar {label}; se reintenta la descarga")
        raise HTTPException(status_code=409, detail=f"{label} todavía se está descargando")
    with lifecycle:
        need_restart_master = restart_source
        if config:
            if (config.renditions != current_config.renditions or config.gop_size != current_config.gop_size
                    or config.source != current_config.source or config.stream_audio != current_config.stream_audio):
                need_restart_master = True
            if config.source == "camera" and config.source == current_config.source:
                config.fps = current_config.fps  # la cadencia de la cámara la fija el servidor
            new_config = config
        else:
            new_config = current_config.model_copy()
        if new_config.source == "camera" and (need_restart_master or not alive("master_source")):
            # La cadencia de la emisión es la de la cámara (redondeada), para no duplicar ni descartar frames
            try:
                probe = probe_camera()
            except RuntimeError as e:
                raise HTTPException(status_code=502, detail=str(e))
            fps = min(60, max(1, round(probe["fps"])))
            if fps != new_config.fps:
                logger.info(f"Cámara a {probe['fps']} fps: la emisión pasa a {fps} fps")
                new_config.fps = fps
                need_restart_master = True
        current_config = new_config

        # Asegurar que el segmento DASH no sea inferior a la duración del GOP cuando usamos -c copy
        min_seg = current_config.gop_size / current_config.fps
        if current_config.seg_duration < min_seg:
            logger.info(f"Ajustando seg_duration a {min_seg}s para alinear con GOP de {current_config.gop_size} frames")
            current_config.seg_duration = min_seg
        save_config(current_config)

        start_all(restart_master=need_restart_master or not alive("master_source"))
        desired_running = True
        if os.path.exists(STOPPED_MARKER):
            os.remove(STOPPED_MARKER)

    return {"message": "Streaming iniciado con éxito (fuente en directo)", "config": current_config}

@app.post("/api/stop")
def post_stop():
    campaign_guard()
    return stop_pipeline()

def stop_pipeline():
    """Detiene todo, incluida la codificación de la fuente, que es lo que consume CPU."""
    global desired_running
    with lifecycle:
        logger.info("Deteniendo la emisión: empaquetadores DASH y MoQ y fuente maestra...")
        desired_running = False
        for name in (*PACKAGERS, "master_source"):
            kill_proc(processes.get(name))
            processes[name] = None
        origin.reset(current_config.seg_duration, 0)
        # La parada se recuerda: si el contenedor o el servidor se reinician, no vuelve a emitir solo
        open(STOPPED_MARKER, "w").close()
    return {"message": "Emisión detenida: empaquetadores y fuente maestra parados."}

@app.post("/api/config")
def update_config(config: StreamConfig):
    campaign_guard()
    load_guard()
    return start_pipeline(config)

@app.post("/api/qoe/recordings")
def start_qoe_recording(req: qoe.RecordingRequest):
    """Graba el flujo codificado (todas las calidades) durante la prueba y después lo indexa (ver qoe.py)."""
    campaign_guard()
    load_guard()
    if not desired_running or not alive("master_source"):
        raise HTTPException(status_code=409, detail="La emisión no está en marcha")
    context = {
        "stop_after": req.stop_after,
        # Con stop_after, la emisión se reanuda con esta configuración al terminar el VMAF y la QoE (qoe.py):
        # se guarda con la grabación porque reiniciar el orquestador la pierde
        "resume_config": current_config.model_dump() if req.stop_after else None,
        "source": current_config.source,
        "fps": current_config.fps,
        "renditions": [r.model_dump() for r in current_config.renditions],
        "timecodes": [timecode_layout(r.width, r.height) for r in current_config.renditions],
        "master_start_time_ms": int(master_start_time * 1000),
    }
    try:
        return qoe.recordings.start(
            req.duration_s, context, lambda: int(master_start_time * 1000),
            on_recorded=stop_pipeline if req.stop_after else None,
        )
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))

@app.get("/api/qoe/recordings")
def list_qoe_recordings():
    return qoe.recordings.all()

def qoe_recording_or_404(rec_id: str) -> dict:
    try:
        meta = qoe.recordings.get(rec_id)
    except KeyError:
        meta = None
    if meta is None:
        raise HTTPException(status_code=404, detail="Grabación no encontrada")
    return meta

@app.get("/api/qoe/recordings/{rec_id}")
def get_qoe_recording(rec_id: str):
    """Estado, resumen del índice por calidad y, si se ha hecho, la comprobación del emparejamiento."""
    return qoe_recording_or_404(rec_id)

@app.get("/api/qoe/recordings/{rec_id}/index")
def get_qoe_index(rec_id: str):
    """Por fotograma grabado y calidad: PTS, timecode leído y número de frame de la fuente."""
    qoe_recording_or_404(rec_id)
    index = qoe.recordings.index(rec_id)
    if index is None:
        raise HTTPException(status_code=409, detail="La grabación aún no está indexada")
    return index

@app.post("/api/qoe/recordings/{rec_id}/views/{player}")
def upload_qoe_view(rec_id: str, player: str, view: qoe.ViewUpload):
    """Lo que pintó un reproductor (dash, moq o rtc) durante la prueba; se traduce a frames al indexar."""
    qoe_recording_or_404(rec_id)
    try:
        summary = qoe.recordings.add_view(rec_id, player, view)
    except KeyError:
        raise HTTPException(status_code=404, detail="Reproductor desconocido")
    return {"state": "mapped" if summary else "stored", "summary": summary}

@app.get("/api/qoe/recordings/{rec_id}/views/{player}")
def get_qoe_view(rec_id: str, player: str):
    """Por frame pintado: hora, calidad, número de frame de la fuente y latencia exacta."""
    qoe_recording_or_404(rec_id)
    try:
        view = qoe.recordings.view(rec_id, player)
    except KeyError:
        raise HTTPException(status_code=404, detail="Reproductor desconocido")
    if view is None:
        raise HTTPException(status_code=409, detail="Sin registro de este reproductor o aún sin traducir")
    return view

@app.get("/api/qoe/recordings/{rec_id}/qoe/{player}")
def get_qoe_score(rec_id: str, player: str):
    """QoE de LL-GABR de un reproductor: total, términos, entradas y cada paso de 1 s."""
    qoe_recording_or_404(rec_id)
    try:
        result = qoe.recordings.qoe(rec_id, player)
    except KeyError:
        raise HTTPException(status_code=404, detail="Reproductor desconocido")
    if result is None:
        raise HTTPException(status_code=409, detail="Aún sin QoE: falta el VMAF (emisión parada) o el registro del reproductor")
    return result

@app.post("/api/qoe/recordings/{rec_id}/qoe")
def recompute_qoe_score(rec_id: str):
    """Rehace la QoE de todos los reproductores con registro."""
    qoe_recording_or_404(rec_id)
    try:
        return qoe.recordings.recompute_qoe(rec_id)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))

@app.post("/api/qoe/recordings/{rec_id}/index")
def reindex_qoe_recording(rec_id: str):
    """Rehace el índice de una grabación con sus marcas guardadas y vuelve a encolar su VMAF."""
    qoe_recording_or_404(rec_id)
    try:
        return qoe.recordings.reindex(rec_id)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))

@app.post("/api/qoe/recordings/{rec_id}/vmaf")
def enqueue_qoe_vmaf(rec_id: str):
    """Pone (o vuelve a poner) en la cola el cálculo de VMAF, que se hace en cuanto la emisión esté parada."""
    qoe_recording_or_404(rec_id)
    try:
        qoe.recordings.enqueue_vmaf(rec_id)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"state": "queued"}

@app.get("/api/qoe/recordings/{rec_id}/vmaf")
def get_qoe_vmaf(rec_id: str):
    """VMAF y PSNR de luma de cada fotograma grabado, por calidad, en el orden del índice."""
    qoe_recording_or_404(rec_id)
    result = qoe.recordings.vmaf(rec_id)
    if result is None:
        raise HTTPException(status_code=409, detail="El VMAF de esta grabación aún no se ha calculado")
    return result

@app.post("/api/qoe/recordings/{rec_id}/check")
def check_qoe_recording(rec_id: str):
    """Comprueba por PSNR que cada fotograma grabado está emparejado con su original y no con un vecino."""
    qoe_recording_or_404(rec_id)
    try:
        qoe.recordings.start_check(rec_id)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"state": "running"}

@app.get("/api/campaigns")
def list_campaigns():
    """Campañas guardadas, sin sus pruebas, de la más reciente a la más antigua."""
    return campaigns.all()

@app.post("/api/campaigns")
def create_campaign(req: CampaignRequest):
    """Crea una campaña con sus pruebas ya sorteadas; no arranca hasta POST .../start."""
    return campaigns.create(req.model_dump())

@app.put("/api/campaigns/{cid}")
def replace_campaign_plan(cid: str, req: CampaignRequest):
    """Sustituye el plan de una campaña que aún no ha empezado y vuelve a sortear sus pruebas."""
    campaign_or_404(cid)
    try:
        return campaigns.replace_plan(cid, req.model_dump())
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))

def campaign_or_404(cid: str) -> dict:
    campaign = campaigns.get(cid)
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaña no encontrada")
    return campaign

@app.get("/api/campaigns/{cid}")
def get_campaign(cid: str):
    """Plan, estado, pruebas con su resumen y registro de eventos."""
    return campaign_or_404(cid)

class CampaignPatch(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    description: Optional[str] = Field(None, max_length=20000)
    archived: Optional[bool] = None

@app.patch("/api/campaigns/{cid}")
def patch_campaign(cid: str, req: CampaignPatch):
    """Cambia el nombre o la descripción de una campaña (en cualquier estado), o la archiva o desarchiva (no la que
    está en marcha)."""
    campaign_or_404(cid)
    out = None
    if req.name is not None:
        name = req.name.strip()
        if not name:
            raise HTTPException(status_code=422, detail="El nombre no puede quedar vacío")
        out = campaigns.rename(cid, name)
    if req.description is not None:
        out = campaigns.describe(cid, req.description.strip())
    if req.archived is not None:
        try:
            out = campaigns.archive(cid, req.archived)
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e))
    return out if out is not None else campaigns.get(cid)

# Antes que /{action}: la primera ruta que encaja es la que responde
class CampaignRows(BaseModel):
    """Filas de cada segundo de una prueba, las del CSV del dashboard más t_server_ms (reloj del servidor)."""
    run_id: str
    rows: list[dict] = Field(..., max_length=600)
    # El trabajador independiente que las midió (None: el trabajador único)
    worker: Optional[str] = Field(None, pattern=WORKER_NAME)

@app.post("/api/campaigns/{cid}/samples")
def upload_campaign_rows(cid: str, batch: CampaignRows):
    try:
        return {"stored": campaigns.add_rows(cid, batch.run_id, batch.rows, batch.worker)}
    except KeyError:
        raise HTTPException(status_code=404, detail="Campaña no encontrada")

@app.get("/api/campaigns-queue")
def get_campaign_queue():
    """Cola de campañas: en orden y si está detenida por una pausa."""
    return campaigns.queue_view()

class CampaignQueueOrder(BaseModel):
    ids: list[str]

@app.put("/api/campaigns-queue")
def reorder_campaign_queue(req: CampaignQueueOrder):
    try:
        campaigns.reorder_queue(req.ids)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return campaigns.queue_view()

@app.post("/api/campaigns-queue/resume")
def resume_campaign_queue():
    """Reanuda la cola detenida por una pausa: arranca la primera si no hay ninguna activa."""
    load_guard()
    campaigns.resume_queue()
    return campaigns.queue_view()

# Antes que /{action}: la primera ruta que encaja es la que responde
@app.post("/api/campaigns/{cid}/clear")
def clear_campaign(cid: str):
    """Borra las medidas de una campaña que no está en marcha y la deja lista, con las pruebas sorteadas de nuevo."""
    campaign_or_404(cid)
    try:
        return campaigns.clear(cid)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))

@app.post("/api/campaigns/{cid}/{action}")
def control_campaign(cid: str, action: Literal["start", "pause", "enqueue", "dequeue"]):
    """start (o reanudar), pause (restaura la red y la emisión, saca la campaña de la cola y la detiene si quedan
    otras; la prueba en curso se repetirá al reanudar), enqueue (al final de la cola; arranca ya si no hay ninguna activa) o dequeue (la saca de la cola)."""
    campaign_or_404(cid)
    if action in ("start", "enqueue"):
        load_guard()
    try:
        getattr(campaigns, action)(cid)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return campaigns.get(cid)

@app.post("/api/campaigns/{cid}/runs/{rid}/repeat")
def repeat_campaign_run(cid: str, rid: str):
    """Repite una prueba terminada (válida o inválida) al final de la cola."""
    campaign_or_404(cid)
    try:
        return campaigns.repeat(cid, rid)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"No existe la prueba {rid}")
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))

@app.post("/api/campaigns/{cid}/runs/{rid}/preview")
def preview_campaign_run(cid: str, rid: str):
    """Aplica la red y la emisión de una prueba para verla en directo; no mide ni graba nada."""
    campaign_or_404(cid)
    load_guard()
    try:
        return campaigns.start_preview(cid, rid)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"No existe la prueba {rid}")
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))

@app.post("/api/campaigns-preview/stop")
def stop_campaign_preview():
    """Fin de la vista previa: la red y la emisión vuelven a como estaban antes de empezarla."""
    return {"stopped": campaigns.stop_preview()}

@app.delete("/api/campaigns/{cid}")
def delete_campaign(cid: str):
    campaign_or_404(cid)
    try:
        campaigns.delete(cid)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"deleted": cid}

@app.get("/api/campaigns/{cid}/{name}.csv", response_class=PlainTextResponse)
def export_campaign(cid: str, name: Literal["runs", "samples", "ip"]):
    """runs: una fila por prueba y reproductor con su resumen; samples: las filas de cada segundo; ip: el tráfico IP
    en el router de cada segundo, leído por el orquestador."""
    campaign_or_404(cid)
    return PlainTextResponse(
        campaigns.export_csv(cid, f"{name}.jsonl"), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="campaign-{cid}-{name}.csv"'},
    )

@app.get("/api/campaigns/{cid}/series")
def campaign_series(cid: str, runs: str):
    """Filas segundo a segundo de las pruebas pedidas (ids separados por comas), para compararlas en una gráfica."""
    campaign_or_404(cid)
    ids = [r for r in runs.split(",") if r][:20]
    return campaigns.series(cid, ids)

def no_campaign_running():
    """El análisis y la comparación leen ficheros de cientos de MB y ocupan CPU del orquestador: con una campaña en marcha
    no se hacen, para no interferir en lo que mide (docs/campaigns.md)."""
    running = campaigns.running()
    if running:
        raise HTTPException(status_code=409, detail=f"Hay una campaña en marcha («{running['name']}»): el análisis y la comparación "
                                                    "esperan a que termine o se ponga en pausa, para no interferir en sus medidas")

@app.get("/api/campaigns/{cid}/analysis")
def analyze_campaign(cid: str, lang: str = "es"):
    """Análisis en texto de una campaña (docs/campaigns.md, «Análisis de la campaña»): resumen, secciones (entre protocolos,
    entre emisiones, con la red, con el objetivo, deriva y casos a mirar), cada una con bloques de frases, y avisos.
    lang=en, en inglés (docs/measurement.md). 409 con una campaña en marcha."""
    campaign_or_404(cid)
    no_campaign_running()
    return campaign_analysis.analyze(campaigns, cid, lang)

@app.get("/api/campaigns-compare")
def compare_campaigns(a: str, b: str, lang: str = "es"):
    """Comparación en texto de dos campañas enteras (docs/campaigns.md, «Comparar dos campañas»): a y b son sus ids. Empareja
    condiciones por perfil de red, latencia objetivo y emisión, y dice cómo va B respecto a A: lo que cambia entre las dos
    (conditions), resumen, secciones y avisos, como el análisis. 409 con una campaña en marcha."""
    campaign_or_404(a)
    campaign_or_404(b)
    no_campaign_running()
    try:
        return campaign_versus.versus(campaigns, a, b, lang)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

@app.get("/api/compare")
def compare_runs(a: str, b: str, lang: str = "es"):
    """Comparación en texto de dos pruebas, de la misma campaña o de dos distintas (docs/campaigns.md, «Comparar dos pruebas»):
    a y b son campaña/prueba/protocolo, p. ej. 20261029-105628/r0069/moq. Devuelve lo que cambia entre las dos, las
    métricas con su diferencia y la variación entre repeticiones, las frases y los avisos. 409 con una campaña en marcha."""
    no_campaign_running()
    try:
        return campaign_compare.compare(campaigns, a, b, lang)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e.args[0]) if e.args else "No encontrada")
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

class WorkerBeat(BaseModel):
    """Latido del trabajador de campañas: quién es y qué prueba tiene montada (None si ninguna)."""
    worker_id: str = Field(..., min_length=1, max_length=80)
    # Con nombre, un trabajador independiente (un navegador por reproductor, docs/campaigns.md, trabajadores independientes): se anuncia y espera a
    # que una campaña lo elija. Sin nombre, el trabajador único (la pestaña o el script sin --name)
    name: Optional[str] = Field(None, pattern=WORKER_NAME)
    mounted: Optional[str] = None
    # Cuándo creó los reproductores de esa prueba, en reloj del servidor (para medir el arranque)
    mounted_at_ms: Optional[float] = None
    info: dict = {}

def client_ip(request: Request) -> Optional[str]:
    """La IP del navegador: la primera de X-Forwarded-For (la añade nginx-web) o, sin ella, la de la conexión. Es la que ve el router en el tráfico de los reproductores si el navegador llega igual a los dos."""
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else None)

@app.post("/api/campaigns-worker")
def campaign_worker(beat: WorkerBeat, request: Request):
    """Devuelve lo que debe tener montado el trabajador. Sin nombre, un solo trabajador a la vez."""
    return campaigns.heartbeat(beat.worker_id, beat.mounted, beat.mounted_at_ms, beat.info, beat.name, client_ip(request))

# El trabajador de campañas y su instalador (scripts/, montado en el contenedor), para instalar un trabajador
# independiente en cualquier máquina con un comando (docs/campaigns.md, trabajadores independientes)
SCRIPTS_DIR = "/app/scripts"

def read_script(name: str) -> str:
    try:
        with open(os.path.join(SCRIPTS_DIR, name)) as f:
            return f.read()
    except OSError:
        raise HTTPException(status_code=404, detail=f"No está {name}: falta el volumen ./scripts del orquestador")

@app.get("/api/worker/campaign-worker.mjs", response_class=PlainTextResponse)
def worker_script():
    return PlainTextResponse(read_script("campaign-worker.mjs"), media_type="text/javascript")

@app.get("/api/worker/install.sh", response_class=PlainTextResponse)
def worker_installer(request: Request):
    """El instalador, con este orquestador como dirección por defecto: la de la petición, con el esquema que diga
    X-Forwarded-Proto (lo pone nginx-web: el orquestador solo ve HTTP). El comando del panel la pasa además con --url."""
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    script = read_script("install-worker.sh").replace("__ORCHESTRATOR_URL__", f"{proto}://{host}")
    return PlainTextResponse(script, media_type="text/x-shellscript")

@app.get("/api/campaigns-workers")
def campaign_workers():
    """Los trabajadores independientes registrados: conectados o no, qué tienen montado y qué campaña los usa."""
    return campaigns.pool_view()

class WorkerSettings(BaseModel):
    # headless o una ventana en quiosco (necesita pantalla); se fija en cada campaña al empezarla
    browser: Literal["headless", "kiosk"]

@app.patch("/api/campaigns-workers/{name}")
def set_campaign_worker(name: str, req: WorkerSettings):
    """Cambia el modo de Chrome de un trabajador independiente (no si lo usa una campaña en marcha o en pausa)."""
    try:
        return campaigns.set_worker_browser(name, req.browser)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"No existe el trabajador {name}")
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))

@app.delete("/api/campaigns-workers/{name}")
def forget_campaign_worker(name: str):
    """Borra un trabajador independiente desconectado del registro."""
    try:
        campaigns.forget_worker(name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"No existe el trabajador {name}")
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"deleted": name}

def campaign_snapshot() -> dict:
    """Lo que el planificador necesita saber de la emisión y la red, sin pasar por la API."""
    network = router_call()
    return {
        "running": desired_running,
        "config": current_config.model_dump(),
        "network": (network or {}).get("profile"),
        "restarts": dict(restarts),
        # Cuándo arrancó la fuente: con la emisión reiniciada en cada prueba, el segundo del vídeo es la hora
        # menos esto (más el arranque de FFmpeg, igual en todas)
        "source_started_ms": int(master_start_time * 1000) if alive("master_source") else None,
        "anomalies": {name: count_anomalies(name) for name in log_state},
        "versions": dict(versions.installed),
    }

def supervise():
    """Relanza lo que se haya caído o colgado mientras la emisión deba estar en marcha.

    Cada rama se relanza por separado para no interrumpir la otra; su stream_id cambia y los dashboards
    reconectan solo ese reproductor. Los reinicios quedan contados en /api/status.
    """
    BACKOFF_S = 3
    while True:
        time.sleep(1)
        try:
            with lifecycle:
                if not desired_running:
                    continue
                now = time.time()
                # Con un respiro: si la cámara no responde, la fuente cae enseguida y no conviene reintentar sin pausa
                if not alive("master_source"):
                    if now - master_start_time > BACKOFF_S:
                        logger.warning("Supervisor: la fuente maestra ha caído; se relanza todo el pipeline")
                        restarts["master"] += 1
                        start_all(restart_master=True)
                    continue
                if load.state.active:
                    # Modo carga: solo la rama de carga. Sin relay configurado no se lanza (start_load no arranca nada)
                    if load.state.config.relay_url and not alive("load_pipeline") and now - started_at["load"] > BACKOFF_S:
                        logger.warning("Supervisor: rama de carga caída; se relanza")
                        restarts["load"] += 1
                        start_load(relaunch=True)
                    continue
                if inspector.state.active:
                    # Modo inspección: solo la rama del inspector. Sin relay o sin publicador listo, start_inspect no
                    # arranca nada y se reintenta con calma
                    if not alive("inspect_pipeline") and now - started_at["inspect"] > max(BACKOFF_S, inspect_backoff()):
                        if processes.get("inspect_pipeline") is not None:
                            logger.warning("Supervisor: rama del inspector caída; se relanza")
                            restarts["inspect"] += 1
                        start_inspect(relaunch=True)
                    inspector.tap_sync(inspector.state.config.relay_url)
                    continue
                # DASH colgado: el proceso vive pero lleva varios segmentos sin publicar nada en el origen
                dash_silence = max(10.0, 3 * current_config.seg_duration)
                dash_stuck = now - max(origin.last_activity, started_at["dash"]) > dash_silence
                if (not alive("dash_pipeline") or dash_stuck) and now - started_at["dash"] > BACKOFF_S:
                    logger.warning(f"Supervisor: empaquetador LL-DASH {'colgado' if dash_stuck else 'caído'}; se relanza")
                    restarts["dash"] += 1
                    start_dash()
                if not alive("moq_pipeline") and now - started_at["moq"] > BACKOFF_S:
                    logger.warning("Supervisor: empaquetador MoQ caído; se relanza")
                    restarts["moq"] += 1
                    start_moq()
                if not alive("rtc_pipeline") and now - started_at["rtc"] > BACKOFF_S:
                    logger.warning("Supervisor: empaquetador WebRTC caído; se relanza")
                    restarts["rtc"] += 1
                    start_rtc()
        except Exception as e:
            logger.error(f"Supervisor: {e}")

def boot():
    """Deja listos los vídeos fuente (descargándolos si faltan) y arranca la emisión."""
    while True:
        try:
            source.fetch_video()
            break
        except Exception as e:
            logger.error(f"No se pudo obtener el vídeo fuente: {e}; se reintenta en 30 s")
            source.state.update(state="error", error=str(e))
            time.sleep(30)
    # Los demás, antes de arrancar, para que la primera descarga no coincida con una emisión. Si falla no
    # bloquea: queda en su estado y se reintenta al elegir ese vídeo.
    for kind in source.VIDEOS:
        if kind != "file":
            try:
                source.fetch_video(kind)
            except Exception as e:
                logger.error(f"No se pudo obtener el vídeo fuente {source.VIDEOS[kind]['label']}: {e}")
                source.states[kind].update(state="error", error=str(e))
    if os.path.exists(STOPPED_MARKER):
        logger.info("La emisión se detuvo a mano antes del reinicio: no se arranca hasta que se pida")
        return
    logger.info("Iniciando fuente continua maestra y pipelines al arrancar...")
    start_pipeline()

@app.on_event("startup")
def on_startup():
    # Antes que la emisión: el publicador necesita su token, y el relay, a quien preguntar por cada sesión
    try:
        moqauth.start()
    except Exception as e:
        logger.error(f"No se pudo arrancar la autorización de MoQ: {e}")
    # En segundo plano: la descarga inicial tarda minutos y la API debe responder mientras tanto
    threading.Thread(target=boot, daemon=True).start()
    threading.Thread(target=supervise, daemon=True).start()
    threading.Thread(target=trace.listen, daemon=True).start()
    # El VMAF solo se calcula con la emisión parada: comparar imágenes retrasa al codificador
    qoe.recordings.start_worker(
        lambda: not desired_running and not alive("master_source"),
        resume=lambda config: start_pipeline(StreamConfig(**config)),
    )
    versions.start()
    campaigns.apply_stream = lambda config, restart=False: start_pipeline(StreamConfig(**config), restart_source=restart)
    campaigns.apply_network = lambda profile: set_network(NetworkProfile(**profile))
    campaigns.apply_clients = lambda clients: router_clients({ip: NetworkProfile(**p).model_dump() for ip, p in clients.items()})
    # Las colas propias de una tanda que quedaran de antes del reinicio: si no la retoma una campaña, esas IP seguirían con
    # la red de su prueba también fuera de ella
    try:
        router_clients({})
    except Exception as e:
        logger.warning(f"No se pudieron quitar las colas por cliente del router: {e}")
    campaigns.stop_stream = stop_pipeline
    campaigns.snapshot = campaign_snapshot
    campaigns.load()
    load_agents.load_config = lambda: load.state.config.model_dump()
    load_agents.load_publishing = lambda: load.state.active and alive("load_pipeline")
    relay_hosts.load_config = lambda: load.state.config.model_dump()
    load_agents.on_target = relay_hosts.on_target
    load_agents.on_reports = relay_hosts.on_reports
    campaigns.read_counters = lambda: (router_call() or {}).get("stats")
    campaigns.read_source_lag = lambda from_ms, to_ms: trace.frame_log.source_lag(from_ms, to_ms) if alive("master_source") else None
    threading.Thread(target=campaigns.scheduler, daemon=True).start()
    threading.Thread(target=campaigns.ip_sampler, daemon=True).start()

@app.on_event("shutdown")
def on_shutdown():
    global desired_running
    with lifecycle:
        desired_running = False  # que el supervisor no relance nada mientras se apaga
    for name in (*PACKAGERS, "master_source"):
        kill_proc(processes.get(name))
