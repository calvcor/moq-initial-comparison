"""Tap del inspector de MoQ: proxy WebTransport transparente entre un cliente (publicador o reproductor) y el relay.

Cada sesión WebTransport que llega se replica hacia el relay configurado (upstream), con la misma ruta y la misma lista
de protocolos ofrecidos; al cliente se le devuelve la respuesta del relay (su estado y el protocolo que elige). Después
se copian los streams (uni y bidireccionales) y los datagramas byte a byte en los dos sentidos, sin reinterpretarlos.
Lo que pasa se entrega a un observador (on_session/on_bytes), que es el que decodifica: el reenvío no depende de él.

También acepta MoQ sobre QUIC directo (moqt://, sin HTTP/3): el ALPN del cliente es la versión (moqt-18...). Ahí el tap
tiene que contestar al cliente antes de hablar con el relay, así que elige él: la primera versión que ofrezca el cliente,
y abre con el relay una conexión que ofrece solo esa. Si el relay no la admite, la sesión falla aunque el cliente
ofreciera otras que sí (con WebTransport elige el relay, como sin tap). El transporte con el relay es siempre el del
cliente: el host y el puerto salen de la URL del relay configurada, sea https:// o moqt://.
"""
import asyncio
import hashlib
import logging
import os
import ssl
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit

from aioquic.asyncio import connect, serve
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.h3.connection import H3_ALPN, H3Connection
from aioquic.h3.events import (DataReceived, DatagramReceived, H3Event, HeadersReceived, ResetReceived, StopReceived,
                               WebTransportStreamDataReceived)
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import stream_is_unidirectional
from aioquic.quic.events import (ConnectionTerminated, DatagramFrameReceived, ProtocolNegotiated, QuicEvent,
                                 StreamDataReceived, StreamReset, StopSendingReceived)
from aioquic import tls

logger = logging.getLogger("tap")

# Ajustes de HTTP/3 que anuncian WebTransport en las versiones del borrador posteriores a la 02 (aioquic solo anuncia
# SETTINGS_ENABLE_WEBTRANSPORT, la de la 02): SETTINGS_WT_MAX_SESSIONS de los borradores 07+ y de los últimos.
EXTRA_SETTINGS = {0xC671706A: 1, 0x14E9CD29: 1}


# ALPN que acepta el tap del lado del cliente: HTTP/3 (WebTransport) y cualquiera de MoQ sobre QUIC directo
SERVER_ALPN = [*H3_ALPN, "moqt-raw"]  # "moqt-raw" solo marca la lista: ver tap_negotiate
_negotiate = tls.negotiate
last_offered: list = []  # ALPN que ofreció el último cliente (el handshake y su evento van en la misma llamada)


def tap_negotiate(supported, offered, exc=None):
    """Elección del ALPN en el lado del cliente: HTTP/3 si lo ofrece; si no, su primera versión de MoQ."""
    if supported is not SERVER_ALPN or not offered:
        return _negotiate(supported, offered, exc)
    last_offered[:] = list(offered)
    for c in offered:
        if c in H3_ALPN:
            return c
    for c in offered:
        if c.startswith("moq"):
            return c
    return _negotiate(H3_ALPN, offered, exc)


tls.negotiate = tap_negotiate


class TapH3(H3Connection):
    """H3Connection que además anuncia los SETTINGS de WebTransport de los borradores recientes."""

    def _get_local_settings(self) -> dict[int, int]:
        settings = super()._get_local_settings()
        settings.update(EXTRA_SETTINGS)
        return settings


@dataclass
class Leg:
    """Un lado de una sesión: el cliente que llega al tap (down) o el relay (up)."""
    protocol: Optional[QuicConnectionProtocol] = None
    h3: Optional[H3Connection] = None  # None en QUIC directo
    session_id: Optional[int] = None


@dataclass
class Session:
    """Una sesión WebTransport replicada: el cliente, el relay y la correspondencia de streams entre ellos."""
    id: int
    path: str
    down: Leg = field(default_factory=Leg)
    up: Leg = field(default_factory=Leg)
    # stream del cliente -> stream del relay, y al revés
    down_to_up: dict = field(default_factory=dict)
    up_to_down: dict = field(default_factory=dict)
    closed: bool = False
    peer: Optional[str] = None  # IP del cliente
    raw: bool = False  # MoQ sobre QUIC directo (moqt://), sin WebTransport
    ready: bool = False  # en QUIC directo, hasta conectar con el relay se guarda lo que manda el cliente
    pending: list = field(default_factory=list)


