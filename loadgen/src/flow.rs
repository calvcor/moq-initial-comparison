//! Un flujo: un espectador con su conexión, su catálogo y su calidad de vídeo (y el audio).

use std::sync::Arc;
use std::sync::atomic::Ordering::Relaxed;
use std::time::Duration;

use moq_net::track;
use moq_tokio::connection::Phase;
use rand::rngs::StdRng;

use crate::model::{self, Model, Rendition};
use crate::stats::Stats;

/// Lo común a todos los flujos
pub struct Shared {
	pub url: url::Url,
	pub broadcast: String,
	pub connect: moq_tokio::connect::Config,
	pub quic: moq_tokio::quic::Config,
	/// Cliente común con `--shared-socket`; si no, cada flujo crea el suyo (su socket UDP)
	pub shared: Option<moq_tokio::Client>,
	/// Modelo de calidades vigente; cambia en marcha por la línea de control
	pub policy: tokio::sync::watch::Receiver<Arc<Policy>>,
	pub audio: bool,
	pub max_delay: Duration,
	pub stats: Arc<Stats>,
}

/// Modelo de calidades y permanencia media (`None`: sin cambios)
pub struct Policy {
	/// Texto del modelo, tal como llegó
	pub quality: String,
	pub model: Model,
	pub dwell: Option<Duration>,
}

/// Resta un gauge al terminar, también si la tarea se aborta
struct Gauge<'a>(&'a std::sync::atomic::AtomicI64);
impl<'a> Gauge<'a> {
	fn inc(g: &'a std::sync::atomic::AtomicI64) -> Self {
		g.fetch_add(1, Relaxed);
		Self(g)
	}
}
impl Drop for Gauge<'_> {
	fn drop(&mut self) {
		self.0.fetch_sub(1, Relaxed);
	}
}

/// Igual, para la calidad que recibe el flujo
struct RenditionGauge {
	stats: Arc<Stats>,
	name: String,
}
impl Drop for RenditionGauge {
	fn drop(&mut self) {
		self.stats.rendition(&self.name, -1);
	}
}

pub async fn run(ctx: Arc<Shared>, id: u64, mut rng: StdRng) {
	let stats = ctx.stats.clone();
	let client = match &ctx.shared {
		Some(client) => client.clone(),
		None => match ctx.connect.clone().init(ctx.quic.clone()) {
			Ok(client) => client,
			Err(err) => {
				tracing::warn!(id, %err, "no se pudo crear el cliente");
				stats.total.connect_failures.fetch_add(1, Relaxed);
				return;
			}
		},
	};
	let origin = moq_tokio::origin::spawn();
	let connecting = client.with_subscriber(origin.clone()).connect(ctx.url.clone());

	// Estado de la conexión: sesiones establecidas, perdidas y fallos al conectar
	let monitor = {
		let stats = stats.clone();
		let monitor = connecting.monitor();
		tokio::spawn(async move {
			let mut observed = monitor.state();
			let mut connected: Option<Gauge> = None;
			let mut failures_seen = 0u64;
			loop {
				let serving = matches!(observed.phase, Phase::Connected { .. } | Phase::Migrating { .. });
				if serving && connected.is_none() {
					stats.total.connects.fetch_add(1, Relaxed);
					connected = Some(Gauge::inc(&stats.connected));
				} else if !serving && connected.is_some() {
					stats.total.disconnects.fetch_add(1, Relaxed);
					connected = None;
				}
				if let Phase::Connecting { failure: Some(_), .. } | Phase::Disconnected { failure: Some(_), .. } = &observed.phase {
					// Cada cambio de estado con fallo es un intento fallido
					failures_seen += 1;
					stats.total.connect_failures.fetch_add(1, Relaxed);
					tracing::debug!(id, failures_seen, phase = ?observed.phase, "fallo de conexión");
				}
				match monitor.state_changed(observed.revision).await {
					Ok(next) => observed = next,
					Err(_) => return,
				}
			}
		})
	};
	let _monitor = AbortOnDrop(monitor);

	if let Err(err) = watch(&ctx, id, &origin, &mut rng).await {
		stats.total.setup_failures.fetch_add(1, Relaxed);
		tracing::warn!(id, %err, "el flujo termina");
	}
	drop(connecting);
}

struct AbortOnDrop(tokio::task::JoinHandle<()>);
impl Drop for AbortOnDrop {
	fn drop(&mut self) {
		self.0.abort();
	}
}

