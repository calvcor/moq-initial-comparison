"""Generadores de carga (docs/load-testing.md): agentes que lanzan moq-loadgen contra el relay de la rama de carga.

Cada agente (scripts/campaign-worker.mjs --role loadgen) late cada segundo: sube las líneas JSON que ha escrito su
moq-loadgen y recibe el estado deseado (relay, namespace, flujos, modelo de calidades). Estado deseado, no órdenes:
un agente que se reinicia vuelve solo a lo que debe tener. El orquestador reparte el total de espectadores (N) a
partes iguales entre los generadores elegidos que están conectados; si uno se desconecta, su parte pasa a los demás.

El binario lo compila la imagen del orquestador (server/Dockerfile) y se sirve aquí con su versión: el agente lo
descarga cuando cambia, así que un cambio en el generador llega solo a todas las máquinas.
"""
import hashlib
import json
import logging
import os
import platform
import random
import re
import threading
import zlib
import time
from collections import deque
from typing import Optional

from pydantic import BaseModel, Field, field_validator

from .source import VIDEO_FILE

logger = logging.getLogger("orchestrator")

AGENTS_FILE = os.path.join(os.path.dirname(VIDEO_FILE), "load-agents.json")
BINARY = "/usr/local/bin/moq-loadgen"
# Sin latido durante este tiempo, el agente está desconectado y su parte pasa a los demás
AGENT_TIMEOUT_S = 5
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
# Modelo de calidades: fracciones por altura, pista, top o bottom (moq-loadgen lo valida del todo)
QUALITY_RE = re.compile(r"^\s*[A-Za-z0-9._-]+\s*=\s*[0-9.]+\s*(,\s*[A-Za-z0-9._-]+\s*=\s*[0-9.]+\s*)*$")
# Líneas que se guardan de cada agente: informes por segundo y avisos del binario
REPORTS_KEPT = 120
LOG_KEPT = 50
# Arquitecturas de Node (process.arch) por la de Python (platform.machine)
NODE_ARCH = {"x86_64": "x64", "aarch64": "arm64"}


class LoadTarget(BaseModel):
    """Lo que deben generar entre todos los generadores elegidos."""
    active: bool = False
    # N: espectadores en total, repartidos a partes iguales
    flows: int = Field(0, ge=0, le=100000)
    quality: str = Field("top=1", min_length=1, max_length=200)
    # Permanencia media en una calidad (s); 0, sin cambios
    dwell_s: float = Field(20.0, ge=0, le=3600)
    # Altas por segundo en total (cada generador, su parte)
    ramp_per_s: float = Field(10.0, gt=0, le=1000)
    audio: bool = True
    # Semilla común; cada generador la desplaza con su posición. Sin ella, se sortea al aplicar y se guarda
    seed: Optional[int] = Field(None, ge=0, le=2**53)
    # Generadores elegidos; vacío, todos los registrados
    agents: list[str] = Field(default_factory=list, max_length=200)

    @field_validator("quality")
    @classmethod
    def check_quality(cls, value: str) -> str:
        if not QUALITY_RE.match(value):
            raise ValueError("modelo de calidades no válido (p. ej. 1080=0.5,720=0.25,360=0.25)")
        return value.replace(" ", "")

    @field_validator("agents")
    @classmethod
    def check_agents(cls, value: list[str]) -> list[str]:
        for name in value:
            if not NAME_RE.match(name):
                raise ValueError(f"nombre de generador no válido: {name}")
        return sorted(set(value))


class Heartbeat(BaseModel):
    name: str = Field(..., pattern=NAME_RE.pattern)
    # Identifica el proceso del agente: dos con el mismo nombre no van a la vez
    agent_id: str = Field(..., min_length=1, max_length=64)
    info: dict = Field(default_factory=dict)
    # Líneas de moq-loadgen desde el latido anterior (start, stats) y avisos ({"type": "log", ...})
    lines: list[dict] = Field(default_factory=list, max_length=600)


def binary_info() -> dict:
    """El binario que sirve el orquestador: versión (contenido), plataforma y tamaño."""
    try:
        with open(BINARY, "rb") as f:
            data = f.read()
    except OSError:
        return {"available": False, "version": None}
    try:
        with open("/usr/local/share/moq-loadgen-build") as f:
            build = f.read().strip()
    except OSError:
        build = None
    machine = platform.machine()
    return {"available": True, "version": hashlib.sha256(data).hexdigest()[:16], "build": build,
            "platform": "linux", "arch": NODE_ARCH.get(machine, machine), "size": len(data)}