class Observer:
    """Lo que el tap cuenta de cada sesión. Por defecto, al log; el decodificador lo sustituye."""

    def session(self, session: Session, event: str, info: dict) -> None:
        logger.info(f"sesión {session.id} {event} {info}")

    def stream_data(self, session: Session, direction: str, stream_id: int, uni: bool, data: bytes, end: bool) -> None:
        pass

    def datagram(self, session: Session, direction: str, data: bytes) -> None:
        pass


class Tap:
    def __init__(self, observer: Optional[Observer] = None):
        self.upstream: Optional[str] = os.environ.get("TAP_UPSTREAM") or None  # URL del relay real
        self.observer = observer or Observer()
        self.sessions: dict[int, Session] = {}
        self._next_id = 1
        self.verify_upstream = os.environ.get("TAP_UPSTREAM_INSECURE") != "1"

    def next_id(self) -> int:
        return self._next_id

    def new_session(self, path: str, peer: Optional[str] = None) -> Session:
        s = Session(id=self._next_id, path=path, peer=peer)
        self._next_id += 1
        self.sessions[s.id] = s
        return s


def peer_ip(proto: QuicConnectionProtocol) -> Optional[str]:
    try:
        addr = proto._quic._network_paths[0].addr[0]
        return addr[7:] if addr.startswith("::ffff:") else addr
    except Exception:
        return None


class DownProtocol(QuicConnectionProtocol):
    """Conexión de un cliente con el tap."""

    tap: Tap  # lo asigna create_protocol

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.h3: Optional[H3Connection] = None
        self.sessions: dict[int, Session] = {}  # stream del CONNECT -> sesión
        self.raw: Optional[Session] = None  # la sesión de QUIC directo (una por conexión)

    def quic_event_received(self, event: QuicEvent) -> None:
        if isinstance(event, ProtocolNegotiated) and event.alpn_protocol in H3_ALPN:
            self.h3 = TapH3(self._quic, enable_webtransport=True)
        elif isinstance(event, ProtocolNegotiated) and event.alpn_protocol:
            s = self.raw = self.tap.new_session("", peer_ip(self))
            s.raw = True
            s.down = Leg(protocol=self)
            self.sessions[-1] = s
            asyncio.ensure_future(open_raw_session(self.tap, self, s, event.alpn_protocol, list(last_offered)))
        elif self.raw is not None and isinstance(event, StreamDataReceived):
            raw_input(self.tap, self.raw, ("stream", event.stream_id, event.data, event.end_stream))
        elif self.raw is not None and isinstance(event, DatagramFrameReceived):
            raw_input(self.tap, self.raw, ("datagram", event.data))
        elif isinstance(event, ConnectionTerminated):
            for s in list(self.sessions.values()):
                close_session(self.tap, s, "cliente", event.error_code, event.reason_phrase)
        elif isinstance(event, StreamReset) and event.stream_id in self.sessions:
            close_session(self.tap, self.sessions.pop(event.stream_id), "cliente", event.error_code, "reset")
        elif isinstance(event, (StreamReset, StopSendingReceived)):
            forward_reset(self.tap, self, event)
        if self.h3 is not None:
            for h3_event in self.h3.handle_event(event):
                self.h3_event_received(h3_event)

    def h3_event_received(self, event: H3Event) -> None:
        if isinstance(event, HeadersReceived):
            headers = dict(event.headers)
            if headers.get(b":method") == b"CONNECT" and headers.get(b":protocol") == b"webtransport":
                asyncio.ensure_future(open_session(self.tap, self, event.stream_id, event.headers))
            else:
                self.h3.send_headers(event.stream_id, [(b":status", b"404")], end_stream=True)
                self.transmit()
        elif isinstance(event, DataReceived) and event.stream_id in self.sessions:
            # El stream del CONNECT: cápsulas (CLOSE_WEBTRANSPORT_SESSION...) y su fin, que cierra la sesión aunque la
            # conexión QUIC siga abierta (el navegador la reutiliza)
            if event.stream_ended:
                close_session(self.tap, self.sessions.pop(event.stream_id), "cliente", 0, "session closed")
        elif isinstance(event, WebTransportStreamDataReceived):
            s = self.sessions.get(event.session_id)
            if s:
                relay_stream(self.tap, s, "down", event.stream_id, event.data, event.stream_ended)
        elif isinstance(event, DatagramReceived):
            s = self.sessions.get(event.stream_id)
            if s and s.up.h3:
                self.tap.observer.datagram(s, "down", event.data)
                s.up.h3.send_datagram(s.up.session_id, event.data)
                s.up.protocol.transmit()