/// Espera la emisión, lee su catálogo y sigue el modelo de calidades hasta que algo falle
async fn watch(ctx: &Shared, id: u64, origin: &moq_net::origin::Producer, rng: &mut StdRng) -> anyhow::Result<()> {
	let stats = &ctx.stats;
	let broadcast = origin
		.consume()
		.follow(ctx.broadcast.as_str(), None)?
		.available()
		.await?
		.ok_or_else(|| anyhow::anyhow!("la emisión ha cambiado de identidad"))?;

	let (renditions, audio) = catalog(&broadcast, ctx.max_delay).await?;
	stats.total.catalogs.fetch_add(1, Relaxed);
	let mut policy_rx = ctx.policy.clone();
	let mut policy = policy_rx.borrow_and_update().clone();
	policy.model.check(&renditions)?;
	tracing::debug!(id, ?renditions, ?audio, "catálogo");

	// El audio, durante toda la vida del flujo
	let _audio = match (ctx.audio, audio) {
		(true, Some(name)) => {
			let (broadcast, stats, delay) = (broadcast.clone(), ctx.stats.clone(), ctx.max_delay);
			Some(AbortOnDrop(tokio::spawn(async move {
				if let Err(err) = read_track(&broadcast, &name, Kind::Audio, &stats, delay, None).await {
					tracing::debug!(%err, "el audio termina");
				}
			})))
		}
		_ => None,
	};

	// Vídeo: una calidad cada vez; al cambiar, la nueva entra en su primer grupo y entonces se suelta la anterior
	let mut current = policy.model.pick(&renditions, rng).clone();
	let mut reader = spawn_video(ctx, &broadcast, &current, None);
	let mut control = true;
	loop {
		let wait = policy.dwell.map(|mean| model::dwell(mean, rng));
		let sleep = async {
			match wait {
				Some(d) => tokio::time::sleep(d).await,
				None => std::future::pending().await,
			}
		};
		tokio::select! {
			result = &mut reader.0 => {
				// El lector solo termina si la suscripción se cae: el flujo acaba y el agente lo repone
				return match result {
					Ok(Ok(())) => Err(anyhow::anyhow!("la pista {} ha terminado", current.track)),
					Ok(Err(err)) => Err(err),
					Err(err) => Err(err.into()),
				};
			}
			_ = sleep => {}
			// Modelo nuevo: se vuelve a sortear en el momento, para que el cambio se note enseguida
			changed = policy_rx.changed(), if control => {
				if changed.is_err() {
					control = false;
					continue;
				}
				let new = policy_rx.borrow_and_update().clone();
				if let Err(err) = new.model.check(&renditions) {
					// Una calidad que esta emisión no tiene: el flujo sigue con el modelo anterior
					stats.total.model_errors.fetch_add(1, Relaxed);
					tracing::warn!(id, %err, "modelo no aplicable");
					continue;
				}
				policy = new;
			}
		}
		// Sorteo: al acabar la permanencia o al llegar un modelo nuevo
		let next = policy.model.pick(&renditions, rng).clone();
		if next.track == current.track {
			continue;
		}
		let (first_tx, first_rx) = tokio::sync::oneshot::channel();
		let new = spawn_video(ctx, &broadcast, &next, Some(first_tx));
		// Si la nueva no llega a dar un grupo, se queda la anterior y el error de la nueva se cuenta al acabar
		if first_rx.await.is_ok() {
			stats.total.switches.fetch_add(1, Relaxed);
			reader = new;
			current = next;
		}
	}
}

fn spawn_video(
	ctx: &Shared,
	broadcast: &moq_net::broadcast::Consumer,
	rendition: &Rendition,
	first: Option<tokio::sync::oneshot::Sender<()>>,
) -> AbortOnDropResult {
	let (broadcast, stats, delay, name) = (broadcast.clone(), ctx.stats.clone(), ctx.max_delay, rendition.track.clone());
	AbortOnDropResult(tokio::spawn(async move { read_track(&broadcast, &name, Kind::Video, &stats, delay, first).await }))
}

struct AbortOnDropResult(tokio::task::JoinHandle<anyhow::Result<()>>);
impl Drop for AbortOnDropResult {
	fn drop(&mut self) {
		self.0.abort();
	}
}

fn live(max_delay: Duration) -> track::Subscription {
	track::Subscription::default().with_ranges([track::Range::from(track::Start::Live {
		min: Some(max_delay),
		max: Some(max_delay),
	})])
}

