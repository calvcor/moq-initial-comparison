"""Proceso del tap: el proxy (tap.py) con la captura (capture.py) y su API HTTP interna, que consulta el orquestador.

Rutas (puerto TAP_API_PORT, 8090 por defecto; solo en la red interna de Compose):
- GET  /health
- GET  /upstream, PUT /upstream {"relay_url": "https://relay:443"}: el relay al que se replican las sesiones nuevas
- GET  /sessions: resumen de cada sesión
- GET  /sessions/{id}: resumen, eventos de conexión y pistas
- GET  /sessions/{id}/messages?since=<seq>: mensajes de control
- GET  /sessions/{id}/objects?track=<alias>&group=<n>&limit=: cabeceras de objetos (con el contenido decodificado si se guardó)
- POST /sessions/{id}/capture?track=<alias>: guardar y decodificar el contenido del siguiente grupo de esa pista
- DELETE /sessions: olvidar las sesiones cerradas; con ?all=1, cerrar también las abiertas y empezar la captura de cero
"""
import asyncio
import logging
import os
from importlib import metadata

from aiohttp import web

import tap as tapmod
from capture import CaptureObserver

logger = logging.getLogger("tap.api")

# La versión que ve el panel de versiones: la de las bibliotecas que hacen el trabajo (el tap no tiene release propia)
VERSION = f"aioquic {metadata.version('aioquic')}, aiohttp {metadata.version('aiohttp')}"


def parse_alias(value: str):
    try:
        return int(value)
    except ValueError:
        return value  # las pistas de un fetch sin alias se llaman "fetch:<petición>"


def build_app(tap: tapmod.Tap, observer: CaptureObserver) -> web.Application:
    routes = web.RouteTableDef()

    def capture_or_404(request: web.Request):
        c = observer.captures.get(int(request.match_info["id"]))
        if c is None:
            raise web.HTTPNotFound(text="sesión desconocida")
        return c

    @routes.get("/health")
    async def health(_):
        return web.json_response({"ok": True, "version": VERSION, "upstream": tap.upstream,
                                  "sessions": len(observer.captures)})

    @routes.get("/upstream")
    async def get_upstream(_):
        return web.json_response({"relay_url": tap.upstream})

    @routes.put("/upstream")
    async def put_upstream(request: web.Request):
        body = await request.json()
        url = body.get("relay_url") or None
        # Solo cuentan el host y el puerto: con el relay, el tap habla el transporte del cliente (WebTransport o QUIC directo)
        tap.upstream = url
        logger.info(f"relay de las sesiones nuevas: {url}")
        return web.json_response({"relay_url": tap.upstream})

    @routes.get("/sessions")
    async def sessions(_):
        return web.json_response([observer.summary(c) for c in reversed(list(observer.captures.values()))])

    @routes.get("/sessions/{id}")
    async def session(request: web.Request):
        c = capture_or_404(request)
        return web.json_response({**observer.summary(c), "events": c.events, "tracks": observer.tracks(c)})

    @routes.get("/sessions/{id}/messages")
    async def messages(request: web.Request):
        c = capture_or_404(request)
        since = int(request.query.get("since", "0"))
        return web.json_response([m for m in c.messages if m["seq"] > since])

    @routes.get("/sessions/{id}/objects")
    async def objects(request: web.Request):
        c = capture_or_404(request)
        alias = parse_alias(request.query.get("track", ""))
        track = c.tracks.get(alias)
        if track is None:
            raise web.HTTPNotFound(text="pista desconocida")
        group = request.query.get("group")
        limit = int(request.query.get("limit", "500"))
        items = [o for o in track.objects if group is None or str(o["group"]) == group]
        return web.json_response(items[-limit:])

    @routes.post("/sessions/{id}/capture")
    async def capture_next(request: web.Request):
        c = capture_or_404(request)
        track = c.tracks.get(parse_alias(request.query.get("track", "")))
        if track is None:
            raise web.HTTPNotFound(text="pista desconocida")
        track.capture_next = True
        return web.json_response({"ok": True})

    @routes.delete("/sessions")
    async def forget(request: web.Request):
        if request.query.get("all") in ("1", "true"):
            # Reinicio: se cierran las sesiones abiertas (sus clientes vuelven a conectar y empiezan una sesión nueva)
            # y no se guarda nada de ninguna sesión anterior, aunque siga llegando algún evento suyo
            closed = 0
            for s in list(tap.sessions.values()):
                if not s.closed:
                    tapmod.close_session(tap, s, "tap", 0, "inspector reiniciado")
                    closed += 1
            tap.sessions.clear()
            observer.forget_before(tap.next_id())
            return web.json_response({"ok": True, "closed": closed})
        for sid in [sid for sid, c in observer.captures.items() if c.closed]:
            del observer.captures[sid]
        return web.json_response({"ok": True})

    app = web.Application()
    app.add_routes(routes)
    return app


async def main() -> None:
    logging.basicConfig(level=os.environ.get("TAP_LOG", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("quic").setLevel(logging.WARNING)
    observer = CaptureObserver()
    tap = tapmod.Tap(observer)
    await tapmod.start(tap)
    runner = web.AppRunner(build_app(tap, observer))
    await runner.setup()
    await web.TCPSite(runner, port=int(os.environ.get("TAP_API_PORT", "8090"))).start()
    logger.info("API del tap en 8090")
    await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
