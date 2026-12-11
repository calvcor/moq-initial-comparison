"""Rama del inspector de MoQ: la emisión publicada con un moq-cli de la versión que se elija, a través del tap.

El inspector no mide: enseña el protocolo tal como pasa entre el publicador, el relay y el reproductor. Lee la salida
UDP 5006 de la fuente maestra (la misma que la rama de carga: los dos modos se excluyen entre sí y el tee no cambia),
la adapta al formato de entrada elegido y la publica con moq-cli en el tap (moq-tap, un proxy WebTransport/QUIC
transparente), que la reenvía byte a byte al relay externo configurado y decodifica los mensajes de MoQT por el camino.

El moq-cli no es el de la imagen: cualquier release `moq-cli-v*` de github.com/moq-dev/moq, descargada bajo demanda en
/data/inspect/moq-cli/<versión>/. Las opciones de la línea de órdenes cambian entre versiones (`--client-connect` o
`--connect`, `avc3` o `h264`...), así que de cada una se lee su ayuda para saber cómo llamarla y qué formatos admite.

Este módulo no se llama inspect.py a propósito: la compuerta y el relay RTP corren como scripts desde este directorio,
que entonces va primero en sys.path, y un inspect.py aquí taparía el módulo inspect de la biblioteca estándar.
"""
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from typing import Optional

import requests
from pydantic import BaseModel, Field, field_validator

from . import load
from .source import VIDEO_FILE

logger = logging.getLogger("orchestrator")

DATA_DIR = os.path.dirname(VIDEO_FILE)
# Estado guardado junto a la configuración de la emisión, para que el modo sobreviva a los reinicios del orquestador
INSPECT_FILE = os.path.join(DATA_DIR, "inspect-config.json")
# Releases de moq-cli descargadas: <CLI_DIR>/<versión>/moq y, junto a él, lo que se leyó de su ayuda
CLI_DIR = os.path.join(DATA_DIR, "inspect", "moq-cli")

# El tap: el publicador se conecta a él (TAP_HOST:TAP_PORT, con la ruta del relay) y el orquestador lo configura y lo
# consulta por su API interna. Variables sin el prefijo MOQ_, que moq-cli no acepta (load.cli_env)
TAP_HOST = os.getenv("TAP_HOST", "moq-tap")
TAP_PORT = int(os.getenv("TAP_PORT", "4434"))
TAP_API_URL = os.getenv("TAP_API_URL", "http://moq-tap:8090").rstrip("/")

GITHUB_RELEASES = "https://api.github.com/repos/moq-dev/moq/releases"
RELEASE_PREFIX = "moq-cli-v"
DOWNLOAD_URL = "https://github.com/moq-dev/moq/releases/download/moq-cli-v{ver}/moq-cli-v{ver}-{triple}.tar.gz"
# La lista de releases se pide como mucho cada RELEASES_TTL_S (la API de GitHub sin token admite 60 peticiones por hora)
RELEASES_TTL_S = 15 * 60
RELEASES_MAX_PAGES = 6
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
# Cambia si cambia lo que se lee de la ayuda: las capacidades guardadas de antes se vuelven a leer
PROBE_REVISION = 1

# Formatos de entrada que se pueden dar a moq-cli por su entrada estándar: identificador -> (subcomando, opciones).
# El orden es el de preferencia: el primero que admita una versión es el que se propone. fmp4-cmaf es el de la rama de
# carga (load.py)
FORMATS = {
    "fmp4-cmaf": ("fmp4", ["--cmaf"]),
    "fmp4": ("fmp4", []),
    "ts": ("ts", []),
    "ts-passthrough": ("ts", ["--passthrough"]),
    "h264": ("h264", []),
    "avc3": ("avc3", []),
    "flv": ("flv", []),
}
DEFAULT_FORMAT = "fmp4-cmaf"


