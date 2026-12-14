//! Contadores del proceso y línea JSON por intervalo.

use std::collections::BTreeMap;
use std::sync::Mutex;
use std::sync::atomic::{AtomicI64, AtomicU64, Ordering::Relaxed};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

pub fn unix_ms() -> u64 {
	SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_millis() as u64).unwrap_or(0)
}

#[derive(Default)]
pub struct Counters {
	/// Sesiones establecidas (también las reconexiones) y perdidas
	pub connects: AtomicU64,
	pub disconnects: AtomicU64,
	/// Fallos al establecer la sesión (cada intento fallido)
	pub connect_failures: AtomicU64,
	/// Fallos tras conectar: emisión no encontrada, catálogo ilegible, suscripción rechazada
	pub setup_failures: AtomicU64,
	pub bytes: AtomicU64,
	pub video_frames: AtomicU64,
	pub audio_frames: AtomicU64,
	/// Grupos de vídeo leídos enteros y grupos que el relay dejó a medias
	pub groups_complete: AtomicU64,
	pub groups_failed: AtomicU64,
	/// Saltos: grupos que el suscriptor dio por perdidos (por llegar tarde o no llegar)
	pub gaps: AtomicU64,
	pub switches: AtomicU64,
	pub catalogs: AtomicU64,
	/// Frames de vídeo con tiempo de medios anterior a otro ya recibido en su suscripción (historial entregado tarde)
	pub stale_frames: AtomicU64,
	/// Frames de vídeo anteriores al directo al suscribirse: historial de la unión
	pub join_frames: AtomicU64,
	/// Flujos que han terminado y se han repuesto
	pub flow_ends: AtomicU64,
	/// Modelos de calidades que un flujo no pudo aplicar (calidad que la emisión no tiene)
	pub model_errors: AtomicU64,
	/// Líneas de control no válidas
	pub control_errors: AtomicU64,
}

pub struct Stats {
	pub total: Counters,
	/// Gauges
	pub connected: AtomicI64,
	/// Flujos que reciben vídeo (han leído al menos un grupo de su calidad actual)
	pub receiving: AtomicI64,
	running: AtomicI64,
	renditions: Mutex<BTreeMap<String, i64>>,
	/// Retraso bruto de cada frame de vídeo del intervalo: llegada (reloj monótono del proceso) menos tiempo de medios,
	/// en µs. Solo su variación tiene sentido; el mínimo del proceso hace de referencia
	delays: Mutex<Vec<i64>>,
	delay_min: AtomicI64,
	newest_media: AtomicU64,
	last: Mutex<Last>,
	started: Instant,
}

struct Last {
	at: Instant,
	bytes: u64,
	video_frames: u64,
	cpu_s: f64,
	counters: [u64; 15],
}

impl Stats {
	pub fn new() -> Self {
		Self {
			total: Counters::default(),
			connected: AtomicI64::new(0),
			receiving: AtomicI64::new(0),
			running: AtomicI64::new(0),
			renditions: Mutex::new(BTreeMap::new()),
			delays: Mutex::new(Vec::new()),
			delay_min: AtomicI64::new(i64::MAX),
			newest_media: AtomicU64::new(0),
			last: Mutex::new(Last { at: Instant::now(), bytes: 0, video_frames: 0, cpu_s: cpu_seconds(), counters: [0; 15] }),
			started: Instant::now(),
		}
	}

	pub fn set_running(&self, n: usize) {
		self.running.store(n as i64, Relaxed);
	}

	pub fn rendition(&self, name: &str, delta: i64) {
		let mut map = self.renditions.lock().unwrap();
		let v = map.entry(name.to_string()).or_default();
		*v += delta;
		if *v == 0 {
			map.remove(name);
		}
	}

	/// El tiempo de medios más reciente recibido en directo, en µs
	pub fn newest_media(&self) -> Option<u128> {
		match self.newest_media.load(Relaxed) {
			0 => None,
			v => Some(v as u128),
		}
	}

	pub fn saw_media(&self, media_us: u128) {
		self.newest_media.fetch_max(media_us.min(u64::MAX as u128) as u64, Relaxed);
	}

	pub fn delay(&self, raw_us: i64) {
		self.delay_min.fetch_min(raw_us, Relaxed);
		self.delays.lock().unwrap().push(raw_us);
	}

	fn counters(&self) -> [u64; 15] {
		let c = &self.total;
		[
			c.connects.load(Relaxed),
			c.disconnects.load(Relaxed),
			c.connect_failures.load(Relaxed),
			c.setup_failures.load(Relaxed),
			c.audio_frames.load(Relaxed),
			c.groups_complete.load(Relaxed),
			c.groups_failed.load(Relaxed),
			c.gaps.load(Relaxed),
			c.switches.load(Relaxed),
			c.catalogs.load(Relaxed),
			c.stale_frames.load(Relaxed),
			c.join_frames.load(Relaxed),
			c.flow_ends.load(Relaxed),
			c.model_errors.load(Relaxed),
			c.control_errors.load(Relaxed),
		]
	}

