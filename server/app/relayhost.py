"""Muestreadores del relay y escalones de carga (docs/load-testing.md).

Un muestreador (scripts/campaign-worker.mjs --role relay-host) corre en la máquina del relay, lee /proc y el cgroup del
proceso del relay cada segundo y guarda las muestras allí. Para no cargar la máquina medida, durante la prueba solo late
cada 10 s, sin datos; las muestras se suben al terminar cada escalón, cuando el orquestador se las pide en la respuesta
al latido.

Un escalón es un tramo con el mismo objetivo de carga: lo abre aplicar un objetivo activo y lo cierra el siguiente
cambio (otro N, otro modelo, parar la carga o salir del modo carga). Cada escalón tiene su carpeta en
media/load-steps/<id>/: step.json (objetivo, relay, tiempos, subidas y resumen del relay), loadgen.jsonl (los informes
de los generadores, con la hora del orquestador al recibirlos) y relay-<muestreador>.jsonl (las muestras subidas, con
su hora pasada al reloj del orquestador).
"""
import json
import logging
import os
import re
import threading
import time
from typing import Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from .source import VIDEO_FILE

logger = logging.getLogger("orchestrator")

STEPS_DIR = os.path.join(os.path.dirname(VIDEO_FILE), "load-steps")
HOSTS_FILE = os.path.join(os.path.dirname(VIDEO_FILE), "relay-hosts.json")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
STEP_RE = re.compile(r"^\d{8}-\d{6}(-\d+)?$")
# El muestreador late cada 10 s: sin latido en 30 s, desconectado
HOST_TIMEOUT_S = 30
# Las muestras se guardan 24 h en la máquina del relay: un escalón más viejo sin subir ya no se puede pedir
UPLOAD_EXPIRY_S = 23 * 3600
STEPS_KEPT = 200


class HostBeat(BaseModel):
    name: str = Field(..., pattern=NAME_RE.pattern)
    agent_id: str = Field(..., min_length=1, max_length=64)
    info: dict = Field(default_factory=dict)
    offset_ms: Optional[float] = None
    rtt_ms: Optional[float] = None
    now_ms: Optional[float] = None


class HostUpload(BaseModel):
    name: str = Field(..., pattern=NAME_RE.pattern)
    agent_id: str = Field(..., min_length=1, max_length=64)
    upload_id: str = Field(..., max_length=80)
    offset_ms: float
    rtt_ms: Optional[float] = None
    last: bool = True
    samples: list[dict] = Field(default_factory=list, max_length=5000)


def relay_host_of(url: str) -> Optional[str]:
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def summarize(samples: list[dict], expected: int) -> dict:
    """Resumen de las muestras del relay en un escalón: lo que dice si el relay iba holgado o saturado, y si la
    medida vale (cobertura, coste del muestreador)."""
    def values(get):
        out = []
        for s in samples:
            try:
                v = get(s)
            except (KeyError, TypeError):
                v = None
            if isinstance(v, (int, float)):
                out.append(v)
        return out

    def stats(get):
        v = values(get)
        return {"mean": round(sum(v) / len(v), 1), "max": round(max(v), 1)} if v else None

    def total(get):
        v = values(get)
        return sum(v) if v else None

    return {
        "samples": len(samples), "expected": expected,
        "coverage": round(len(samples) / expected, 3) if expected else None,
        "pids": sorted({s.get("pid") for s in samples if s.get("pid")}),
        "comm": next((s.get("comm") for s in samples if s.get("comm")), None),
        "cpu_pct": stats(lambda s: s["cpu_pct"]),
        "thread_max_pct": stats(lambda s: s["thread_max_pct"]),
        "threads_busy_max": max(values(lambda s: s["threads_busy"]), default=None),
        "rss_mb": stats(lambda s: s["rss_mb"]),
        "rx_mbps": stats(lambda s: s["net"]["rx_mbps"]),
        "tx_mbps": stats(lambda s: s["net"]["tx_mbps"]),
        "sock_drops": total(lambda s: s["sock_drops"]),
        "udp_rcvbuf_errors": total(lambda s: s["udp"]["RcvbufErrors"]),
        "udp_sndbuf_errors": total(lambda s: s["udp"]["SndbufErrors"]),
        "udp_in_errors": total(lambda s: s["udp"]["InErrors"]),
        "net_drops": total(lambda s: s["net"]["rx_drop"] + s["net"]["tx_drop"]),
        "cgroup_throttled": total(lambda s: s["cgroup"]["throttled"]),
        "cgroup_throttled_ms": total(lambda s: s["cgroup"]["throttled_ms"]),
        "machine_throttled": total(lambda s: s["machine_cgroup"]["throttled"]),
        "cpu_psi_ms": total(lambda s: s["cgroup"]["cpu_psi_ms"]),
        "host_cpu_busy_pct": stats(lambda s: s["host"]["cpu_busy_pct"]),
        "mem_avail_mb_min": min(values(lambda s: s["host"]["mem_avail_mb"]), default=None),
        "self_cpu_pct": stats(lambda s: s["self"]["cpu_pct"]),
    }


