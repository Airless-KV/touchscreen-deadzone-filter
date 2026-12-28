//! Native Linux `evdev` + `uinput` daemon loop with `poll()` multiplexing,
//! `SIGHUP` debounced hot-reload, `SIGUSR1` + `Ctrl+Alt+F12` bypass toggle,
//! and atomic telemetry JSON reporting.

use crate::config::{Config, DaemonStats};
use crate::device::{
    find_keyboard_devices, find_target_device, get_axis_ranges, heal_stale_device_config,
    VIRTUAL_SUFFIX,
};
use crate::filter::{RawEvent, TouchFilterMT, TouchFilterST, EV_SYN, SYN_REPORT};
use crate::zone::Zone;
use evdev::{
    uinput::VirtualDevice, AbsInfo, AbsoluteAxisCode, AttributeSet, Device, InputEvent, KeyCode,
    PropType, UinputAbsSetup,
};
use std::collections::hash_map::DefaultHasher;
use std::fs;
use std::hash::{Hash, Hasher};
use std::io;
use std::os::fd::AsRawFd;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub struct DaemonOptions {
    pub device_spec: Option<String>,
    pub config_path: PathBuf,
    pub stats_path: PathBuf,
    pub initial_zones: Vec<Zone>,
    pub strict_deadzone: bool,
    pub killswitch_enabled: bool,
    pub killswitch_device: Option<String>,
    pub verbose: bool,
}

#[derive(Default)]
struct KillSwitchState {
    ctrl: bool,
    alt: bool,
    f12_latched: bool,
}

impl KillSwitchState {
    /// Returns true when the `Ctrl+Alt+F12` chord is freshly pressed.
    fn feed(&mut self, ev: InputEvent) -> bool {
        if ev.event_type() != evdev::EventType::KEY {
            return false;
        }
        let code = KeyCode(ev.code());
        let pressed = ev.value() != 0;
        match code {
            KeyCode::KEY_LEFTCTRL | KeyCode::KEY_RIGHTCTRL => self.ctrl = pressed,
            KeyCode::KEY_LEFTALT | KeyCode::KEY_RIGHTALT => self.alt = pressed,
            KeyCode::KEY_F12 => {
                if pressed && self.ctrl && self.alt && !self.f12_latched {
                    self.f12_latched = true;
                    return true;
                }
                if !pressed {
                    self.f12_latched = false;
                }
            }
            _ => {}
        }
        false
    }
}

enum FilterEngine {
    Mt(TouchFilterMT),
    St(TouchFilterST),
}

impl FilterEngine {
    fn process_frame(&mut self, frame: &[RawEvent], now: f64) -> Vec<RawEvent> {
        match self {
            FilterEngine::Mt(f) => f.process_frame(frame, now),
            FilterEngine::St(f) => f.process_frame(frame, now),
        }
    }

    fn set_zones(&mut self, zones: Vec<Zone>, strict: bool) {
        match self {
            FilterEngine::Mt(f) => {
                f.deadzones = zones;
                f.allow_pass_through = !strict;
            }
            FilterEngine::St(f) => {
                f.deadzones = zones;
            }
        }
    }

    fn toggle_bypass(&mut self) -> bool {
        match self {
            FilterEngine::Mt(f) => {
                f.bypass = !f.bypass;
                f.bypass
            }
            FilterEngine::St(f) => {
                f.bypass = !f.bypass;
                f.bypass
            }
        }
    }

    fn bypass(&self) -> bool {
        match self {
            FilterEngine::Mt(f) => f.bypass,
            FilterEngine::St(f) => f.bypass,
        }
    }

    fn zone_count(&self) -> usize {
        match self {
            FilterEngine::Mt(f) => f.deadzones.len(),
            FilterEngine::St(f) => f.deadzones.len(),
        }
    }

    fn strict(&self) -> bool {
        match self {
            FilterEngine::Mt(f) => !f.allow_pass_through,
            FilterEngine::St(_) => true,
        }
    }

    fn blocked_count(&self) -> u64 {
        match self {
            FilterEngine::Mt(f) => f.blocked_count,
            FilterEngine::St(f) => f.blocked_count,
        }
    }

    fn passed_count(&self) -> u64 {
        match self {
            FilterEngine::Mt(f) => f.passed_count,
            FilterEngine::St(f) => f.passed_count,
        }
    }

    fn last_blocked_at(&self) -> Option<f64> {
        match self {
            FilterEngine::Mt(f) => f.last_blocked_at,
            FilterEngine::St(f) => f.last_blocked_at,
        }
    }

    fn last_blocked_xy(&self) -> Option<[i32; 2]> {
        match self {
            FilterEngine::Mt(f) => f.last_blocked_xy,
            FilterEngine::St(f) => f.last_blocked_xy,
        }
    }
}