class Agents:
    def __init__(self):
        self.lock = threading.Lock()
        # Registro, por nombre: lo que se guarda (elegido o no lo lleva el objetivo) y el estado de cada latido
        self.pool: dict[str, dict] = {}
        self.target = LoadTarget()
        self.binary = binary_info()
        # Los pone main.py: relay y namespace de la rama de carga, y si está publicando
        self.load_config = lambda: {"relay_url": "", "namespace": ""}
        self.load_publishing = lambda: False
        # Los pone main.py: escalones (relayhost.on_target) e informes de los generadores (relayhost.on_reports)
        self.on_target = lambda target, shares: None
        self.on_reports = lambda name, lines: None
        self.load()

    @staticmethod
    def new_agent() -> dict:
        return {"id": None, "seen": 0.0, "info": {}, "ip": None, "rivals": {}, "header": None,
                "reports": deque(maxlen=REPORTS_KEPT), "log": deque(maxlen=LOG_KEPT), "desired": None}

    def load(self):
        try:
            with open(AGENTS_FILE) as f:
                saved = json.load(f)
            for name in saved.get("agents", []):
                if NAME_RE.match(name):
                    self.pool[name] = self.new_agent()
            # Al reiniciar el orquestador no se retoma la carga: hay que volver a aplicarla a mano
            self.target = LoadTarget(**{**saved.get("target", {}), "active": False})
        except (OSError, ValueError, TypeError):
            pass

    def save(self):
        os.makedirs(os.path.dirname(AGENTS_FILE), exist_ok=True)
        tmp = AGENTS_FILE + ".part"
        with open(tmp, "w") as f:
            json.dump({"agents": sorted(self.pool), "target": self.target.model_dump()}, f)
        os.replace(tmp, AGENTS_FILE)

    # --- objetivo ---

    def set_target(self, target: LoadTarget) -> LoadTarget:
        with self.lock:
            if target.active and target.seed is None:
                target.seed = random.randrange(2**31)
            unknown = [a for a in target.agents if a not in self.pool]
            if unknown:
                raise KeyError(", ".join(unknown))
            self.target = target
            self.save()
            self.on_target(target.model_dump(), self.shares(time.time()))
            logger.info(f"Carga: objetivo {'activo' if target.active else 'parado'}, {target.flows} flujos, "
                        f"{target.quality}, permanencia {target.dwell_s} s, semilla {target.seed}")
            return target

    def stop(self):
        """Para la carga (al salir del modo carga): los generadores cierran sus flujos en el siguiente latido."""
        with self.lock:
            if self.target.active:
                self.target.active = False
                self.save()
                self.on_target(self.target.model_dump(), {})
                logger.info("Carga: objetivo parado")

    def alive(self, agent: dict, now: float) -> bool:
        return agent["id"] is not None and now - agent["seen"] < AGENT_TIMEOUT_S

    def chosen(self) -> list[str]:
        return self.target.agents or sorted(self.pool)

    def shares(self, now: float) -> dict[str, int]:
        """Parte de N de cada generador elegido y conectado, a partes iguales (el resto, a los primeros por nombre)."""
        names = [n for n in self.chosen() if n in self.pool and self.alive(self.pool[n], now)]
        if not names:
            return {}
        base, rest = divmod(self.target.flows, len(names))
        return {n: base + (1 if i < rest else 0) for i, n in enumerate(names)}

    def desired(self, name: str, now: float) -> Optional[dict]:
        """Lo que debe estar generando este agente; None, nada (cierra su moq-loadgen)."""
        target = self.target
        config = self.load_config()
        if not target.active or not self.load_publishing() or not config.get("relay_url"):
            return None
        shares = self.shares(now)
        if name not in shares:
            return None
        return {
            "url": config["relay_url"],
            "broadcast": config["namespace"],
            "version": "moq-transport-18",
            "flows": shares[name],
            "quality": target.quality,
            "dwell_s": target.dwell_s,
            "ramp_per_s": round(target.ramp_per_s / len(shares), 3),
            "audio": target.audio,
            # Cada generador, su propia secuencia (si no, todos sortearían lo mismo a la vez), fija para su nombre: si
            # dependiera de su posición entre los conectados, al llegar o irse otro cambiaría y se relanzaría entero
            "seed": ((target.seed or 0) + zlib.crc32(name.encode())) % 2**53,
        }

    # --- latido ---

    def heartbeat(self, beat: Heartbeat, ip: Optional[str]) -> dict:
        with self.lock:
            now = time.time()
            agent = self.pool.get(beat.name)
            if agent is not None and agent["id"] not in (None, beat.agent_id) and self.alive(agent, now):
                agent["rivals"][beat.agent_id] = {"seen": now, "ip": ip}
                return {"busy": True, "desired": None, "binary": self.binary}
            if agent is None:
                agent = self.pool[beat.name] = self.new_agent()
                self.save()
            if agent["id"] != beat.agent_id:
                logger.info(f"Carga: generador {beat.name} conectado ({beat.agent_id}, {ip})")
                agent["header"] = None
                agent["reports"].clear()
                agent["log"].clear()
            agent["rivals"] = {k: v for k, v in agent["rivals"].items() if k != beat.agent_id and now - v["seen"] < AGENT_TIMEOUT_S}
            agent.update(id=beat.agent_id, seen=now, info=beat.info, ip=ip)
            self.on_reports(beat.name, [line for line in beat.lines if line.get("type") in ("start", "stats")])
            for line in beat.lines:
                kind = line.get("type")
                if kind == "start":
                    agent["header"] = line
                elif kind == "stats":
                    agent["reports"].append(line)
                elif kind == "log":
                    agent["log"].append({**line, "t_ms": line.get("t_ms") or int(now * 1000)})
            agent["desired"] = self.desired(beat.name, now)
            return {"busy": False, "desired": agent["desired"], "binary": self.binary}

    def forget(self, name: str):
        with self.lock:
            agent = self.pool.get(name)
            if agent is None:
                raise KeyError(name)
            if self.alive(agent, time.time()):
                raise RuntimeError(f"{name} está conectado: ciérralo antes, o se volverá a anunciar")
            del self.pool[name]
            self.target.agents = [a for a in self.target.agents if a != name]
            self.save()

    # --- vista ---

    def view(self) -> dict:
        with self.lock:
            now = time.time()
            shares = self.shares(now) if self.target.active else {}
            agents = []
            for name, agent in sorted(self.pool.items()):
                connected = self.alive(agent, now)
                last = agent["reports"][-1] if agent["reports"] else None
                # Un informe de hace más de 5 s ya no dice lo que pasa ahora
                fresh = last if last and connected and now * 1000 - last.get("t_ms", 0) < 5000 else None
                agents.append({
                    "name": name, "connected": connected, "id": agent["id"], "ip": agent["ip"],
                    "seen_ms": int(agent["seen"] * 1000) or None, "info": agent["info"],
                    "chosen": name in self.chosen(), "share": shares.get(name),
                    "desired": agent["desired"] if connected else None,
                    "header": agent["header"], "last": fresh,
                    "log": list(agent["log"])[-10:],
                    "rivals": [{"id": k, "ip": v["ip"]} for k, v in agent["rivals"].items() if now - v["seen"] < AGENT_TIMEOUT_S],
                    "outdated": connected and agent["info"].get("binary_version") not in (None, "local", self.binary.get("version")),
                })
            lasts = [a["last"] for a in agents if a["last"]]
            totals = None
            if lasts:
                def total(key):
                    return sum(x.get(key) or 0 for x in lasts)
                totals = {k: total(k) for k in ("flows_target", "flows_running", "connected", "receiving", "kbps", "video_fps",
                                                "switches", "gaps", "groups_failed", "disconnects", "connect_failures",
                                                "setup_failures", "join_frames", "stale_frames", "flow_ends")}
                p95 = [x["delay_rel_ms"]["p95"] for x in lasts if x.get("delay_rel_ms")]
                totals["delay_rel_p95_max_ms"] = max(p95) if p95 else None
                totals["cpu_pct_max"] = max((x.get("cpu_pct") or 0) for x in lasts)
            return {"target": self.target.model_dump(), "agents": agents, "totals": totals, "binary": self.binary,
                    "timeout_s": AGENT_TIMEOUT_S}

    def reports(self, name: str) -> list[dict]:
        with self.lock:
            agent = self.pool.get(name)
            if agent is None:
                raise KeyError(name)
            return list(agent["reports"])


agents = Agents()
