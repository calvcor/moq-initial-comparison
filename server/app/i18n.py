"""Idioma de los textos que redacta el orquestador para la página: el análisis de una campaña (analysis.py) y las
comparaciones de dos pruebas (compare.py) y de dos campañas (campaign_versus.py). La página pide el suyo con
?lang=en (docs/measurement.md); por defecto, español, como siempre.

Cada texto va como t("español", "English"), resuelto con el idioma de la petición en curso (una variable de contexto,
fijada con `language()` alrededor del cálculo). Las constantes de módulo con texto usan `Localized`: un dict cuyos
valores (es, en) se resuelven al leerlos, así que `METRICS[key]["label"]` sigue funcionando igual en los dos idiomas.
No se traducen los eventos de las campañas ni los motivos de invalidez (se guardan como texto al ocurrir), ni los
mensajes de error de la API, salvo los del inspector de MoQ (INSPECT, abajo; sus rutas aceptan ?lang=en).
"""
from contextlib import contextmanager
from contextvars import ContextVar

LANGS = ("es", "en")
_LANG: ContextVar[str] = ContextVar("lang", default="es")


def current() -> str:
    return _LANG.get()


def t(es: str, en: str) -> str:
    """El texto en el idioma de la petición en curso."""
    return en if _LANG.get() == "en" else es


@contextmanager
def language(lang: str):
    """Fija el idioma mientras dura el bloque. Uno desconocido cuenta como español."""
    token = _LANG.set(lang if lang in LANGS else "es")
    try:
        yield
    finally:
        _LANG.reset(token)


def _resolve(value):
    return t(*value) if isinstance(value, tuple) and len(value) == 2 and all(isinstance(v, str) for v in value) else value


class Localized(dict):
    """Dict cuyos valores (es, en) se leen en el idioma de la petición (con [], get, values e items)."""

    def __getitem__(self, key):
        return _resolve(super().__getitem__(key))

    def get(self, key, default=None):
        return _resolve(super().get(key, default))

    def values(self):
        return [_resolve(v) for v in super().values()]

    def items(self):
        return [(k, _resolve(v)) for k, v in super().items()]


# Mensajes de la API del inspector de MoQ (inspector.py y /api/inspect* en main.py) que ve el usuario en su página
INSPECT = Localized({
    "campaign_active": ("Hay una campaña de medida en marcha, en pausa o en vista previa: termínala antes de pasar a modo inspección",
                        "A measurement campaign is running, paused or in preview: finish it before switching to inspection mode"),
    "load_active": ("La emisión está en modo carga: detén la fuente de carga antes de pasar a modo inspección",
                    "The stream is in load mode: stop the load source before switching to inspection mode"),
    "not_active": ("El inspector no está en marcha: pulsa Iniciar",
                   "The inspector is not running: press Start"),
    "inspect_active": ("La emisión está en modo inspección (página Inspector): detén el inspector antes",
                       "The stream is in inspection mode (Inspector page): stop the inspector first"),
    "no_relay": ("Falta el relay al que reenvía el tap", "The relay the tap forwards to is missing"),
    "no_version": ("No hay ninguna versión de moq-cli disponible: elige una de la lista",
                   "No moq-cli version is available: pick one from the list"),
    "not_downloaded": ("moq-cli {version} no está descargado: descárgalo antes ({state})",
                       "moq-cli {version} is not downloaded: download it first ({state})"),
    "unusable": ("moq-cli {version} no se puede usar como publicador: {problems}",
                 "moq-cli {version} cannot be used as the publisher: {problems}"),
    "no_format": ("moq-cli {version} no admite ningún formato de entrada por la entrada estándar",
                  "moq-cli {version} accepts no input format on standard input"),
    "format_unsupported": ("moq-cli {version} no admite el formato {format} (admite: {formats})",
                           "moq-cli {version} does not support the {format} format (supported: {formats})"),
    "connect_version_unsupported": ("moq-cli {version} no ofrece la versión de MoQ {connect_version} (ofrece: {versions})",
                                    "moq-cli {version} does not offer MoQ version {connect_version} (offers: {versions})"),
    "unknown_version": ("No hay ninguna release de moq-cli {version} para esta arquitectura",
                        "There is no moq-cli {version} release for this architecture"),
    "bad_version": ("La versión debe tener la forma x.y.z", "The version must look like x.y.z"),
    "tap_unreachable": ("El tap no responde: {error}", "The tap does not respond: {error}"),
})