def check_relay_url(value: str) -> str:
    """La misma comprobación y normalización que el relay de la rama de carga (load.LoadConfig)."""
    value = value.strip()
    if value:
        match = load.RELAY_URL_RE.match(value)
        if not match:
            raise ValueError("el relay debe ser una URL https://host[:puerto][/ruta] (WebTransport) o moqt://host[:puerto][/ruta] (QUIC directo)")
        scheme, host, port, path = match.groups()
        if port is None:
            port = str(load.DEFAULT_RELAY_PORT)
        elif not 0 < int(port) < 65536:
            raise ValueError(f"puerto del relay fuera de rango: {port}")
        value = f"{scheme}://{host}:{port}{path or ''}"
    return value


class InspectConfig(BaseModel):
    """Cadena del inspector: relay y namespace, versión de moq-cli y formato con el que se le da la emisión."""
    relay_url: str = Field("", max_length=300)
    namespace: str = Field("testbed/inspect.hang", min_length=1, max_length=200)
    # Release de moq-cli (x.y.z); vacía, la que use la rama de carga si está publicada, o la más nueva
    publisher_version: str = Field("", max_length=20)
    # Uno de FORMATS; vacío, el primero que admita la versión
    input_format: str = Field("", max_length=20)
    # Versión de MoQ con la que se conecta el publicador (--connect-version); vacía, ofrece todas las que conoce y elige
    # el relay, que es lo que se quiere ver
    connect_version: str = Field("", max_length=40)

    @field_validator("relay_url")
    @classmethod
    def _relay_url(cls, value: str) -> str:
        return check_relay_url(value)

    @field_validator("namespace")
    @classmethod
    def _namespace(cls, value: str) -> str:
        value = value.strip()
        if not load.NAMESPACE_RE.match(value):
            raise ValueError("el namespace debe ser campos de letras, números, '.', '_' o '-' separados por '/'")
        return value

    @field_validator("publisher_version")
    @classmethod
    def _publisher_version(cls, value: str) -> str:
        value = value.strip().lstrip("v")
        if value and not VERSION_RE.match(value):
            raise ValueError("la versión del publicador debe tener la forma x.y.z")
        return value

    @field_validator("input_format")
    @classmethod
    def _input_format(cls, value: str) -> str:
        value = value.strip()
        if value and value not in FORMATS:
            raise ValueError(f"formato de entrada desconocido: {value} (admitidos: {', '.join(FORMATS)})")
        return value

    @field_validator("connect_version")
    @classmethod
    def _connect_version(cls, value: str) -> str:
        value = value.strip()
        if value and not re.match(r"^[a-z0-9-]+$", value):
            raise ValueError("versión de conexión no válida")
        return value


class InspectState:
    """Modo inspección (active), su configuración y si al salir hay que volver a la comparación, en INSPECT_FILE."""

    def __init__(self):
        self.active = False
        self.config = InspectConfig()
        # La emisión de comparación estaba en marcha al pasar a este modo: al salir se vuelve a ella
        self.resume_comparison = False
        try:
            with open(INSPECT_FILE) as f:
                data = json.load(f)
            self.active = bool(data.get("active"))
            self.resume_comparison = bool(data.get("resume_comparison"))
            self.config = InspectConfig(**data.get("config", {}))
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning(f"No se pudo leer {INSPECT_FILE}: {e}; modo inspección desactivado")
            self.active = False

    def save(self):
        tmp = INSPECT_FILE + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump({"active": self.active, "resume_comparison": self.resume_comparison,
                           "config": self.config.model_dump()}, f)
            os.replace(tmp, INSPECT_FILE)
        except OSError as e:
            logger.warning(f"No se pudo guardar {INSPECT_FILE}: {e}")


state = InspectState()


# ---------------------------------------------------------------------------------------------------------------------
# Releases de moq-cli


def triple() -> str:
    """Triple de Rust de las releases que corren en este contenedor."""
    return "aarch64-unknown-linux-gnu" if platform.machine().lower() in ("aarch64", "arm64") else "x86_64-unknown-linux-gnu"