fn create_virtual_touchscreen(physical: &Device, virt_name: &str) -> io::Result<VirtualDevice> {
    let mut builder = VirtualDevice::builder()?
        .name(virt_name)
        .input_id(physical.input_id());

    if let Some(keys) = physical.supported_keys() {
        builder = builder.with_keys(keys)?;
    } else {
        let mut ks = AttributeSet::<KeyCode>::new();
        ks.insert(KeyCode::BTN_TOUCH);
        builder = builder.with_keys(&ks)?;
    }

    let mut props = AttributeSet::<PropType>::new();
    for p in physical.properties().iter() {
        props.insert(p);
    }
    props.insert(PropType::DIRECT);
    builder = builder.with_properties(&props)?;

    if let (Some(abs_axes), Ok(abs_state)) = (physical.supported_absolute_axes(), physical.get_abs_state()) {
        for axis in abs_axes.iter() {
            let idx = axis.0 as usize;
            if idx < abs_state.len() {
                let raw = abs_state[idx];
                let info = AbsInfo::new(
                    raw.value,
                    raw.minimum,
                    raw.maximum,
                    raw.fuzz,
                    raw.flat,
                    raw.resolution,
                );
                let setup = UinputAbsSetup::new(axis, info);
                builder = builder.with_absolute_axis(&setup)?;
            }
        }
    }

    builder.build()
}

fn file_hash_and_mtime(path: &PathBuf) -> Option<(u64, SystemTime)> {
    let meta = fs::metadata(path).ok()?;
    let mtime = meta.modified().ok()?;
    let bytes = fs::read(path).ok()?;
    let mut h = DefaultHasher::new();
    bytes.hash(&mut h);
    Some((h.finish(), mtime))
}

fn unix_now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

