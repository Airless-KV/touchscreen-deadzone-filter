//! Linux `/dev/input/event*` discovery, classification, natural sorting,
//! axis bounds inspection, and stale `/dev/input/eventN` config auto-heal.

use crate::config::Config;
use evdev::{AbsoluteAxisCode, Device, KeyCode, PropType};
use std::path::PathBuf;

pub const VIRTUAL_SUFFIX: &str = "(Filtered)";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DeviceKind {
    Touch,
    Virtual,
    Other,
}

impl DeviceKind {
    pub fn tag(self) -> &'static str {
        match self {
            DeviceKind::Touch => "[TOUCH]",
            DeviceKind::Virtual => "[VIRTUAL]",
            DeviceKind::Other => "[OTHER]",
        }
    }
}

#[derive(Debug, Clone)]
pub struct DeviceInfo {
    pub path: PathBuf,
    pub name: String,
    pub kind: DeviceKind,
    pub is_mt: bool,
    pub bounds: Option<[i32; 4]>,
}

/// Natural sort key so `/dev/input/event2` precedes `/dev/input/event19`.
pub fn natural_sort_key(path: &str) -> (String, u32) {
    let digits_start = path
        .rfind(|c: char| !c.is_ascii_digit())
        .map(|i| i + 1)
        .unwrap_or(0);
    let prefix = path[..digits_start].to_ascii_lowercase();
    let num = path[digits_start..].parse::<u32>().unwrap_or(u32::MAX);
    (prefix, num)
}

pub fn is_touch_device(dev: &Device) -> bool {
    let has_abs = dev.supported_absolute_axes().is_some_and(|abs| {
        (abs.contains(AbsoluteAxisCode::ABS_MT_POSITION_X)
            && abs.contains(AbsoluteAxisCode::ABS_MT_POSITION_Y))
            || (abs.contains(AbsoluteAxisCode::ABS_X) && abs.contains(AbsoluteAxisCode::ABS_Y))
    });
    if !has_abs {
        return false;
    }
    let has_btn_touch = dev
        .supported_keys()
        .is_some_and(|keys| keys.contains(KeyCode::BTN_TOUCH));
    let is_direct = dev.properties().contains(PropType::DIRECT);
    let name_l = dev.name().unwrap_or("").to_ascii_lowercase();
    let looks_touchpad = name_l.contains("touchpad") || name_l.contains("trackpad");
    (is_direct || has_btn_touch) && !looks_touchpad
}

pub fn is_virtual_filtered_device(dev: &Device) -> bool {
    dev.name().unwrap_or("").contains(VIRTUAL_SUFFIX)
}

pub fn is_mt_device(dev: &Device) -> bool {
    dev.supported_absolute_axes().is_some_and(|abs| {
        abs.contains(AbsoluteAxisCode::ABS_MT_POSITION_X)
            && abs.contains(AbsoluteAxisCode::ABS_MT_POSITION_Y)
            && abs.contains(AbsoluteAxisCode::ABS_MT_TRACKING_ID)
    })
}

pub fn get_axis_ranges(dev: &Device) -> (bool, Option<[i32; 4]>) {
    let mt = is_mt_device(dev);
    let Ok(state) = dev.get_abs_state() else {
        return (mt, None);
    };
    let (x_code, y_code) = if mt {
        (
            AbsoluteAxisCode::ABS_MT_POSITION_X.0 as usize,
            AbsoluteAxisCode::ABS_MT_POSITION_Y.0 as usize,
        )
    } else {
        (
            AbsoluteAxisCode::ABS_X.0 as usize,
            AbsoluteAxisCode::ABS_Y.0 as usize,
        )
    };
    if x_code < state.len() && y_code < state.len() {
        let ax = state[x_code];
        let ay = state[y_code];
        if ax.maximum > ax.minimum && ay.maximum > ay.minimum {
            return (mt, Some([ax.minimum, ax.maximum, ay.minimum, ay.maximum]));
        }
    }
    (mt, None)
}

pub fn classify_device(dev: &Device) -> DeviceKind {
    if is_virtual_filtered_device(dev) {
        DeviceKind::Virtual
    } else if is_touch_device(dev) {
        DeviceKind::Touch
    } else {
        DeviceKind::Other
    }
}

pub fn enumerate_devices() -> Vec<DeviceInfo> {
    let mut list: Vec<DeviceInfo> = evdev::enumerate()
        .map(|(path, dev)| {
            let kind = classify_device(&dev);
            let (is_mt, bounds) = if matches!(kind, DeviceKind::Touch | DeviceKind::Virtual) {
                get_axis_ranges(&dev)
            } else {
                (false, None)
            };
            DeviceInfo {
                path,
                name: dev.name().unwrap_or("Unknown").to_string(),
                kind,
                is_mt,
                bounds,
            }
        })
        .collect();
    list.sort_by(|a, b| {
        let rank = |k: DeviceKind| match k {
            DeviceKind::Touch => 0,
            DeviceKind::Virtual => 1,
            DeviceKind::Other => 2,
        };
        rank(a.kind)
            .cmp(&rank(b.kind))
            .then_with(|| {
                natural_sort_key(&a.path.to_string_lossy())
                    .cmp(&natural_sort_key(&b.path.to_string_lossy()))
            })
    });
    list
}