	/// Línea JSON del intervalo desde la anterior. Los contadores van por intervalo y también acumulados (`*_total`)
	pub fn report(&self, target: usize, policy: &crate::flow::Policy) -> serde_json::Value {
		let now = Instant::now();
		let bytes = self.total.bytes.load(Relaxed);
		let video_frames = self.total.video_frames.load(Relaxed);
		let counters = self.counters();
		let cpu_s = cpu_seconds();
		let mut last = self.last.lock().unwrap();
		let secs = now.duration_since(last.at).as_secs_f64().max(1e-3);
		let delta = |i: usize| counters[i] - last.counters[i];

		let mut delays = std::mem::take(&mut *self.delays.lock().unwrap());
		let min = self.delay_min.load(Relaxed);
		let delay = if delays.is_empty() {
			serde_json::Value::Null
		} else {
			delays.sort_unstable();
			let at = |q: f64| (delays[((delays.len() - 1) as f64 * q).round() as usize] - min) as f64 / 1000.0;
			serde_json::json!({ "p50": at(0.5), "p95": at(0.95), "max": at(1.0), "n": delays.len() })
		};
		let receiving = self.receiving.load(Relaxed);
		let frames = video_frames - last.video_frames;

		let line = serde_json::json!({
			"type": "stats",
			"t_ms": unix_ms(),
			"elapsed_s": (now - self.started).as_secs_f64(),
			"interval_s": secs,
			"flows_target": target,
			"flows_running": self.running.load(Relaxed),
			"connected": self.connected.load(Relaxed),
			"receiving": receiving,
			"renditions": *self.renditions.lock().unwrap(),
			"kbps": (bytes - last.bytes) as f64 * 8.0 / 1000.0 / secs,
			"video_fps": frames as f64 / secs,
			"video_fps_per_receiving": if receiving > 0 { serde_json::json!(frames as f64 / secs / receiving as f64) } else { serde_json::Value::Null },
			"audio_frames": delta(4),
			"groups_complete": delta(5),
			"groups_failed": delta(6),
			"gaps": delta(7),
			"switches": delta(8),
			"stale_frames": delta(10),
			"join_frames": delta(11),
			"flow_ends": delta(12),
			"model_errors": delta(13),
			"control_errors": delta(14),
			"quality": policy.quality,
			"dwell_s": policy.dwell.map_or(0.0, |d| d.as_secs_f64()),
			"connects": delta(0),
			"disconnects": delta(1),
			"connect_failures": delta(2),
			"setup_failures": delta(3),
			"delay_rel_ms": delay,
			"delay_min_raw_us": if min == i64::MAX { serde_json::Value::Null } else { serde_json::json!(min) },
			"cpu_pct": (cpu_s - last.cpu_s) / secs * 100.0,
			"rss_mb": rss_mb(),
			"bytes_total": bytes,
			"connects_total": counters[0],
			"disconnects_total": counters[1],
			"connect_failures_total": counters[2],
			"setup_failures_total": counters[3],
			"gaps_total": counters[7],
		});
		*last = Last { at: now, bytes, video_frames, cpu_s, counters };
		line
	}
}

/// CPU del proceso (usuario y sistema), en segundos acumulados
fn cpu_seconds() -> f64 {
	let mut usage = std::mem::MaybeUninit::<libc::rusage>::zeroed();
	// SAFETY: getrusage rellena la estructura entera
	if unsafe { libc::getrusage(libc::RUSAGE_SELF, usage.as_mut_ptr()) } != 0 {
		return 0.0;
	}
	let usage = unsafe { usage.assume_init() };
	let tv = |t: libc::timeval| t.tv_sec as f64 + t.tv_usec as f64 / 1e6;
	tv(usage.ru_utime) + tv(usage.ru_stime)
}

/// Memoria residente actual en Linux; en otros sistemas, la máxima alcanzada
fn rss_mb() -> Option<f64> {
	#[cfg(target_os = "linux")]
	{
		let statm = std::fs::read_to_string("/proc/self/statm").ok()?;
		let pages: f64 = statm.split_whitespace().nth(1)?.parse().ok()?;
		let page = unsafe { libc::sysconf(libc::_SC_PAGESIZE) } as f64;
		Some(pages * page / 1_048_576.0)
	}
	#[cfg(not(target_os = "linux"))]
	{
		let mut usage = std::mem::MaybeUninit::<libc::rusage>::zeroed();
		if unsafe { libc::getrusage(libc::RUSAGE_SELF, usage.as_mut_ptr()) } != 0 {
			return None;
		}
		// macOS da ru_maxrss en bytes
		Some(unsafe { usage.assume_init() }.ru_maxrss as f64 / 1_048_576.0)
	}
}