/// Lee el catálogo hang: las calidades de vídeo y la pista de audio
async fn catalog(broadcast: &moq_net::broadcast::Consumer, max_delay: Duration) -> anyhow::Result<(Vec<Rendition>, Option<String>)> {
	let mut track = broadcast.track(hang::catalog::Catalog::DEFAULT_NAME)?.subscribe(live(max_delay)).await?.ordered();
	loop {
		let Some(item) = track.next_item().await? else {
			anyhow::bail!("el catálogo ha terminado sin datos");
		};
		let track::Item::Group(mut group) = item else { continue };
		let Some(frame) = group.read_frame().await? else { continue };
		let catalog = hang::catalog::Catalog::<()>::from_slice(&frame.payload)?;
		let renditions: Vec<Rendition> = catalog
			.video
			.renditions
			.iter()
			.map(|(name, cfg)| Rendition { track: cfg.track.clone().unwrap_or_else(|| name.clone()), height: cfg.coded_height })
			.collect();
		anyhow::ensure!(!renditions.is_empty(), "el catálogo no tiene vídeo");
		let audio = catalog
			.audio
			.renditions
			.iter()
			.find(|(_, cfg)| cfg.enabled)
			.or_else(|| catalog.audio.renditions.iter().next())
			.map(|(name, cfg)| cfg.track.clone().unwrap_or_else(|| name.clone()));
		return Ok((renditions, audio));
	}
}

#[derive(Clone, Copy, PartialEq)]
enum Kind {
	Video,
	Audio,
}

/// Lee una pista en orden de grupos y lo descarta todo, contando. Solo termina si la suscripción se cae
async fn read_track(
	broadcast: &moq_net::broadcast::Consumer,
	name: &str,
	kind: Kind,
	stats: &Arc<Stats>,
	max_delay: Duration,
	mut first: Option<tokio::sync::oneshot::Sender<()>>,
) -> anyhow::Result<()> {
	let mut track = broadcast.track(name)?.subscribe(live(max_delay)).await?.ordered();
	let mut receiving: Option<(Gauge, RenditionGauge)> = None;
	let origin = kio::clock::origin().0;
	// El primer grupo de una suscripción (al unirse o al cambiar de calidad) llega de golpe desde la caché del relay:
	// su retraso es el de la unión, no el del reparto, y no entra en la medida
	let mut first_group = true;
	// El directo al suscribirse: el tiempo de medios más reciente que ha visto el proceso en cualquier pista de vídeo
	// (comparten reloj de medios). Lo anterior es historial de la unión: algunos relays entregan segundos de grupos
	// viejos antes de alcanzar el directo. Se cuenta aparte (`join_frames`) y no entra en el retraso; lo posterior es
	// directo y entra siempre, por mucho que tarde
	let edge = stats.newest_media();
	// Tiempo de medios más alto recibido en esta suscripción. Un frame por detrás es historial que el relay entrega
	// tarde (p. ej. un FETCH de unión contestado con grupos viejos): se cuenta aparte y no entra en el retraso
	let mut newest_media: Option<u128> = None;
	while let Some(item) = track.next_item().await? {
		let mut group = match item {
			track::Item::Group(group) => group,
			track::Item::Gap { .. } => {
				if kind == Kind::Video {
					stats.total.gaps.fetch_add(1, Relaxed);
				}
				continue;
			}
			_ => continue,
		};
		let mut ok = true;
		loop {
			match group.read_frame().await {
				Ok(Some(frame)) => {
					stats.total.bytes.fetch_add(frame.payload.len() as u64, Relaxed);
					match kind {
						Kind::Audio => {
							stats.total.audio_frames.fetch_add(1, Relaxed);
						}
						Kind::Video => {
							stats.total.video_frames.fetch_add(1, Relaxed);
							// Llegada (reloj monótono de este proceso) menos tiempo de medios: su variación es el retraso
							if let Ok(media) = frame.timestamp.as_micros() {
								if newest_media.is_some_and(|newest| media < newest) {
									stats.total.stale_frames.fetch_add(1, Relaxed);
								} else if edge.is_some_and(|edge| media < edge) {
									newest_media = Some(media);
									stats.total.join_frames.fetch_add(1, Relaxed);
								} else {
									newest_media = Some(media);
									stats.saw_media(media);
									// Sin directo conocido (el primer flujo del proceso), el primer grupo hace de unión
									if edge.is_some() || !first_group {
										let arrival = frame.created.saturating_duration_since(origin).as_micros() as i128;
										stats.delay((arrival - media as i128) as i64);
									}
								}
							}
						}
					}
				}
				Ok(None) => break,
				Err(err) => {
					ok = false;
					tracing::debug!(%err, "grupo a medias");
					break;
				}
			}
		}
		first_group = false;
		if kind == Kind::Video {
			if ok {
				stats.total.groups_complete.fetch_add(1, Relaxed);
			} else {
				stats.total.groups_failed.fetch_add(1, Relaxed);
			}
			if receiving.is_none() {
				stats.rendition(name, 1);
				receiving = Some((
					Gauge::inc(&stats.receiving),
					RenditionGauge { stats: stats.clone(), name: name.to_string() },
				));
				if let Some(tx) = first.take() {
					let _ = tx.send(());
				}
			}
		}
	}
	Ok(())
}