def raw_input(tap: Tap, s: Session, item: tuple) -> None:
    """Lo que manda un cliente de QUIC directo: al relay, o a la cola si aún no hay conexión con él."""
    if not s.ready:
        s.pending.append(item)
        return
    if item[0] == "stream":
        relay_stream(tap, s, "down", *item[1:])
    else:
        tap.observer.datagram(s, "down", item[1])
        s.up.protocol._quic.send_datagram_frame(item[1])
        s.up.protocol.transmit()


class RawUpProtocol(QuicConnectionProtocol):
    """Conexión de QUIC directo del tap con el relay."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.session: Optional[Session] = None
        self.tap: Optional[Tap] = None

    def quic_event_received(self, event: QuicEvent) -> None:
        s = self.session
        if s is None:
            return
        if isinstance(event, StreamDataReceived):
            relay_stream(self.tap, s, "up", event.stream_id, event.data, event.end_stream)
        elif isinstance(event, DatagramFrameReceived):
            self.tap.observer.datagram(s, "up", event.data)
            s.down.protocol._quic.send_datagram_frame(event.data)
            s.down.protocol.transmit()
        elif isinstance(event, (StreamReset, StopSendingReceived)):
            forward_reset(self.tap, self, event)
        elif isinstance(event, ConnectionTerminated):
            close_session(self.tap, s, "relay", event.error_code, event.reason_phrase)


async def open_raw_session(tap: Tap, down: DownProtocol, s: Session, alpn: str, offered: list) -> None:
    """Cliente de QUIC directo: conexión con el relay con el mismo ALPN que se le aceptó al cliente."""
    tap.observer.session(s, "connect", {"transport": "quic", "alpn": alpn, "offered": offered})
    if not tap.upstream:
        tap.observer.session(s, "error", {"reason": "sin relay configurado"})
        down.close(error_code=0x10, reason_phrase="no upstream")
        return
    up_url = urlsplit(tap.upstream)
    host, port = up_url.hostname, up_url.port or 443
    config = QuicConfiguration(is_client=True, alpn_protocols=[alpn], max_datagram_frame_size=65536, server_name=host)
    if not tap.verify_upstream:
        config.verify_mode = ssl.CERT_NONE
    try:
        tap.observer.session(s, "upstream-connect", {"url": f"moqt://{host}:{port}", "alpn": [alpn]})
        async with connect(host, port, configuration=config, create_protocol=RawUpProtocol,
                           wait_connected=True) as up:
            up.session, up.tap = s, tap
            s.up = Leg(protocol=up)
            tap.observer.session(s, "upstream-response", {"alpn": up._quic.tls.alpn_negotiated})
            s.ready = True
            for item in s.pending:
                raw_input(tap, s, item)
            s.pending.clear()
            await up.wait_closed()
    except Exception as e:
        tap.observer.session(s, "error", {"reason": repr(e)})
        try:
            down.close(error_code=0x10, reason_phrase="upstream failed")
        except Exception:
            pass
    finally:
        close_session(tap, s, "tap", 0, "")


class UpProtocol(QuicConnectionProtocol):
    """Conexión del tap con el relay, una por sesión."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.h3 = TapH3(self._quic, enable_webtransport=True)
        self.session: Optional[Session] = None
        self.tap: Optional[Tap] = None
        self.response: asyncio.Future = asyncio.get_event_loop().create_future()

    def quic_event_received(self, event: QuicEvent) -> None:
        if isinstance(event, ConnectionTerminated):
            if not self.response.done():
                self.response.set_exception(ConnectionError(f"el relay cerró la conexión: {event.reason_phrase}"))
            if self.session:
                close_session(self.tap, self.session, "relay", event.error_code, event.reason_phrase)
        elif isinstance(event, (StreamReset, StopSendingReceived)) and self.session:
            forward_reset(self.tap, self, event)
        for h3_event in self.h3.handle_event(event):
            self.h3_event_received(h3_event)

    def h3_event_received(self, event: H3Event) -> None:
        s = self.session
        if isinstance(event, HeadersReceived) and s and event.stream_id == s.up.session_id:
            if not self.response.done():
                self.response.set_result(event.headers)
        elif isinstance(event, DataReceived) and s and event.stream_id == s.up.session_id and event.stream_ended:
            close_session(self.tap, s, "relay", 0, "session closed")
        elif isinstance(event, WebTransportStreamDataReceived) and s:
            relay_stream(self.tap, s, "up", event.stream_id, event.data, event.stream_ended)
        elif isinstance(event, DatagramReceived) and s and s.down.h3:
            self.tap.observer.datagram(s, "up", event.data)
            s.down.h3.send_datagram(s.down.session_id, event.data)
            s.down.protocol.transmit()