class RelayHosts:
    def __init__(self):
        self.lock = threading.Lock()
        self.pool: dict[str, dict] = {}
        self.steps: dict[str, dict] = {}
        self.current: Optional[str] = None
        # Subidas a medias: {upload_id: [muestras]}
        self.partial: dict[str, list] = {}
        # Los pone main.py: el relay de la rama de carga
        self.load_config = lambda: {"relay_url": "", "namespace": ""}
        self.load()

    # --- ficheros ---

    def step_dir(self, sid: str) -> str:
        if not STEP_RE.match(sid):
            raise KeyError(sid)
        return os.path.join(STEPS_DIR, sid)

    def save_step(self, step: dict):
        d = self.step_dir(step["id"])
        os.makedirs(d, exist_ok=True)
        tmp = os.path.join(d, "step.json.part")
        with open(tmp, "w") as f:
            json.dump(step, f)
        os.replace(tmp, os.path.join(d, "step.json"))

    def save_pool(self):
        os.makedirs(os.path.dirname(HOSTS_FILE), exist_ok=True)
        tmp = HOSTS_FILE + ".part"
        with open(tmp, "w") as f:
            json.dump(sorted(self.pool), f)
        os.replace(tmp, HOSTS_FILE)

    def load(self):
        try:
            with open(HOSTS_FILE) as f:
                for name in json.load(f):
                    if NAME_RE.match(name):
                        self.pool[name] = self.new_host()
        except (OSError, ValueError, TypeError):
            pass
        if not os.path.isdir(STEPS_DIR):
            return
        for sid in sorted(os.listdir(STEPS_DIR))[-STEPS_KEPT:]:
            try:
                with open(os.path.join(self.step_dir(sid), "step.json")) as f:
                    step = json.load(f)
            except (KeyError, OSError, ValueError):
                continue
            # Un escalón abierto al reiniciar el orquestador se cierra donde se quedó: el reinicio para la carga
            if step.get("ended_ms") is None:
                step["ended_ms"] = step.get("last_report_ms") or step["started_ms"]
                step["interrupted"] = True
                self.request_uploads(step)
                self.save_step(step)
            self.steps[sid] = step

    @staticmethod
    def new_host() -> dict:
        return {"id": None, "seen": 0.0, "info": {}, "ip": None, "offset_ms": None, "rtt_ms": None, "last_upload": None}

    # --- escalones ---

    def on_target(self, target: dict, shares: dict):
        """El objetivo de carga ha cambiado: cierra el escalón abierto y, si hay carga, abre otro."""
        with self.lock:
            now_ms = int(time.time() * 1000)
            if self.current:
                step = self.steps[self.current]
                step["ended_ms"] = now_ms
                self.request_uploads(step)
                self.save_step(step)
                logger.info(f"Carga: escalón {step['id']} cerrado ({(now_ms - step['started_ms']) / 1000:.0f} s)")
                self.current = None
            if target.get("active"):
                sid = time.strftime("%Y%m%d-%H%M%S", time.localtime(now_ms / 1000))
                base, k = sid, 1
                while sid in self.steps:
                    sid, k = f"{base}-{k}", k + 1
                config = self.load_config()
                step = {"id": sid, "started_ms": now_ms, "ended_ms": None, "target": target, "shares": shares,
                        "relay_url": config.get("relay_url"), "namespace": config.get("namespace"),
                        "uploads": {}, "relay": {}, "last_report_ms": None}
                self.steps[sid] = step
                self.current = sid
                self.save_step(step)
                logger.info(f"Carga: escalón {sid} abierto ({target.get('flows')} espectadores)")
                for old in sorted(self.steps)[:-STEPS_KEPT]:
                    del self.steps[old]

    def request_uploads(self, step: dict):
        """Pide las muestras del escalón a los muestreadores de su relay (los que no dicen de qué relay son, también)."""
        host = relay_host_of(step.get("relay_url") or "")
        for name, h in self.pool.items():
            relay = h["info"].get("relay")
            if relay and host and relay_host_of(relay) != host:
                continue
            step["uploads"].setdefault(name, {"id": f"{step['id']}/{name}", "state": "pending", "samples": None})

    def on_reports(self, name: str, lines: list[dict]):
        """Informes de un generador: al escalón abierto, con la hora del orquestador al recibirlos."""
        with self.lock:
            if not self.current or not lines:
                return
            step = self.steps[self.current]
            now_ms = int(time.time() * 1000)
            step["last_report_ms"] = now_ms
            try:
                with open(os.path.join(self.step_dir(step["id"]), "loadgen.jsonl"), "a") as f:
                    for line in lines:
                        f.write(json.dumps({"agent": name, "received_ms": now_ms, **line}) + "\n")
            except OSError as e:
                logger.warning(f"Carga: no se pudieron guardar los informes del escalón {step['id']}: {e}")

    # --- muestreadores ---

    def heartbeat(self, beat: HostBeat, ip: Optional[str]) -> dict:
        with self.lock:
            now = time.time()
            host = self.pool.get(beat.name)
            if host is not None and host["id"] not in (None, beat.agent_id) and now - host["seen"] < HOST_TIMEOUT_S:
                return {"busy": True, "uploads": [], "server_ms": int(now * 1000)}
            if host is None:
                host = self.pool[beat.name] = self.new_host()
                self.save_pool()
            if host["id"] != beat.agent_id:
                logger.info(f"Carga: muestreador del relay {beat.name} conectado ({beat.agent_id}, {ip})")
            host.update(id=beat.agent_id, seen=now, info=beat.info, ip=ip, offset_ms=beat.offset_ms, rtt_ms=beat.rtt_ms)
            uploads = []
            # Sin el desfase de su reloj todavía no puede traducir los tramos: se le piden en el siguiente latido
            if beat.offset_ms is not None:
                for step in self.steps.values():
                    up = step["uploads"].get(beat.name)
                    if not up or up["state"] not in ("pending", "receiving"):
                        continue
                    if now - step["ended_ms"] / 1000 > UPLOAD_EXPIRY_S:
                        up["state"] = "expired"
                        self.save_step(step)
                        continue
                    self.partial[up["id"]] = []
                    up["state"] = "receiving"
                    uploads.append({"id": up["id"], "step": step["id"], "from_ms": step["started_ms"], "to_ms": step["ended_ms"]})
            return {"busy": False, "uploads": uploads, "server_ms": int(now * 1000)}

    def upload(self, up: HostUpload) -> dict:
        with self.lock:
            sid, _, name = up.upload_id.partition("/")
            step = self.steps.get(sid)
            if step is None or name != up.name or up.name not in step["uploads"]:
                raise KeyError(up.upload_id)
            entry = step["uploads"][up.name]
            buf = self.partial.setdefault(up.upload_id, [])
            for s in up.samples:
                if isinstance(s.get("t_ms"), (int, float)):
                    buf.append({**s, "server_t_ms": round(s["t_ms"] + up.offset_ms)})
            if not up.last:
                return {"ok": True}
            samples = sorted(self.partial.pop(up.upload_id), key=lambda s: s["server_t_ms"])
            path = os.path.join(self.step_dir(sid), f"relay-{up.name}.jsonl")
            with open(path + ".part", "w") as f:
                for s in samples:
                    f.write(json.dumps(s) + "\n")
            os.replace(path + ".part", path)
            expected = max(1, round((step["ended_ms"] - step["started_ms"]) / 1000))
            entry.update(state="done", samples=len(samples), offset_ms=up.offset_ms, rtt_ms=up.rtt_ms,
                         received_ms=int(time.time() * 1000))
            step["relay"][up.name] = summarize(samples, expected)
            self.save_step(step)
            if up.name in self.pool:
                self.pool[up.name]["last_upload"] = {"step": sid, "samples": len(samples), "t_ms": entry["received_ms"]}
            logger.info(f"Carga: {len(samples)} muestras del relay ({up.name}) del escalón {sid}")
            return {"ok": True}

    def forget(self, name: str):
        with self.lock:
            host = self.pool.get(name)
            if host is None:
                raise KeyError(name)
            if host["id"] is not None and time.time() - host["seen"] < HOST_TIMEOUT_S:
                raise RuntimeError(f"{name} está conectado: ciérralo antes, o se volverá a anunciar")
            del self.pool[name]
            self.save_pool()

    # --- vista ---

    def view(self) -> dict:
        with self.lock:
            now = time.time()
            config_host = relay_host_of(self.load_config().get("relay_url") or "")
            hosts = []
            for name, h in sorted(self.pool.items()):
                relay = h["info"].get("relay")
                hosts.append({
                    "name": name, "connected": h["id"] is not None and now - h["seen"] < HOST_TIMEOUT_S,
                    "seen_ms": int(h["seen"] * 1000) or None, "ip": h["ip"], "info": h["info"],
                    "offset_ms": h["offset_ms"], "rtt_ms": h["rtt_ms"], "last_upload": h["last_upload"],
                    "matches": not relay or not config_host or relay_host_of(relay) == config_host,
                })
            steps = []
            for sid in sorted(self.steps, reverse=True)[:30]:
                s = self.steps[sid]
                steps.append({k: s.get(k) for k in ("id", "started_ms", "ended_ms", "target", "relay_url", "uploads", "relay", "interrupted")})
            return {"hosts": hosts, "steps": steps, "current": self.current, "timeout_s": HOST_TIMEOUT_S}

    def step(self, sid: str) -> dict:
        with self.lock:
            if sid not in self.steps:
                raise KeyError(sid)
            return self.steps[sid]

    def relay_samples(self, sid: str, name: str) -> list[dict]:
        if not NAME_RE.match(name):
            raise KeyError(name)
        path = os.path.join(self.step_dir(sid), f"relay-{name}.jsonl")
        try:
            with open(path) as f:
                return [json.loads(line) for line in f if line.strip()]
        except OSError:
            raise KeyError(f"{sid}/{name}")


relay_hosts = RelayHosts()