def version_key(version: str) -> tuple:
    return tuple(int(n) for n in version.split("."))


_releases: dict = {"list": [], "checked_at": 0.0, "error": None}
_releases_lock = threading.Lock()


def releases(force: bool = False) -> dict:
    """Releases moq-cli-v* publicadas, de la más nueva a la más antigua, con caché de RELEASES_TTL_S.

    Si GitHub no responde, se conserva la última lista y se anota el error.
    """
    with _releases_lock:
        if not force and _releases["checked_at"] and time.time() - _releases["checked_at"] < RELEASES_TTL_S:
            return _releases
        found = []
        try:
            for page in range(1, RELEASES_MAX_PAGES + 1):
                resp = requests.get(GITHUB_RELEASES, params={"per_page": 100, "page": page}, timeout=10,
                                    headers={"Accept": "application/vnd.github+json"})
                resp.raise_for_status()
                data = resp.json()
                for r in data:
                    tag = r.get("tag_name", "")
                    ver = tag[len(RELEASE_PREFIX):] if tag.startswith(RELEASE_PREFIX) else ""
                    if not VERSION_RE.match(ver):
                        continue
                    asset = f"moq-cli-v{ver}-{triple()}.tar.gz"
                    found.append({
                        "version": ver,
                        "published_at": r.get("published_at"),
                        "prerelease": bool(r.get("prerelease")),
                        # Sin binario para esta arquitectura no se puede descargar
                        "available": any(a.get("name") == asset for a in r.get("assets", [])),
                    })
                if len(data) < 100:
                    break
            found.sort(key=lambda r: version_key(r["version"]), reverse=True)
            _releases.update(list=found, checked_at=time.time(), error=None)
        except Exception as e:
            logger.warning(f"No se pudo consultar las releases de moq-cli en GitHub: {e}")
            # Se reintenta antes de que pase el TTL entero, pero sin martillear la API
            _releases.update(checked_at=time.time() - RELEASES_TTL_S + 60, error=str(e))
        return _releases


def cli_dir(version: str) -> str:
    return os.path.join(CLI_DIR, version)


def cli_path(version: str) -> str:
    return os.path.join(cli_dir(version), "moq")


def downloaded() -> list[str]:
    """Versiones con el binario en disco, aunque GitHub no responda."""
    try:
        names = os.listdir(CLI_DIR)
    except OSError:
        return []
    return sorted((n for n in names if VERSION_RE.match(n) and os.path.isfile(cli_path(n))), key=version_key, reverse=True)


# Descargas en curso o fallidas: versión -> {"state": "downloading" | "error", "error": ...}. Las listas son las que
# tienen el binario en disco
_downloads: dict[str, dict] = {}
_downloads_lock = threading.Lock()


def download_state(version: str) -> dict:
    with _downloads_lock:
        entry = _downloads.get(version)
        if entry and entry["state"] == "downloading":
            return dict(entry)
    if os.path.isfile(cli_path(version)):
        return {"state": "ready", "error": None}
    return dict(entry) if entry else {"state": "absent", "error": None}


def start_download(version: str) -> dict:
    """Descarga la release en segundo plano (si no está ya en disco o bajando). Devuelve su estado."""
    with _downloads_lock:
        current = _downloads.get(version)
        if (current and current["state"] == "downloading") or os.path.isfile(cli_path(version)):
            return download_state(version)
        _downloads[version] = {"state": "downloading", "error": None, "started_ms": int(time.time() * 1000)}
    threading.Thread(target=_download, args=(version,), daemon=True).start()
    return download_state(version)


