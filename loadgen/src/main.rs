//! moq-loadgen: espectadores vacíos para cargar un relay MoQ con la emisión del banco (docs/load-testing.md).
//!
//! Cada flujo es un espectador: su propio socket UDP y su propia conexión QUIC (WebTransport con `https://`, QUIC
//! directo con `moqt://`), que lee el catálogo de la emisión y se suscribe a una calidad de vídeo y al audio. Lee los
//! objetos, los cuenta y los descarta: no decodifica nada. La calidad la elige un modelo aleatorio declarado (fracción
//! de tiempo en cada calidad y permanencia exponencial). Cada segundo escribe una línea JSON con los contadores.
//!
//! El número de flujos se fija con `--flows` y se puede cambiar en marcha escribiendo otro número en la entrada
//! estándar (una línea por cambio): así lo controla el agente del trabajador.

mod flow;
mod model;
mod stats;

use std::io::Write;
use std::sync::Arc;
use std::time::Duration;

use anyhow::Context;
use clap::Parser;
use rand::{RngExt, SeedableRng};

#[derive(Parser, Debug, Clone)]
#[command(version, about = "Espectadores vacíos para cargar un relay MoQ")]
pub struct Args {
	/// URL del relay: `https://host[:puerto][/ruta]` (WebTransport) o `moqt://host[:puerto][/ruta]` (QUIC directo)
	#[arg(long)]
	pub url: url::Url,

	/// Ruta de la emisión (el namespace), p. ej. `testbed/load.hang`
	#[arg(long)]
	pub broadcast: String,

	/// Número de flujos (espectadores) al empezar; se cambia en marcha con una línea en la entrada estándar
	#[arg(long, default_value_t = 1)]
	pub flows: usize,

	/// Altas por segundo al subir (y bajas al bajar), para no provocar una avalancha de conexiones
	#[arg(long, default_value_t = 10.0)]
	pub ramp_per_s: f64,

	/// Modelo de calidades: fracción del tiempo en cada una, por altura (`1080=0.5,720=0.25,360=0.25`), por nombre de
	/// pista o `top`/`bottom`. Las fracciones se normalizan
	#[arg(long, default_value = "top=1")]
	pub quality: String,

	/// Permanencia media en una calidad, en segundos (exponencial); 0 = sin cambios
	#[arg(long, default_value_t = 20.0)]
	pub dwell_s: f64,

	/// Sin audio aunque la emisión lo tenga
	#[arg(long)]
	pub no_audio: bool,

	/// Semilla del modelo de calidades (cada flujo deriva la suya); sin ella, aleatoria y anotada en la salida
	#[arg(long)]
	pub seed: Option<u64>,

	/// Retraso máximo que tolera el suscriptor antes de saltarse grupos (como el presupuesto de un reproductor)
	#[arg(long, default_value_t = 2.0)]
	pub max_delay_s: f64,

	/// Versión de MoQ que se ofrece (solo esa)
	#[arg(long, default_value = "moq-transport-18")]
	pub version: String,

	/// Todas las conexiones en un único socket UDP. Por defecto cada flujo tiene el suyo, como clientes distintos: con un
	/// socket compartido el relay podría repartirlas a un mismo hilo por la tupla de direcciones
	#[arg(long)]
	pub shared_socket: bool,

	/// Duración en segundos; sin ella, hasta Ctrl+C o el fin de la entrada estándar con `--exit-on-eof`
	#[arg(long)]
	pub duration_s: Option<f64>,

	/// Termina al cerrarse la entrada estándar (el agente que lo lanzó ha muerto)
	#[arg(long)]
	pub exit_on_eof: bool,

	/// Intervalo de las líneas de estadísticas, en milisegundos
	#[arg(long, default_value_t = 1000)]
	pub report_ms: u64,

	/// Fichero de salida de las estadísticas (JSON por línea); sin él, la salida estándar
	#[arg(long)]
	pub output: Option<std::path::PathBuf>,
}

fn main() -> anyhow::Result<()> {
	tracing_subscriber::fmt()
		.with_writer(std::io::stderr)
		.with_env_filter(
			tracing_subscriber::EnvFilter::try_from_default_env().unwrap_or_else(|_| "warn,moq_loadgen=info".into()),
		)
		.init();
	let args = Args::parse();
	tokio::runtime::Builder::new_multi_thread()
		.enable_all()
		.build()?
		.block_on(run(args))
}