def header_list(headers) -> list[tuple[str, str]]:
    return [(k.decode(errors="replace"), v.decode(errors="replace")) for k, v in headers]


async def open_session(tap: Tap, down: DownProtocol, stream_id: int, headers) -> None:
    """CONNECT de un cliente: abre la misma sesión con el relay y le devuelve su respuesta."""
    request = dict(headers)
    path = request.get(b":path", b"/").decode()
    s = tap.new_session(path, peer_ip(down))
    s.down = Leg(protocol=down, h3=down.h3, session_id=stream_id)
    down.sessions[stream_id] = s
    tap.observer.session(s, "connect", {"headers": header_list(headers)})

    def reply(status: bytes, extra=()) -> None:
        down.h3.send_headers(stream_id, [(b":status", status), *extra], end_stream=status != b"200")
        down.transmit()

    if not tap.upstream:
        tap.observer.session(s, "error", {"reason": "sin relay configurado"})
        return reply(b"502")
    up_url = urlsplit(tap.upstream)
    host, port = up_url.hostname, up_url.port or 443
    config = QuicConfiguration(is_client=True, alpn_protocols=H3_ALPN, max_datagram_frame_size=65536,
                               server_name=host)
    if not tap.verify_upstream:
        config.verify_mode = ssl.CERT_NONE
    try:
        async with connect(host, port, configuration=config, create_protocol=UpProtocol, wait_connected=True) as up:
            up.session, up.tap = s, tap
            # La ruta del cliente va tal cual: el relay le da el significado que le dé (prefijo de namespace, nada...)
            up_path = (up_url.path.rstrip("/") + path) if up_url.path not in ("", "/") else path
            # Algunos servidores rechazan un CONNECT extendido antes de sus SETTINGS
            for _ in range(100):
                if up.h3.received_settings is not None:
                    break
                await asyncio.sleep(0.01)
            up_stream = up._quic.get_next_available_stream_id()
            forwarded = [(b":method", b"CONNECT"), (b":scheme", b"https"), (b":authority", f"{host}:{port}".encode()),
                         (b":path", up_path.encode()), (b":protocol", b"webtransport")]
            forwarded += [(k, v) for k, v in headers if not k.startswith(b":") and k not in (b"host",)]
            s.up = Leg(protocol=up, h3=up.h3, session_id=up_stream)
            up.h3.send_headers(up_stream, forwarded)
            up.transmit()
            tap.observer.session(s, "upstream-connect", {"url": f"https://{host}:{port}{up_path}",
                                                         "headers": header_list(forwarded)})
            response = await asyncio.wait_for(up.response, timeout=10)
            tap.observer.session(s, "upstream-response", {"headers": header_list(response)})
            status = dict(response).get(b":status", b"502")
            reply(status, [(k, v) for k, v in response if not k.startswith(b":")])
            if status != b"200":
                return
            await up.wait_closed()
    except Exception as e:
        tap.observer.session(s, "error", {"reason": repr(e)})
        if not s.up.session_id or s.closed:
            try:
                reply(b"502")
            except Exception:
                pass
    finally:
        close_session(tap, s, "tap", 0, "")


def relay_stream(tap: Tap, s: Session, direction: str, stream_id: int, data: bytes, end: bool) -> None:
    """Copia datos de un stream de un lado al stream correspondiente del otro, creándolo si es nuevo."""
    src, dst = (s.down, s.up) if direction == "down" else (s.up, s.down)
    mapping, back = (s.down_to_up, s.up_to_down) if direction == "down" else (s.up_to_down, s.down_to_up)
    if dst.protocol is None or (dst.h3 is None and not s.raw) or s.closed:
        return
    uni = stream_is_unidirectional(stream_id)
    target = mapping.get(stream_id)
    if target is None:
        if s.raw:
            target = dst.protocol._quic.get_next_available_stream_id(is_unidirectional=uni)
        else:
            target = dst.h3.create_webtransport_stream(dst.session_id, is_unidirectional=uni)
        mapping[stream_id] = target
        back[target] = stream_id
    tap.observer.stream_data(s, direction, stream_id, uni, data, end)
    dst.protocol._quic.send_stream_data(target, data, end)
    dst.protocol.transmit()