def _download(version: str):
    url = DOWNLOAD_URL.format(ver=version, triple=triple())
    logger.info(f"Inspector: descargando moq-cli {version} desde {url}")
    os.makedirs(CLI_DIR, exist_ok=True)
    work = tempfile.mkdtemp(prefix=f".{version}-", dir=CLI_DIR)
    try:
        archive = os.path.join(work, "moq.tar.gz")
        with requests.get(url, stream=True, timeout=30) as resp:
            resp.raise_for_status()
            with open(archive, "wb") as f:
                for chunk in resp.iter_content(1 << 20):
                    f.write(chunk)
        # Del paquete solo interesa el binario (moq-cli-v<ver>-<triple>/bin/moq). Se copia su contenido a una ruta
        # propia, sin extraer nombres del paquete
        binary = os.path.join(work, "moq")
        with tarfile.open(archive, "r:gz") as tar:
            member = next((m for m in tar.getmembers() if m.isfile() and re.search(r"(^|/)bin/moq$", m.name)), None)
            if member is None:
                raise RuntimeError("el paquete no contiene bin/moq")
            with tar.extractfile(member) as src, open(binary, "wb") as dst:
                shutil.copyfileobj(src, dst)
        os.chmod(binary, 0o755)
        final = cli_dir(version)
        os.makedirs(final, exist_ok=True)
        os.replace(binary, cli_path(version))
        caps = capabilities(version, refresh=True)
        logger.info(f"Inspector: moq-cli {version} listo; formatos {caps.get('formats')}")
        with _downloads_lock:
            _downloads.pop(version, None)
    except Exception as e:
        logger.warning(f"Inspector: no se pudo descargar moq-cli {version}: {e}")
        with _downloads_lock:
            _downloads[version] = {"state": "error", "error": str(e)}
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------------------------------------------------
# Lo que se lee de la ayuda de cada versión

OPTION_LINE_RE = re.compile(r"^\s+(?:-\w,\s+)?(--[a-z0-9][a-z0-9-]*)(.*)$")
SUBCOMMAND_RE = re.compile(r"^\s{2}([a-z0-9][a-z0-9-]*)\s{2,}\S")


def run_help(binary: str, *args: str) -> str:
    try:
        out = subprocess.run([binary, *args, "--help"], capture_output=True, text=True, timeout=10, env=load.cli_env())
        return out.stdout + out.stderr
    except Exception as e:
        logger.warning(f"Inspector: no se pudo leer la ayuda de {' '.join([binary, *args])}: {e}")
        return ""


def options(help_text: str) -> dict[str, str]:
    """Opciones largas de una ayuda: nombre -> resto de su línea (para saber si piden valor)."""
    found = {}
    for line in help_text.splitlines():
        match = OPTION_LINE_RE.match(line)
        if match and match.group(1) not in found:
            found[match.group(1)] = match.group(2)
    return found


def subcommands(help_text: str) -> list[str]:
    """Subcomandos de la sección Commands: de una ayuda."""
    names, inside = [], False
    for line in help_text.splitlines():
        if re.match(r"^(Commands|Subcommands):", line):
            inside = True
            continue
        if inside:
            if not line.strip() or re.match(r"^\S", line):
                break
            match = SUBCOMMAND_RE.match(line)
            if match and match.group(1) != "help":
                names.append(match.group(1))
    return names


def possible_values(help_text: str, option: str) -> list[str]:
    """Los [possible values: ...] del bloque de esa opción (de su línea a la siguiente opción)."""
    lines = help_text.splitlines()
    for i, line in enumerate(lines):
        match = OPTION_LINE_RE.match(line)
        if match and match.group(1) == option:
            block = [line]
            for nxt in lines[i + 1:]:
                if OPTION_LINE_RE.match(nxt):
                    break
                block.append(nxt)
            text = " ".join(part.strip() for part in block)
            values = re.search(r"\[possible values: ([^\]]+)\]", text)
            return [v.strip() for v in values.group(1).split(",")] if values else []
    return []


def first_option(opts: dict[str, str], *names: str) -> Optional[str]:
    return next((n for n in names if n in opts), None)


def flag(opts: dict[str, str], name: str) -> str:
    """Cómo activar una opción booleana: sola si su valor es opcional o no tiene, `=true` si lo exige."""
    rest = opts.get(name, "")
    return f"{name}=true" if re.match(r"^[ =]<", rest) else name


