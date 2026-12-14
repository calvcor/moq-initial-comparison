//! Modelo de calidades de un flujo: fracción del tiempo en cada una y permanencia exponencial.

use rand::RngExt;

/// Qué calidad designa una entrada del modelo
#[derive(Debug, Clone, PartialEq)]
pub enum Key {
	/// Por altura codificada (`coded_height` del catálogo)
	Height(u32),
	/// La más alta o la más baja del catálogo
	Top,
	Bottom,
	/// Por nombre de pista
	Name(String),
}

#[derive(Debug, Clone)]
pub struct Model {
	/// Entradas con su peso normalizado (suman 1)
	pub entries: Vec<(Key, f64)>,
}

/// Una calidad de vídeo del catálogo
#[derive(Debug, Clone)]
pub struct Rendition {
	pub track: String,
	pub height: Option<u32>,
}

impl Model {
	pub fn parse(text: &str) -> anyhow::Result<Self> {
		let mut entries = Vec::new();
		for part in text.split(',').map(str::trim).filter(|p| !p.is_empty()) {
			let (key, weight) = part
				.split_once('=')
				.ok_or_else(|| anyhow::anyhow!("--quality: «{part}» debe ser clave=fracción"))?;
			let weight: f64 = weight.trim().parse().map_err(|_| anyhow::anyhow!("--quality: fracción no válida en «{part}»"))?;
			anyhow::ensure!(weight >= 0.0 && weight.is_finite(), "--quality: fracción negativa en «{part}»");
			let key = match key.trim() {
				"top" => Key::Top,
				"bottom" => Key::Bottom,
				k => match k.trim_end_matches('p').parse::<u32>() {
					Ok(h) => Key::Height(h),
					Err(_) => Key::Name(k.to_string()),
				},
			};
			entries.push((key, weight));
		}
		let total: f64 = entries.iter().map(|(_, w)| w).sum();
		anyhow::ensure!(total > 0.0, "--quality: las fracciones suman 0");
		for (_, w) in &mut entries {
			*w /= total;
		}
		Ok(Self { entries })
	}

	/// La calidad de la entrada `key` en este catálogo, si la hay
	fn resolve<'a>(key: &Key, renditions: &'a [Rendition]) -> Option<&'a Rendition> {
		match key {
			Key::Height(h) => renditions.iter().find(|r| r.height == Some(*h)),
			Key::Top => renditions.iter().max_by_key(|r| r.height.unwrap_or(0)),
			Key::Bottom => renditions.iter().min_by_key(|r| r.height.unwrap_or(u32::MAX)),
			Key::Name(n) => renditions.iter().find(|r| &r.track == n),
		}
	}

	/// Comprueba que todas las entradas existen en el catálogo; si no, el flujo no puede seguir el modelo
	pub fn check(&self, renditions: &[Rendition]) -> anyhow::Result<()> {
		for (key, _) in &self.entries {
			anyhow::ensure!(
				Self::resolve(key, renditions).is_some(),
				"la calidad {key:?} del modelo no está en el catálogo ({:?})",
				renditions.iter().map(|r| (&r.track, r.height)).collect::<Vec<_>>()
			);
		}
		Ok(())
	}

	/// Sortea una calidad según las fracciones
	pub fn pick<'a>(&self, renditions: &'a [Rendition], rng: &mut impl rand::Rng) -> &'a Rendition {
		let mut u: f64 = rng.random();
		for (key, w) in &self.entries {
			if u < *w {
				return Self::resolve(key, renditions).expect("comprobado en check");
			}
			u -= w;
		}
		Self::resolve(&self.entries.last().expect("al menos una entrada").0, renditions).expect("comprobado en check")
	}
}

/// Permanencia exponencial de media `mean`
pub fn dwell(mean: std::time::Duration, rng: &mut impl rand::Rng) -> std::time::Duration {
	let u: f64 = rng.random();
	mean.mul_f64(-(1.0 - u).ln())
}

#[cfg(test)]
mod tests {
	use super::*;
	use rand::SeedableRng;

	fn renditions() -> Vec<Rendition> {
		[1080, 720, 360]
			.into_iter()
			.map(|h| Rendition { track: format!("video{h}"), height: Some(h) })
			.collect()
	}

	#[test]
	fn fractions() {
		let model = Model::parse("1080=0.5,720=0.25,360=0.25").unwrap();
		model.check(&renditions()).unwrap();
		let mut rng = rand::rngs::StdRng::seed_from_u64(1);
		let r = renditions();
		let n = 100_000;
		let top = (0..n).filter(|_| model.pick(&r, &mut rng).height == Some(1080)).count();
		assert!((top as f64 / n as f64 - 0.5).abs() < 0.01);
	}

	#[test]
	fn missing() {
		assert!(Model::parse("480=1").unwrap().check(&renditions()).is_err());
		assert!(Model::parse("x").is_err());
	}
}
