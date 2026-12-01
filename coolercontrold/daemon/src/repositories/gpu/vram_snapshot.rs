// SPDX-FileCopyrightText: 2026 xtlys
// SPDX-License-Identifier: GPL-3.0-or-later
// Local integration, assisted by OpenAI Codex.
//! A complete, fresh 32-module sample belongs to its native GPU by PCI address.
use serde::Deserialize;
use std::io::Read;
use std::time::{SystemTime, UNIX_EPOCH};

const SNAPSHOT: &str = "/run/cc-nvidia-vram/status.json";

#[derive(Deserialize)]
struct Snapshot {
    sampled_at: f64,
    gpus: Vec<Gpu>,
}
#[derive(Deserialize)]
struct Gpu {
    pci: String,
    reading: Option<Reading>,
}
#[derive(Deserialize)]
struct Reading {
    maximum: f64,
    modules: Vec<Module>,
}
#[derive(Deserialize)]
struct Module {
    id: usize,
    temp: f64,
}

fn pci_key(pci: &str) -> Option<(u32, u8, u8, u8)> {
    let parts: Vec<_> = pci.split([':', '.']).collect();
    if parts.len() != 4 {
        return None;
    }
    Some((
        u32::from_str_radix(parts[0], 16).ok()?,
        u8::from_str_radix(parts[1], 16).ok()?,
        u8::from_str_radix(parts[2], 16).ok()?,
        u8::from_str_radix(parts[3], 16).ok()?,
    ))
}

fn load() -> Option<Snapshot> {
    let mut bytes = Vec::new();
    std::fs::File::open(SNAPSHOT)
        .ok()?
        .take(65_537)
        .read_to_end(&mut bytes)
        .ok()?;
    if bytes.len() > 65_536 {
        return None;
    }
    serde_json::from_slice(&bytes).ok()
}

impl Snapshot {
    fn gpu(&self, pci: &str) -> Option<&Gpu> {
        let key = pci_key(pci)?;
        let mut matches = self.gpus.iter().filter(|g| pci_key(&g.pci) == Some(key));
        let gpu = matches.next()?;
        if matches.next().is_some() {
            return None;
        }
        Some(gpu)
    }
    fn temperature(&self, pci: &str, now: f64) -> Option<f64> {
        let age = now - self.sampled_at;
        if !age.is_finite() || !(-1.0..=12.0).contains(&age) {
            return None;
        }
        let reading = self.gpu(pci)?.reading.as_ref()?;
        if reading.modules.len() != 32 {
            return None;
        }
        let mut seen = [false; 32];
        let mut maximum = f64::NEG_INFINITY;
        for module in &reading.modules {
            if module.id >= 32
                || seen[module.id]
                || !module.temp.is_finite()
                || !(-20.0..=120.0).contains(&module.temp)
            {
                return None;
            }
            seen[module.id] = true;
            maximum = maximum.max(module.temp);
        }
        // Recompute the max from all modules rather than trusting a supplied aggregate.
        if !reading.maximum.is_finite() || (reading.maximum - maximum).abs() > 0.001 {
            return None;
        }
        Some(maximum)
    }
}

pub(super) fn configured(pci: &str) -> bool {
    load().is_some_and(|s| s.gpu(pci).is_some())
}

pub(super) fn temperature(pci: &str) -> Option<f64> {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()?
        .as_secs_f64();
    load()?.temperature(pci, now)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn sample() -> Snapshot {
        Snapshot {
            sampled_at: 100.0,
            gpus: vec![Gpu {
                pci: "0000:ba:00.0".into(),
                reading: Some(Reading {
                    maximum: 82.0,
                    modules: (0..32)
                        .map(|id| Module {
                            id,
                            temp: 20.0 + id as f64 * 2.0,
                        })
                        .collect(),
                }),
            }],
        }
    }
    #[test]
    fn max_and_padded_pci() {
        assert_eq!(sample().temperature("00000000:BA:00.0", 101.0), Some(82.0));
        assert_eq!(sample().temperature("0000:62:00.0", 101.0), None);
    }
    #[test]
    fn stale_and_future_rejected() {
        for now in [113.0, 98.0, f64::NAN] {
            assert_eq!(sample().temperature("0000:ba:00.0", now), None);
        }
    }
    #[test]
    fn missing_module_rejected() {
        let mut s = sample();
        s.gpus[0].reading.as_mut().unwrap().modules.pop();
        assert_eq!(s.temperature("0000:ba:00.0", 101.0), None);
    }
    #[test]
    fn duplicate_module_rejected() {
        let mut s = sample();
        s.gpus[0].reading.as_mut().unwrap().modules[5].id = 4;
        assert_eq!(s.temperature("0000:ba:00.0", 101.0), None);
    }
    #[test]
    fn wrong_max_rejected() {
        let mut s = sample();
        s.gpus[0].reading.as_mut().unwrap().maximum = 40.0;
        assert_eq!(s.temperature("0000:ba:00.0", 101.0), None);
    }
    #[test]
    fn bad_temperature_rejected() {
        for temp in [f64::NAN, f64::INFINITY, 121.0, -21.0] {
            let mut s = sample();
            s.gpus[0].reading.as_mut().unwrap().modules[5].temp = temp;
            assert_eq!(s.temperature("0000:ba:00.0", 101.0), None);
        }
    }
    #[test]
    fn missing_and_duplicate_gpu_rejected() {
        let mut s = sample();
        s.gpus.push(sample().gpus.remove(0));
        assert_eq!(s.temperature("0000:ba:00.0", 101.0), None);
        let mut s = sample();
        s.gpus[0].reading = None;
        assert_eq!(s.temperature("0000:ba:00.0", 101.0), None);
    }
    #[test]
    fn all_four_pci_addresses_map_independently() {
        let mut s = sample();
        s.gpus.clear();
        for (i, pci) in [
            "0000:62:00.0",
            "0000:8e:00.0",
            "0000:ba:00.0",
            "0000:e6:00.0",
        ]
        .iter()
        .enumerate()
        {
            let mut g = sample().gpus.remove(0);
            g.pci = (*pci).into();
            let r = g.reading.as_mut().unwrap();
            r.maximum = 90.0 + i as f64;
            r.modules[3].temp = r.maximum;
            s.gpus.push(g);
        }
        s.gpus.reverse();
        assert_eq!(s.temperature("00000000:8E:00.0", 101.0), Some(91.0));
        assert_eq!(s.temperature("00000000:62:00.0", 101.0), Some(90.0));
    }
}