async fn run(args: Args) -> anyhow::Result<()> {
	moq_tokio::crypto::install_default();

	let version: moq_net::Version = args.version.parse().map_err(|e| anyhow::anyhow!("--version: {e}"))?;
	let model = Arc::new(model::Model::parse(&args.quality)?);
	let seed = args.seed.unwrap_or_else(|| rand::rng().random());
	let stats = Arc::new(stats::Stats::new());

	let mut connect = moq_tokio::connect::Config::default();
	connect.version = vec![version];
	let quic = moq_tokio::quic::Config::default();
	let shared = if args.shared_socket { Some(connect.clone().init(quic.clone())?) } else { None };

	let ctx = Arc::new(flow::Shared {
		url: args.url.clone(),
		broadcast: args.broadcast.clone(),
		connect,
		quic,
		shared,
		model,
		dwell: (args.dwell_s > 0.0).then(|| Duration::from_secs_f64(args.dwell_s)),
		audio: !args.no_audio,
		max_delay: Duration::from_secs_f64(args.max_delay_s),
		stats: stats.clone(),
	});

	// Cabecera: lo que hace falta para interpretar las líneas siguientes
	let mut out: Box<dyn Write + Send> = match &args.output {
		Some(path) => Box::new(std::fs::File::create(path).with_context(|| format!("{}", path.display()))?),
		None => Box::new(std::io::stdout()),
	};
	let header = serde_json::json!({
		"type": "start",
		"loadgen_version": env!("CARGO_PKG_VERSION"),
		"moq_net": "0.22.2",
		"url": args.url.as_str(),
		"broadcast": args.broadcast,
		"version": args.version,
		"quality": args.quality,
		"dwell_s": args.dwell_s,
		"audio": !args.no_audio,
		"seed": seed,
		"max_delay_s": args.max_delay_s,
		"shared_socket": args.shared_socket,
		"ramp_per_s": args.ramp_per_s,
		"pid": std::process::id(),
		"t_ms": stats::unix_ms(),
	});
	writeln!(out, "{header}")?;
	out.flush()?;

	// Objetivo de flujos: el inicial y los que lleguen por la entrada estándar
	let (target_tx, mut target_rx) = tokio::sync::watch::channel(args.flows);
	let (eof_tx, mut eof_rx) = tokio::sync::watch::channel(false);
	std::thread::spawn(move || {
		let stdin = std::io::stdin();
		let mut line = String::new();
		loop {
			line.clear();
			match stdin.read_line(&mut line) {
				Ok(0) | Err(_) => {
					let _ = eof_tx.send(true);
					return;
				}
				Ok(_) => {
					let text = line.trim().trim_start_matches("flows").trim();
					match text.parse::<usize>() {
						Ok(n) => {
							let _ = target_tx.send(n);
						}
						Err(_) if text.is_empty() => {}
						Err(_) => tracing::warn!(line = %line.trim(), "línea de control no reconocida (se espera un número)"),
					}
				}
			}
		}
	});

	// Informe periódico
	let report = {
		let stats = stats.clone();
		let every = Duration::from_millis(args.report_ms.max(100));
		let target = target_rx.clone();
		tokio::spawn(async move {
			let mut tick = tokio::time::interval(every);
			tick.tick().await;
			loop {
				tick.tick().await;
				let line = stats.report(*target.borrow());
				if writeln!(out, "{line}").and_then(|_| out.flush()).is_err() {
					return;
				}
			}
		})
	};

	// Reconciliación: altas y bajas hacia el objetivo, al ritmo fijado
	let step = Duration::from_secs_f64(1.0 / args.ramp_per_s.max(0.1));
	let mut flows: Vec<tokio::task::JoinHandle<()>> = Vec::new();
	let mut next_id: u64 = 0;
	let stop = async {
		match args.duration_s {
			Some(s) => tokio::time::sleep(Duration::from_secs_f64(s)).await,
			None => std::future::pending::<()>().await,
		}
	};
	tokio::pin!(stop);
	// Sin nadie que escriba en la entrada estándar el objetivo ya no cambia
	let mut control_open = true;
	loop {
		let target = *target_rx.borrow_and_update();
		stats.set_running(flows.len());
		if flows.len() < target {
			let id = next_id;
			next_id += 1;
			let flow_seed = seed ^ id.wrapping_mul(0x9E37_79B9_7F4A_7C15);
			let ctx = ctx.clone();
			flows.push(tokio::spawn(flow::run(ctx, id, rand::rngs::StdRng::seed_from_u64(flow_seed))));
		} else if flows.len() > target {
			// La baja más reciente primero: los flujos más antiguos conservan su historia
			if let Some(handle) = flows.pop() {
				handle.abort();
			}
		}
		let pending = flows.len() != target;
		tokio::select! {
			_ = &mut stop => break,
			_ = tokio::signal::ctrl_c() => break,
			changed = target_rx.changed(), if !pending && control_open => if changed.is_err() { control_open = false },
			_ = tokio::time::sleep(step), if pending => {}
			_ = eof_rx.changed(), if args.exit_on_eof => if *eof_rx.borrow() { break },
		}
	}

	for handle in flows.drain(..) {
		handle.abort();
	}
	stats.set_running(0);
	// Una última línea con lo que quede del intervalo
	tokio::time::sleep(Duration::from_millis(200)).await;
	report.abort();
	if let Some(client) = &ctx.shared {
		client.clone().close().await;
	}
	Ok(())
}