def probe(version: str) -> dict:
    """Formatos de entrada y nombres de las opciones de esa versión, leídos de su ayuda."""
    binary = cli_path(version)
    try:
        reported = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10, env=load.cli_env()).stdout.strip()
    except Exception as e:
        reported = None
        logger.warning(f"Inspector: moq-cli {version} no arranca: {e}")
    top = run_help(binary)
    top_opts = options(top)
    import_help = run_help(binary, "import")
    import_opts = options(import_help)
    subs = subcommands(import_help)
    formats = []
    for fmt, (sub, flags) in FORMATS.items():
        if sub not in subs:
            continue
        if flags:
            sub_opts = options(run_help(binary, "import", sub))
            if not all(f in sub_opts for f in flags):
                continue
        formats.append(fmt)
    # Conexión, verificación TLS y versión de MoQ: --connect-* desde 0.10, --client-* antes
    connect = first_option(top_opts, "--connect", "--client-connect", "--url")
    insecure = first_option(top_opts, "--connect-tls-insecure", "--client-tls-disable-verify", "--tls-disable-verify")
    if insecure is None:
        insecure = next((o for o in top_opts if "tls" in o and ("insecure" in o or "disable-verify" in o)), None)
    version_opt = first_option(top_opts, "--connect-version", "--client-version")
    if "--broadcast" in top_opts:
        broadcast = "global"
    elif "--broadcast" in import_opts:
        broadcast = "import"
    else:
        broadcast = None
    problems = []
    if not reported:
        problems.append("no responde a --version")
    if connect is None:
        problems.append("no se encontró la opción de conexión")
    if insecure is None:
        problems.append("no se encontró cómo desactivar la verificación TLS")
    if broadcast is None:
        problems.append("no se encontró --broadcast")
    if not formats:
        problems.append("ningún formato de entrada por la entrada estándar")
    return {
        "probe_revision": PROBE_REVISION,
        "reported": reported,
        "import_subcommands": subs,
        "formats": formats,
        "connect_option": connect,
        "insecure_flag": flag(top_opts, insecure) if insecure else None,
        "version_option": version_opt,
        "connect_versions": possible_values(top, version_opt) if version_opt else [],
        "broadcast_scope": broadcast,
        "usable": not problems,
        "problems": problems,
    }


_caps: dict[str, dict] = {}
_caps_lock = threading.Lock()


def capabilities(version: str, refresh: bool = False) -> dict:
    """probe() de esa versión, guardado junto al binario. {} si no está descargada."""
    if not os.path.isfile(cli_path(version)):
        return {}
    path = os.path.join(cli_dir(version), "capabilities.json")
    with _caps_lock:
        if not refresh:
            caps = _caps.get(version)
            if caps is None:
                try:
                    with open(path) as f:
                        caps = json.load(f)
                except (OSError, ValueError):
                    caps = None
            if caps and caps.get("probe_revision") == PROBE_REVISION:
                _caps[version] = caps
                return caps
        caps = probe(version)
        _caps[version] = caps
        try:
            with open(path, "w") as f:
                json.dump(caps, f)
        except OSError as e:
            logger.warning(f"No se pudo guardar {path}: {e}")
        return caps


def default_version(load_version: Optional[str]) -> Optional[str]:
    """La del publicador de la rama de carga si está publicada; si no, la más nueva publicada o descargada."""
    listed = [r["version"] for r in releases()["list"] if r["available"] and not r["prerelease"]]
    if load_version and VERSION_RE.match(load_version) and (load_version in listed or load_version in downloaded()):
        return load_version
    return (listed or downloaded() or [None])[0]