pub fn run_daemon(opts: DaemonOptions) -> Result<(), String> {
    // Auto-heal stale /dev/input/eventN in config if present
    let mut dev_spec = opts.device_spec.clone();
    if let Ok(Some(mut cfg)) = Config::load(&opts.config_path) {
        if let Some(healed) = heal_stale_device_config(&mut cfg) {
            eprintln!("[*] Auto-healed stale device path in config -> '{healed}'");
            let _ = cfg.save_atomic(&opts.config_path);
            if dev_spec.is_none() {
                dev_spec = Some(healed);
            }
        } else if dev_spec.is_none() {
            dev_spec = cfg.device.clone();
        }
    }

    let (dev_path, mut dev) = find_target_device(dev_spec.as_deref(), false)?;
    let dev_name = dev.name().unwrap_or("Touchscreen").to_string();
    let (is_mt, bounds) = get_axis_ranges(&dev);
    let has_st_compat = dev.supported_absolute_axes().is_some_and(|a| {
        a.contains(AbsoluteAxisCode::ABS_X) && a.contains(AbsoluteAxisCode::ABS_Y)
    });

    let virt_name = format!("{dev_name} {VIRTUAL_SUFFIX}");
    let mut vdev = create_virtual_touchscreen(&dev, &virt_name)
        .map_err(|e| format!("Failed to create virtual uinput device (try `sudo modprobe uinput`): {e}"))?;

    dev.grab()
        .map_err(|e| format!("Failed to grab exclusive access to {} ({dev_name}): {e}", dev_path.display()))?;
    dev.set_nonblocking(true)
        .map_err(|e| format!("Failed to set nonblocking mode: {e}"))?;

    // Optional hardware Ctrl+Alt+F12 kill-switch keyboards
    let mut kbds: Vec<(Device, KillSwitchState)> = Vec::new();
    if opts.killswitch_enabled {
        for (_, kdev) in find_keyboard_devices(opts.killswitch_device.as_deref()) {
            if kdev.set_nonblocking(true).is_ok() {
                kbds.push((kdev, KillSwitchState::default()));
            }
        }
    }

    // Register POSIX signals
    let stop_flag = Arc::new(AtomicBool::new(false));
    let reload_flag = Arc::new(AtomicBool::new(false));
    let bypass_flag = Arc::new(AtomicBool::new(false));
    let _ = signal_hook::flag::register(signal_hook::consts::SIGINT, Arc::clone(&stop_flag));
    let _ = signal_hook::flag::register(signal_hook::consts::SIGTERM, Arc::clone(&stop_flag));
    let _ = signal_hook::flag::register(signal_hook::consts::SIGHUP, Arc::clone(&reload_flag));
    let _ = signal_hook::flag::register(signal_hook::consts::SIGUSR1, Arc::clone(&bypass_flag));

    let mut engine = if is_mt {
        FilterEngine::Mt(TouchFilterMT::new(
            opts.initial_zones,
            has_st_compat,
            !opts.strict_deadzone,
            opts.verbose,
        ))
    } else {
        FilterEngine::St(TouchFilterST::new(opts.initial_zones, opts.verbose))
    };

    eprintln!(
        "[*] Filtering '{}' ({}) -> '{}' | mode={} | zones={} | protocol={}",
        dev_name,
        dev_path.display(),
        virt_name,
        if engine.strict() { "strict" } else { "pass-through" },
        engine.zone_count(),
        if is_mt { "MT-B" } else { "ST" }
    );

    let start = Instant::now();
    let mut frame_buf: Vec<RawEvent> = Vec::with_capacity(32);
    let mut emit_buf: Vec<InputEvent> = Vec::with_capacity(40);

    let mut last_cfg_sig = file_hash_and_mtime(&opts.config_path);
    let mut last_cfg_check = Instant::now();
    let mut last_stats_write = Instant::now() - Duration::from_secs(2);
    let mut stats_dirty = true;

    let write_stats = |eng: &FilterEngine| {
        let stats = DaemonStats {
            pid: Some(std::process::id()),
            timestamp: unix_now(),
            device: dev_name.clone(),
            virtual_device: virt_name.clone(),
            zone_count: eng.zone_count(),
            strict_deadzone: eng.strict(),
            bypass: eng.bypass(),
            blocked_count: eng.blocked_count(),
            passed_count: eng.passed_count(),
            last_blocked_at: eng.last_blocked_at(),
            last_blocked_xy: eng.last_blocked_xy(),
            bounds,
        };
        let _ = stats.write_atomic(&opts.stats_path);
    };
    write_stats(&engine);

    let mut pollfds: Vec<libc::pollfd> = Vec::with_capacity(1 + kbds.len());

    while !stop_flag.load(Ordering::Relaxed) {
        pollfds.clear();
        pollfds.push(libc::pollfd {
            fd: dev.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        });
        for (kdev, _) in &kbds {
            pollfds.push(libc::pollfd {
                fd: kdev.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            });
        }

        let rc = unsafe { libc::poll(pollfds.as_mut_ptr(), pollfds.len() as libc::nfds_t, 200) };

        if rc > 0 {
            // 1. Touchscreen events
            if (pollfds[0].revents & libc::POLLIN) != 0 {
                match dev.fetch_events() {
                    Ok(events) => {
                        let now = start.elapsed().as_secs_f64();
                        for ev in events {
                            let raw = RawEvent::new(ev.event_type().0, ev.code(), ev.value());
                            if raw.ev_type == EV_SYN && raw.code == SYN_REPORT {
                                let out = engine.process_frame(&frame_buf, now);
                                frame_buf.clear();
                                if !out.is_empty() {
                                    emit_buf.clear();
                                    for o in out {
                                        emit_buf.push(InputEvent::new(o.ev_type, o.code, o.value));
                                    }
                                    let _ = vdev.emit(&emit_buf);
                                }
                                stats_dirty = true;
                            } else {
                                frame_buf.push(raw);
                            }
                        }
                    }
                    Err(e) if e.kind() == io::ErrorKind::WouldBlock => {}
                    Err(e) => {
                        eprintln!("[!] Touchscreen read error: {e}");
                        break;
                    }
                }
            }
            if (pollfds[0].revents & (libc::POLLERR | libc::POLLHUP)) != 0 {
                eprintln!("[!] Touchscreen disconnected.");
                break;
            }

            // 2. Kill-switch keyboard events
            for (i, (kdev, kstate)) in kbds.iter_mut().enumerate() {
                if (pollfds[i + 1].revents & libc::POLLIN) != 0 {
                    if let Ok(events) = kdev.fetch_events() {
                        for ev in events {
                            if kstate.feed(ev) {
                                let on = engine.toggle_bypass();
                                eprintln!(
                                    "[*] Hardware kill-switch (Ctrl+Alt+F12): bypass {}",
                                    if on { "ENABLED" } else { "DISABLED" }
                                );
                                stats_dirty = true;
                            }
                        }
                    }
                }
            }
        }

        // 3. SIGUSR1 bypass toggle
        if bypass_flag.swap(false, Ordering::Relaxed) {
            let on = engine.toggle_bypass();
            eprintln!(
                "[*] SIGUSR1 received: bypass {}",
                if on { "ENABLED" } else { "DISABLED" }
            );
            stats_dirty = true;
        }

        // 4. SIGHUP or periodic debounced config hot-reload
        let sig_reload = reload_flag.swap(false, Ordering::Relaxed);
        let periodic_check = last_cfg_check.elapsed() >= Duration::from_secs(2);
        if sig_reload || periodic_check {
            last_cfg_check = Instant::now();
            let cur_sig = file_hash_and_mtime(&opts.config_path);
            if sig_reload || cur_sig != last_cfg_sig {
                last_cfg_sig = cur_sig;
                if let Ok(Some(cfg)) = Config::load(&opts.config_path) {
                    engine.set_zones(cfg.zones, cfg.strict_deadzone);
                    eprintln!(
                        "[*] Reloaded config '{}': {} zone(s), mode={}",
                        opts.config_path.display(),
                        engine.zone_count(),
                        if engine.strict() { "strict" } else { "pass-through" }
                    );
                    stats_dirty = true;
                }
            }
        }

        // 5. Periodic telemetry flush
        if (stats_dirty && last_stats_write.elapsed() >= Duration::from_millis(750))
            || last_stats_write.elapsed() >= Duration::from_secs(3)
        {
            write_stats(&engine);
            last_stats_write = Instant::now();
            stats_dirty = false;
        }
    }

    let _ = dev.ungrab();
    let _ = fs::remove_file(&opts.stats_path);
    eprintln!("[*] Released touchscreen cleanly.");
    Ok(())
}