/// Find target touchscreen device by explicit path/name substring, or auto-detect.
pub fn find_target_device(
    spec: Option<&str>,
    prefer_virtual: bool,
) -> Result<(PathBuf, Device), String> {
    if let Some(s) = spec {
        if s.starts_with("/dev/input/") {
            let p = PathBuf::from(s);
            let dev = Device::open(&p).map_err(|e| format!("Failed to open {s}: {e}"))?;
            return Ok((p, dev));
        }
        let needle = s.to_ascii_lowercase();
        let mut all: Vec<(PathBuf, Device)> = evdev::enumerate().collect();
        all.sort_by(|a, b| {
            natural_sort_key(&a.0.to_string_lossy()).cmp(&natural_sort_key(&b.0.to_string_lossy()))
        });
        for (p, dev) in all {
            let name = dev.name().unwrap_or("");
            if !prefer_virtual && name.contains(VIRTUAL_SUFFIX) {
                continue;
            }
            if name.to_ascii_lowercase().contains(&needle) {
                return Ok((p, dev));
            }
        }
        return Err(format!("No input device matching '{s}' found."));
    }

    let mut all: Vec<(PathBuf, Device)> = evdev::enumerate().collect();
    all.sort_by(|a, b| {
        natural_sort_key(&a.0.to_string_lossy()).cmp(&natural_sort_key(&b.0.to_string_lossy()))
    });

    if prefer_virtual {
        if let Some(found) = all.iter().position(|(_, d)| is_virtual_filtered_device(d)) {
            return Ok(all.swap_remove(found));
        }
    }

    if let Some(found) = all
        .iter()
        .position(|(_, d)| !is_virtual_filtered_device(d) && is_touch_device(d))
    {
        return Ok(all.swap_remove(found));
    }

    Err("No touchscreen digitizer found under /dev/input/event* (try running with sudo or --device).".into())
}

/// Resolve bounds safely from config, live device, or default fallback.
pub fn resolve_bounds(cfg: Option<&Config>, spec: Option<&str>) -> [i32; 4] {
    if let Ok((_, dev)) = find_target_device(spec, false) {
        if let (_, Some(b)) = get_axis_ranges(&dev) {
            return b;
        }
    }
    if let Some(b) = cfg.and_then(|c| c.bounds) {
        return b;
    }
    if let Ok((_, dev)) = find_target_device(None, true) {
        if let (_, Some(b)) = get_axis_ranges(&dev) {
            return b;
        }
    }
    [0, 32767, 0, 32767]
}

/// Find keyboard devices supporting Ctrl+Alt+F12 for the hardware kill-switch.
pub fn find_keyboard_devices(spec: Option<&str>) -> Vec<(PathBuf, Device)> {
    let mut out = Vec::new();
    if let Some(s) = spec {
        if s.starts_with("/dev/input/") {
            if let Ok(dev) = Device::open(s) {
                out.push((PathBuf::from(s), dev));
            }
            return out;
        }
        let needle = s.to_ascii_lowercase();
        for (p, dev) in evdev::enumerate() {
            if dev.name().unwrap_or("").to_ascii_lowercase().contains(&needle) {
                out.push((p, dev));
            }
        }
        return out;
    }

    for (p, dev) in evdev::enumerate() {
        let is_kbd = dev.supported_keys().is_some_and(|keys| {
            keys.contains(KeyCode::KEY_F12)
                && (keys.contains(KeyCode::KEY_LEFTCTRL) || keys.contains(KeyCode::KEY_RIGHTCTRL))
                && (keys.contains(KeyCode::KEY_LEFTALT) || keys.contains(KeyCode::KEY_RIGHTALT))
        });
        if is_kbd {
            out.push((p, dev));
        }
    }
    out
}

/// If `cfg.device` points to a stale `/dev/input/eventN` path, auto-heal it to the
/// stable physical touchscreen device name.
pub fn heal_stale_device_config(cfg: &mut Config) -> Option<String> {
    let dev_spec = cfg.device.as_deref()?;
    if !dev_spec.starts_with("/dev/input/") {
        return None;
    }
    if let Ok(dev) = Device::open(dev_spec) {
        if is_touch_device(&dev) && !is_virtual_filtered_device(&dev) {
            return None;
        }
    }
    let (_, physical) = find_target_device(None, false).ok()?;
    let stable_name = physical.name()?.to_string();
    cfg.device = Some(stable_name.clone());
    Some(stable_name)
}
