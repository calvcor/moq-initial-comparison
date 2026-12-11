import React, { useState } from 'react';
import { Eye, EyeOff } from 'lucide-react';
import { lang, t } from '../lib/i18n';

// Previsualización de la emisión de carga (docs/load-testing.md). El reproductor no es el de la comparación: es la
// página aparte /load-preview/ (web/load-preview/), con un @moq/watch publicado de la familia de los relays externos,
// abierta en un iframe. moq-cli numera los objetos con su instante dentro del grupo (extensión de timestamps de moq-dev)
// y el @moq/watch de la comparación (c19c723) solo acepta identificadores consecutivos por moq-transport: con los relays
// que no hablan moq-lite, solo mostraba el primer frame de cada grupo. Es un suscriptor más del relay, así que no se
// abre sola: solo mientras se mira. No mide latencia glass-to-glass.

/**
 * streamId: identificador de la emisión de carga (stream_id de /api/load), que cambia cada vez que arranca su publicador
 * (Iniciar, o el supervisor al relanzarla). Al cambiar, el reproductor se abre de nuevo, con sus contadores a cero.
 */
export const LoadPreview: React.FC<{ relayUrl: string; namespace: string; streamId: number }> = ({
  relayUrl,
  namespace,
  streamId,
}) => {
  const [open, setOpen] = useState(false);

  // Solo WebTransport: el navegador no abre QUIC directo (moqt://)
  const browsable = relayUrl.startsWith('https://');
  const src = `/load-preview/?${new URLSearchParams({ relay: relayUrl, name: namespace, lang: lang === 'en' ? 'en' : 'es' })}`;

  return (
    <section className="rounded-xl border border-slate-800 bg-slate-900/60 p-5 space-y-3">
      <div className="flex items-center justify-between gap-3">
        <div>
          <h3 className="text-sm font-semibold text-white">{t('Previsualización', 'Preview')}</h3>
          <p className="text-[11px] text-slate-500">
            {t(
              'Un @moq/watch publicado, de la familia de los relays externos (no el de la comparación), suscrito al namespace a través del relay. Es un suscriptor más del relay: ciérrala durante las medidas.',
              'A published @moq/watch, of the same family as the external relays (not the comparison’s), subscribed to the namespace through the relay. It is one more subscriber of the relay: close it during measurements.',
            )}
          </p>
        </div>
        <button
          type="button"
          disabled={!browsable && !open}
          onClick={() => setOpen((v) => !v)}
          className="flex items-center gap-2 rounded-lg border border-slate-700 bg-slate-800 px-3 py-2 text-xs text-slate-200 hover:bg-slate-700 disabled:opacity-40"
        >
          {open ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
          {open ? t('Cerrar', 'Close') : t('Abrir', 'Open')}
        </button>
      </div>
      {!browsable && (
        <p className="text-[11px] text-amber-400">
          {t(
            'Solo con un relay https:// (WebTransport): el navegador no abre QUIC directo.',
            'Only with an https:// relay (WebTransport): the browser does not open raw QUIC.',
          )}
        </p>
      )}
      {open && (
        <>
          <iframe
            key={`${streamId}|${src}`}
            src={src}
            title={t('Previsualización de la emisión de carga', 'Load stream preview')}
            allow="autoplay; fullscreen"
            className="w-full aspect-[16/10] rounded-lg border-0 bg-black"
          />
          <p className="text-[11px] text-slate-500">
            {t(
              'La calidad y las estadísticas del reproductor, en sus propios controles. El timestamp es el del último frame decodificado; en directo debe avanzar. Al reiniciarse la fuente, el reproductor se abre de nuevo y los contadores vuelven a cero. En la consola del iframe, window.loadPreviewPlayer.',
              'Rendition and player statistics, in its own controls. The timestamp is that of the last decoded frame; live, it must advance. When the source restarts, the player reopens and its counters start from zero. In the iframe console, window.loadPreviewPlayer.',
            )}
          </p>
        </>
      )}
    </section>
  );
};
