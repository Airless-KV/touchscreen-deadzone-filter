//! JSON configuration, atomic persistence, profiles, and daemon telemetry JSON.
//! 100% compatible with the existing Python `/etc/touchscreen-deadzone.json` schema.

use crate::zone::Zone;
use serde::{Deserialize, Serialize};
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

pub const DEFAULT_CONFIG_PATH: &str = "/etc/touchscreen-deadzone.json";
pub const DEFAULT_STATS_PATH: &str = "/run/touchscreen-deadzone.stats.json";

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct Config {
    #[serde(default)]
    pub device: Option<String>,
    #[serde(default)]
    pub strict_deadzone: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bounds: Option<[i32; 4]>,
    #[serde(default)]
    pub zones: Vec<Zone>,
}

impl Config {
    pub fn load(path: impl AsRef<Path>) -> io::Result<Option<Self>> {
        let p = path.as_ref();
        if !p.exists() {
            return Ok(None);
        }
        let raw = fs::read_to_string(p)?;
        let mut cfg: Config = serde_json::from_str(&raw)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        cfg.zones = cfg.zones.into_iter().map(Zone::normalized).collect();
        Ok(Some(cfg))
    }

    pub fn save_atomic(&self, path: impl AsRef<Path>) -> io::Result<()> {
        let p = path.as_ref();
        if let Some(parent) = p.parent() {
            if !parent.as_os_str().is_empty() {
                fs::create_dir_all(parent)?;
            }
        }
        let json = serde_json::to_string_pretty(self)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        let tmp = PathBuf::from(format!("{}.tmp.{}", p.display(), std::process::id()));
        if fs::write(&tmp, &json).is_ok() {
            if fs::rename(&tmp, p).is_ok() {
                return Ok(());
            }
            let _ = fs::remove_file(&tmp);
        }
        fs::write(p, &json)
    }

    pub fn can_write(path: impl AsRef<Path>) -> bool {
        let p = path.as_ref();
        if p.exists() {
            fs::OpenOptions::new().write(true).open(p).is_ok()
        } else if let Some(parent) = p.parent() {
            let probe = parent.join(format!(".tdf-probe-{}", std::process::id()));
            if fs::write(&probe, b"").is_ok() {
                let _ = fs::remove_file(&probe);
                true
            } else {
                false
            }
        } else {
            false
        }
    }
}

/// Profiles directory adjacent to config file (e.g. `/etc/touchscreen-deadzone.d/`).
pub fn profiles_dir(config_path: impl AsRef<Path>) -> PathBuf {
    let p = config_path.as_ref();
    let stem = p
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("touchscreen-deadzone");
    let parent = p.parent().unwrap_or_else(|| Path::new("/etc"));
    parent.join(format!("{stem}.d"))
}

pub fn sanitize_profile_name(name: &str) -> Result<String, String> {
    let clean: String = name
        .trim()
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
        .collect();
    if clean.is_empty() || clean.starts_with('.') {
        return Err(format!("Invalid profile name: '{name}'"));
    }
    Ok(clean)
}

pub fn list_profiles(config_path: impl AsRef<Path>) -> Vec<String> {
    let dir = profiles_dir(config_path);
    let Ok(entries) = fs::read_dir(dir) else {
        return Vec::new();
    };
    let mut names: Vec<String> = entries
        .flatten()
        .filter_map(|e| {
            let path = e.path();
            if path.extension().and_then(|s| s.to_str()) == Some("json") {
                path.file_stem().and_then(|s| s.to_str()).map(String::from)
            } else {
                None
            }
        })
        .collect();
    names.sort();
    names
}

pub fn save_profile(config_path: impl AsRef<Path>, name: &str, cfg: &Config) -> io::Result<PathBuf> {
    let clean = sanitize_profile_name(name)
        .map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e))?;
    let path = profiles_dir(config_path).join(format!("{clean}.json"));
    cfg.save_atomic(&path)?;
    Ok(path)
}

pub fn load_profile(config_path: impl AsRef<Path>, name: &str) -> io::Result<Option<Config>> {
    let clean = sanitize_profile_name(name)
        .map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e))?;
    let path = profiles_dir(config_path).join(format!("{clean}.json"));
    Config::load(&path)
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct DaemonStats {
    #[serde(default)]
    pub pid: Option<u32>,
    #[serde(default)]
    pub timestamp: f64,
    #[serde(default)]
    pub device: String,
    #[serde(default)]
    pub virtual_device: String,
    #[serde(default)]
    pub zone_count: usize,
    #[serde(default)]
    pub strict_deadzone: bool,
    #[serde(default)]
    pub bypass: bool,
    #[serde(default)]
    pub blocked_count: u64,
    #[serde(default)]
    pub passed_count: u64,
    #[serde(default)]
    pub last_blocked_at: Option<f64>,
    #[serde(default)]
    pub last_blocked_xy: Option<[i32; 2]>,
    #[serde(default)]
    pub bounds: Option<[i32; 4]>,
}

impl DaemonStats {
    pub fn read(path: impl AsRef<Path>) -> Option<Self> {
        let raw = fs::read_to_string(path).ok()?;
        serde_json::from_str(&raw).ok()
    }

    pub fn write_atomic(&self, path: impl AsRef<Path>) -> io::Result<()> {
        let p = path.as_ref();
        if let Some(parent) = p.parent() {
            if !parent.as_os_str().is_empty() {
                let _ = fs::create_dir_all(parent);
            }
        }
        let json = serde_json::to_string(self)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        let tmp = PathBuf::from(format!("{}.tmp.{}", p.display(), std::process::id()));
        if fs::write(&tmp, &json).is_ok() && fs::rename(&tmp, p).is_ok() {
            return Ok(());
        }
        let _ = fs::remove_file(&tmp);
        fs::write(p, &json)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::zone::ZoneShape;

    #[test]
    fn python_json_compatibility_roundtrip() {
        let py_json = r#"{
          "device": "ELAN Touchscreen",
          "strict_deadzone": false,
          "bounds": [0, 32767, 0, 32767],
          "zones": [
            {"type": "circle", "cx": 106, "cy": 1869, "radius": 35, "desc": "ghost-1"},
            {"type": "rect", "x1": 0, "y1": 0, "x2": 500, "y2": 500, "desc": "edge", "min_pressure": 20},
            {"type": "circle", "cx": 250, "cy": 250, "radius": 40, "desc": "hole", "allow": true}
          ]
        }"#;
        let cfg: Config = serde_json::from_str(py_json).unwrap();
        assert_eq!(cfg.device.as_deref(), Some("ELAN Touchscreen"));
        assert_eq!(cfg.bounds, Some([0, 32767, 0, 32767]));
        assert_eq!(cfg.zones.len(), 3);
        assert!(matches!(cfg.zones[0].shape, ZoneShape::Circle { cx: 106, cy: 1869, radius: 35 }));
        assert_eq!(cfg.zones[1].min_pressure, Some(20));
        assert!(cfg.zones[2].allow);

        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("cfg.json");
        cfg.save_atomic(&path).unwrap();
        let reloaded = Config::load(&path).unwrap().unwrap();
        assert_eq!(reloaded.zones, cfg.zones);
    }
}