def forward_reset(tap: Tap, proto: QuicConnectionProtocol, event) -> None:
    """Un RESET_STREAM o STOP_SENDING de un lado se repite en el stream correspondiente del otro."""
    for s in list(tap.sessions.values()):
        if proto is s.down.protocol:
            mapping, dst = s.down_to_up, s.up
        elif proto is s.up.protocol:
            mapping, dst = s.up_to_down, s.down
        else:
            continue
        target = mapping.get(event.stream_id)
        if target is None or dst.protocol is None:
            continue
        try:
            if isinstance(event, StreamReset):
                dst.protocol._quic.reset_stream(target, event.error_code)
            else:
                dst.protocol._quic.stop_stream(target, event.error_code)
            dst.protocol.transmit()
        except Exception:
            pass
        tap.observer.session(s, "reset" if isinstance(event, StreamReset) else "stop-sending",
                             {"stream": event.stream_id, "code": event.error_code})


def close_session(tap: Tap, s: Session, by: str, code: int, reason: str) -> None:
    if s.closed:
        return
    s.closed = True
    tap.observer.session(s, "closed", {"by": by, "code": code, "reason": reason})
    for leg in (s.down, s.up):
        if leg.protocol is None:
            continue
        try:
            if leg is s.up or s.raw:
                leg.protocol.close()
            else:
                # Al cliente se le cierra solo la sesión (el stream del CONNECT); la conexión QUIC puede tener otras
                leg.protocol._quic.send_stream_data(leg.session_id, b"", end_stream=True)
                leg.protocol.transmit()
        except Exception:
            pass


def cert_fingerprint(cert_path: str) -> str:
    """SHA-256 del certificado (DER) en hex: lo que el navegador fija con serverCertificateHashes."""
    with open(cert_path) as f:
        der = ssl.PEM_cert_to_DER_cert(f.read())
    return hashlib.sha256(der).hexdigest()


async def serve_fingerprint(port: int, fingerprint: str) -> None:
    """GET /certificate.sha256 por TCP en el mismo puerto: sin certificado de confianza (en local), los clientes de
    moq-dev con una URL http:// piden aquí la huella del certificado autofirmado y lo fijan."""
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            ok = request.split(b" ", 2)[1:2] == [b"/certificate.sha256"]
            body = fingerprint.encode() if ok else b"not found"
            writer.write(b"HTTP/1.1 " + (b"200 OK" if ok else b"404 Not Found") + b"\r\n"
                         b"Content-Type: text/plain\r\nAccess-Control-Allow-Origin: *\r\nCache-Control: no-store\r\n"
                         b"Content-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    await asyncio.start_server(handle, host=None, port=port)


async def start(tap: Tap) -> None:
    """Arranca el proxy (QUIC/WebTransport en TAP_PORT) y, si TAP_FINGERPRINT=1, la huella por TCP en el mismo puerto.

    El certificado: el de SERVER_HOST si lo hay (TAP_CERT/TAP_KEY); si no, el autofirmado que genera entrypoint.sh.
    """
    cert, key = os.environ.get("TAP_CERT", "/tap/cert.pem"), os.environ.get("TAP_KEY", "/tap/key.pem")
    config = QuicConfiguration(is_client=False, alpn_protocols=SERVER_ALPN, max_datagram_frame_size=65536)
    config.load_cert_chain(cert, key)
    port = int(os.environ.get("TAP_PORT", "4434"))
    if os.environ.get("TAP_FINGERPRINT") == "1":
        await serve_fingerprint(port, cert_fingerprint(cert))

    def create(*args, **kwargs):
        p = DownProtocol(*args, **kwargs)
        p.tap = tap
        return p

    await serve("::", port, configuration=config, create_protocol=create)
    logger.info(f"tap escuchando en {port}/udp; relay: {tap.upstream}")


async def main() -> None:
    logging.basicConfig(level=os.environ.get("TAP_LOG", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    # El log de aioquic por paquete (CRYPTO duplicado, resets...) tapa lo del tap
    logging.getLogger("quic").setLevel(logging.WARNING)
    await start(Tap())
    await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