def resolved(config: InspectConfig, load_version: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """(versión, formato) efectivos: los configurados o, si están vacíos, los de por defecto."""
    version = config.publisher_version or default_version(load_version)
    fmt = config.input_format
    if not fmt and version:
        formats = capabilities(version).get("formats") or []
        fmt = DEFAULT_FORMAT if DEFAULT_FORMAT in formats else (formats[0] if formats else None)
    return version, fmt or None


def versions_view(load_version: Optional[str]) -> dict:
    """Releases publicadas y descargadas, con su estado de descarga y lo que admite cada una."""
    listing = releases()
    entries = {r["version"]: dict(r) for r in listing["list"]}
    for ver in downloaded():
        entries.setdefault(ver, {"version": ver, "published_at": None, "prerelease": False, "available": True})
    out = []
    for ver in sorted(entries, key=version_key, reverse=True):
        entry = entries[ver]
        entry.update(download_state(ver))
        caps = capabilities(ver) if entry["state"] == "ready" else {}
        entry["capabilities"] = caps or None
        out.append(entry)
    return {
        "triple": triple(),
        "releases": out,
        "checked_at_ms": int(listing["checked_at"] * 1000) if listing["checked_at"] else None,
        "error": listing["error"],
        "default_version": default_version(load_version),
        "default_format": DEFAULT_FORMAT,
        "formats": list(FORMATS),
    }


# ---------------------------------------------------------------------------------------------------------------------
# La rama


def tap_url(relay_url: str) -> str:
    """Dirección del tap con el esquema y la ruta del relay: el tap abre con el relay una sesión igual a la que recibe."""
    match = load.RELAY_URL_RE.match(relay_url)
    scheme, path = (match.group(1), match.group(4)) if match else ("https", None)
    return f"{scheme}://{TAP_HOST}:{TAP_PORT}{path or ''}"


def publisher_command(config: InspectConfig, version: str, fmt: str, caps: dict) -> str:
    """moq-cli de esa versión, conectado al tap con la verificación TLS desactivada (el certificado del tap es el del
    servidor, no el de moq-tap, o uno autofirmado en local), publicando por su entrada estándar."""
    sub, flags = FORMATS[fmt]
    parts = [cli_path(version), caps["connect_option"], f"'{tap_url(config.relay_url)}'", caps["insecure_flag"]]
    if config.connect_version and caps.get("version_option"):
        parts += [caps["version_option"], config.connect_version]
    broadcast = f"--broadcast '{config.namespace}'"
    if caps.get("broadcast_scope") == "global":
        parts.append(broadcast)
    parts += ["import", sub, *flags]
    if caps.get("broadcast_scope") == "import":
        parts.insert(parts.index("import") + 1, broadcast)
    return " ".join(parts)


def adapter_command(fmt: str, audio: bool, probe_s: float) -> Optional[str]:
    """Lo que va entre la compuerta y moq-cli según el formato. None: el MPEG-TS de la compuerta tal cual.

    fmp4: el remux de la rama de carga (load.command): un fragmento por frame y un moof por pista, todas las calidades.
    h264/avc3: Annex B de la primera pista de vídeo (la calidad más alta); el formato no lleva más pistas ni audio.
    flv: la primera pista de vídeo, sin audio (el audio de la fuente es Opus).
    """
    head = f"ffmpeg -hide_banner -loglevel warning -fflags nobuffer -analyzeduration {int(probe_s * 1_000_000)} -i pipe:0 "
    sub = FORMATS[fmt][0]
    if sub == "ts":
        return None
    if sub == "fmp4":
        maps = "-map 0:v " + ("-map 0:a:0 " if audio else "")
        return (head + f"{maps}-c copy -video_track_timescale 90000 "
                f"-movflags +empty_moov+default_base_moof+separate_moof -frag_duration {load.FRAG_DURATION_US} "
                f"-flush_packets 1 -f mp4 pipe:1")
    if sub in ("h264", "avc3"):
        return head + "-map 0:v:0 -c copy -bsf:v h264_mp4toannexb -flush_packets 1 -f h264 pipe:1"
    if sub == "flv":
        return head + "-map 0:v:0 -c copy -flvflags no_duration_filesize -flush_packets 1 -f flv pipe:1"
    raise ValueError(f"formato sin adaptador: {fmt}")


def command(tsgate: str, config: InspectConfig, version: str, fmt: str, audio: bool, probe_s: float) -> str:
    """Compuerta -> [FFmpeg, según el formato] -> moq-cli de la versión elegida -> tap."""
    caps = capabilities(version)
    publisher = publisher_command(config, version, fmt, caps)

    # Cada etapa anota en el log su código de salida al terminar (a stderr: stdout es el flujo)
    def stage(label: str, cmd: str) -> str:
        return f'{{ {cmd}; rc=$?; echo "[inspector] {label} terminó con código $rc" >&2; exit $rc; }}'
    # La compuerta, con el nombre de rama de la de carga: los dos modos nunca corren a la vez
    stages = [stage("compuerta", f"python3 -u {tsgate} {load.LOAD_PORT} load")]
    adapter = adapter_command(fmt, audio, probe_s)
    if adapter:
        stages.append(stage("FFmpeg", adapter))
    stages.append(stage(f"moq-cli {version}", publisher))
    return " | ".join(stages)


# ---------------------------------------------------------------------------------------------------------------------
# El tap

tap_state: dict = {"upstream": None, "error": None, "at_ms": None}


def tap_upstream(relay_url: str) -> Optional[dict]:
    """Dice al tap a qué relay reenviar las sesiones que reciba. Si no responde, se anota y se sigue."""
    tap_state["at_ms"] = int(time.time() * 1000)
    try:
        resp = requests.put(f"{TAP_API_URL}/upstream", json={"relay_url": relay_url}, timeout=3)
        resp.raise_for_status()
        result = resp.json() if resp.content else {}
        tap_state.update(upstream=relay_url, error=None)
        logger.info(f"Inspector: el tap reenvía a {relay_url}")
        return result
    except Exception as e:
        tap_state.update(upstream=None, error=str(e))
        logger.warning(f"Inspector: el tap no responde ({TAP_API_URL}/upstream): {e}; la rama sigue sin él")
        return None


TAP_SYNC_S = 10.0
_tap_checked = {"at": 0.0}


def tap_sync(relay_url: str) -> None:
    """El tap guarda el relay solo en memoria: si se ha reiniciado (otra imagen, un fallo), lo olvida y las sesiones que
    reciba fallan con «sin relay configurado». El supervisor lo llama cada segundo; cada TAP_SYNC_S se pregunta al tap y,
    si no tiene ese relay, se le vuelve a dar."""
    now = time.time()
    if not relay_url or now - _tap_checked["at"] < TAP_SYNC_S:
        return
    _tap_checked["at"] = now
    try:
        current = requests.get(f"{TAP_API_URL}/upstream", timeout=1).json().get("relay_url")
    except Exception as e:
        tap_state.update(error=str(e))
        return
    if current != relay_url:
        logger.info(f"Inspector: el tap tenía {current!r} como relay; se le vuelve a dar {relay_url}")
        tap_upstream(relay_url)


def tap_reset() -> None:
    """Captura de cero: el tap cierra sus sesiones abiertas (los clientes vuelven a conectar) y olvida todo lo capturado.
    Si no responde, se anota y se sigue: la emisión no depende de la captura."""
    try:
        resp = requests.delete(f"{TAP_API_URL}/sessions", params={"all": 1}, timeout=3)
        resp.raise_for_status()
        logger.info(f"Inspector: captura del tap vaciada ({resp.json().get('closed', 0)} sesiones abiertas cerradas)")
    except Exception as e:
        tap_state.update(error=str(e))
        logger.warning(f"Inspector: no se pudo vaciar la captura del tap: {e}")


def tap_forward(path: str, params, method: str = "GET") -> requests.Response:
    """Consulta a la API interna del tap (lanza la excepción de requests si no responde)."""
    return requests.request(method, f"{TAP_API_URL}/{path.lstrip('/')}", params=params, timeout=5)
