//! CLI argument definitions (`clap`) and non-TUI command handlers.

use crate::config::{
    list_profiles, load_profile, save_profile, Config, DaemonStats, DEFAULT_CONFIG_PATH,
    DEFAULT_STATS_PATH,
};
use crate::daemon::{run_daemon, DaemonOptions};
use crate::detect::{run_calibrate_cli, run_detect_cli};
use crate::device::{enumerate_devices, resolve_bounds};
use crate::map::render_terminal_map;
use crate::service::{
    generate_systemd_unit, get_service_status, install_service, reload_or_restart_service,
    signal_service, uninstall_service,
};
use crate::zone::{
    consolidate_zones, estimate_blocked_coverage, find_duplicate_zone, from_pct,
    parse_index_selection, Zone,
};
use clap::Parser;
use std::io::{self, Write};
use std::path::PathBuf;

#[derive(Debug, Parser)]
#[command(
    name = "tdf",
    version,
    about = "Lightweight Linux evdev/uinput touchscreen deadzone filter"
)]
pub struct Cli {
    /// Launch full-screen interactive TUI (default when no action flags given)
    #[arg(long, alias = "menu")]
    pub tui: bool,

    /// Run foreground evdev/uinput filter loop directly
    #[arg(long)]
    pub run: bool,

    /// Show device, service, config, telemetry, and deadzone map status
    #[arg(long)]
    pub status: bool,

    /// List input devices and identify touchscreen digitizers
    #[arg(long)]
    pub list: bool,

    /// Display 2D terminal Braille map of deadzones
    #[arg(long)]
    pub map: bool,

    /// Launch native fullscreen touch grid tester & visual zone editor
    #[arg(long)]
    pub grid_test: bool,

    /// Live ghost-touch detector & DBSCAN clusterer
    #[arg(long)]
    pub detect: bool,

    /// Minimum hits for --detect to report a cluster
    #[arg(long, default_value_t = 2)]
    pub min_hits: usize,

    /// Countdown seconds before --detect starts
    #[arg(long, default_value_t = 3)]
    pub delay: u64,

    /// Auto-stop --detect after N seconds
    #[arg(long)]
    pub duration: Option<u64>,

    /// Interactive 2-tap manual boundary calibration wizard
    #[arg(long)]
    pub calibrate: bool,

    /// Safety padding % for --calibrate
    #[arg(long, default_value_t = 1.5)]
    pub pad_pct: f64,

    /// Show saved deadzones with percentages and visual map
    #[arg(long)]
    pub zones: bool,

    /// Save CLI deadzone flags into --config and reload/restart service
    #[arg(long)]
    pub save: bool,

    /// With --save, replace existing saved zones instead of appending
    #[arg(long)]
    pub replace: bool,

    /// Remove saved deadzone(s) by index or range (e.g. 0 or 1,3-5)
    #[arg(long, value_name = "SPEC")]
    pub remove_zone: Option<String>,

    /// Clear all saved deadzones
    #[arg(long)]
    pub clear_zones: bool,

    /// Merge overlapping circles and remove subsumed zones
    #[arg(long)]
    pub consolidate: bool,

    /// Skip confirmation prompts
    #[arg(short = 'y', long)]
    pub yes: bool,

    /// Snapshot current config into named profile
    #[arg(long, value_name = "NAME")]
    pub save_profile: Option<String>,

    /// Apply a saved profile and reload service
    #[arg(long, value_name = "NAME")]
    pub load_profile: Option<String>,

    /// List saved zone profiles
    #[arg(long)]
    pub list_profiles: bool,

    /// Circular deadzone in raw units: X Y R
    #[arg(long, num_args = 3, value_names = ["X", "Y", "R"])]
    pub point_radius: Vec<i32>,

    /// Circular deadzone in percentages (0..100): X Y R
    #[arg(long, num_args = 3, value_names = ["X", "Y", "R"])]
    pub point_radius_pct: Vec<f64>,

    /// Rectangular deadzone in raw units: X1 Y1 X2 Y2
    #[arg(long, num_args = 4, value_names = ["X1", "Y1", "X2", "Y2"])]
    pub deadzone: Vec<i32>,

    /// Rectangular deadzone in percentages (0..100): X1 Y1 X2 Y2
    #[arg(long, num_args = 4, value_names = ["X1", "Y1", "X2", "Y2"])]
    pub deadzone_pct: Vec<f64>,

    /// Ignore left edge margin percentage
    #[arg(long)]
    pub edge_left: Option<f64>,
    /// Ignore right edge margin percentage
    #[arg(long)]
    pub edge_right: Option<f64>,
    /// Ignore top edge margin percentage
    #[arg(long)]
    pub edge_top: Option<f64>,
    /// Ignore bottom edge margin percentage
    #[arg(long)]
    pub edge_bottom: Option<f64>,

    /// Allowlist hole rectangle in percentages: X1 Y1 X2 Y2
    #[arg(long, num_args = 4, value_names = ["X1", "Y1", "X2", "Y2"])]
    pub exclude_pct: Vec<f64>,

    /// Allowlist hole circle in percentages: X Y R
    #[arg(long, num_args = 3, value_names = ["X", "Y", "R"])]
    pub exclude_circle_pct: Vec<f64>,

    /// Conditional: only drop touches in CLI zones when pressure < N
    #[arg(long)]
    pub min_pressure: Option<i32>,

    /// Conditional: only drop touches in CLI zones when touch_major < N
    #[arg(long)]
    pub min_touch_major: Option<i32>,

    /// Conditional: drop touches in CLI zones held longer than SECS
    #[arg(long)]
    pub max_duration: Option<f64>,

    /// Disable pass-through; drop contacts if they drag into a deadzone
    #[arg(long)]
    pub strict_deadzone: bool,

    /// Select input device by path (/dev/input/eventN) or name substring
    #[arg(long)]
    pub device: Option<String>,

    /// JSON config file path
    #[arg(long, default_value = DEFAULT_CONFIG_PATH)]
    pub config: PathBuf,

    /// Live daemon telemetry JSON path
    #[arg(long, default_value = DEFAULT_STATS_PATH)]
    pub stats_file: PathBuf,

    /// Install and enable touchscreen-deadzone.service
    #[arg(long)]
    pub install_service: bool,

    /// Stop and remove touchscreen-deadzone.service
    #[arg(long)]
    pub uninstall_service: bool,

    /// Print generated systemd unit file without installing
    #[arg(long)]
    pub print_service: bool,

    /// Hot-reload running service config (SIGHUP)
    #[arg(long)]
    pub reload: bool,

    /// Toggle live filter bypass on running service (SIGUSR1)
    #[arg(long)]
    pub bypass_toggle: bool,

    /// Explicit keyboard device for Ctrl+Alt+F12 bypass toggle
    #[arg(long)]
    pub killswitch_device: Option<String>,

    /// Disable hardware Ctrl+Alt+F12 bypass chord listener
    #[arg(long)]
    pub no_killswitch: bool,

    /// Log passed and filtered touch events
    #[arg(long)]
    pub verbose: bool,

    /// Disable ANSI colors in terminal output
    #[arg(long)]
    pub no_color: bool,
}

impl Cli {
    pub fn has_zone_flags(&self) -> bool {
        !self.point_radius.is_empty()
            || !self.point_radius_pct.is_empty()
            || !self.deadzone.is_empty()
            || !self.deadzone_pct.is_empty()
            || self.edge_left.is_some()
            || self.edge_right.is_some()
            || self.edge_top.is_some()
            || self.edge_bottom.is_some()
            || !self.exclude_pct.is_empty()
            || !self.exclude_circle_pct.is_empty()
    }

    pub fn build_cli_zones(&self, bounds: [i32; 4]) -> Vec<Zone> {
        let [xmin, xmax, ymin, ymax] = bounds;
        let xspan = (xmax - xmin).max(1) as f64;
        let mut zones = Vec::new();
        let cond = |z: Zone| {
            z.with_conditions(self.min_pressure, self.min_touch_major, self.max_duration)
        };

        for c in self.point_radius.as_chunks::<3>().0 {
            zones.push(cond(Zone::circle(c[0], c[1], c[2], "cli-circle")));
        }
        for c in self.point_radius_pct.as_chunks::<3>().0 {
            let cx = from_pct(c[0], xmin, xmax);
            let cy = from_pct(c[1], ymin, ymax);
            let r = ((c[2] / 100.0) * xspan).round().max(1.0) as i32;
            zones.push(cond(Zone::circle(cx, cy, r, format!("spot-{:.1}%", c[2]))));
        }
        for r in self.deadzone.as_chunks::<4>().0 {
            zones.push(cond(Zone::rect(r[0], r[1], r[2], r[3], "cli-rect")));
        }
        for r in self.deadzone_pct.as_chunks::<4>().0 {
            zones.push(cond(Zone::rect(
                from_pct(r[0], xmin, xmax),
                from_pct(r[1], ymin, ymax),
                from_pct(r[2], xmin, xmax),
                from_pct(r[3], ymin, ymax),
                "cli-rect-pct",
            )));
        }
        if let Some(p) = self.edge_left {
            zones.push(cond(Zone::rect(
                xmin,
                ymin,
                from_pct(p, xmin, xmax),
                ymax,
                format!("edge-left-{p:.1}%"),
            )));
        }
        if let Some(p) = self.edge_right {
            zones.push(cond(Zone::rect(
                from_pct(100.0 - p, xmin, xmax),
                ymin,
                xmax,
                ymax,
                format!("edge-right-{p:.1}%"),
            )));
        }
        if let Some(p) = self.edge_top {
            zones.push(cond(Zone::rect(
                xmin,
                ymin,
                xmax,
                from_pct(p, ymin, ymax),
                format!("edge-top-{p:.1}%"),
            )));
        }
        if let Some(p) = self.edge_bottom {
            zones.push(cond(Zone::rect(
                xmin,
                from_pct(100.0 - p, ymin, ymax),
                xmax,
                ymax,
                format!("edge-bottom-{p:.1}%"),
            )));
        }
        for r in self.exclude_pct.as_chunks::<4>().0 {
            zones.push(
                Zone::rect(
                    from_pct(r[0], xmin, xmax),
                    from_pct(r[1], ymin, ymax),
                    from_pct(r[2], xmin, xmax),
                    from_pct(r[3], ymin, ymax),
                    "allow-hole",
                )
                .with_allow(true),
            );
        }
        for c in self.exclude_circle_pct.as_chunks::<3>().0 {
            let cx = from_pct(c[0], xmin, xmax);
            let cy = from_pct(c[1], ymin, ymax);
            let r = ((c[2] / 100.0) * xspan).round().max(1.0) as i32;
            zones.push(Zone::circle(cx, cy, r, "allow-hole").with_allow(true));
        }

        zones
    }
}

pub fn dispatch(cli: Cli) -> Result<(), String> {
    let color = !cli.no_color;

    if cli.list {
        let devs = enumerate_devices();
        if devs.is_empty() {
            println!("No readable /dev/input/event* devices (try running with sudo).");
            return Ok(());
        }
        for d in devs {
            let extra = match d.bounds {
                Some([x0, x1, y0, y1]) => format!(
                    " ({}, X:{}..{}, Y:{}..{})",
                    if d.is_mt { "MT-B" } else { "ST" },
                    x0,
                    x1,
                    y0,
                    y1
                ),
                None => String::new(),
            };
            println!(
                "{:<9} {:<20} {}{}",
                d.kind.tag(),
                d.path.display(),
                d.name,
                extra
            );
        }
        return Ok(());
    }

    if cli.print_service {
        print!("{}", generate_systemd_unit(&cli.config.to_string_lossy()));
        return Ok(());
    }

    if cli.uninstall_service {
        let (ok, msg) = uninstall_service();
        println!("[{}] {msg}", if ok { "✓" } else { "!" });
        return if ok { Ok(()) } else { Err(msg) };
    }

    if cli.reload {
        let (ok, msg) = signal_service("SIGHUP");
        println!("[{}] {msg}", if ok { "✓" } else { "!" });
        return if ok { Ok(()) } else { Err(msg) };
    }

    if cli.bypass_toggle {
        let (ok, msg) = signal_service("SIGUSR1");
        println!("[{}] {msg}", if ok { "✓" } else { "!" });
        return if ok { Ok(()) } else { Err(msg) };
    }

    if cli.list_profiles {
        let profs = list_profiles(&cli.config);
        if profs.is_empty() {
            println!("No saved profiles.");
        } else {
            for p in profs {
                println!("  - {p}");
            }
        }
        return Ok(());
    }

    if let Some(ref name) = cli.save_profile {
        let cfg = Config::load(&cli.config)
            .map_err(|e| e.to_string())?
            .unwrap_or_default();
        let path = save_profile(&cli.config, name, &cfg).map_err(|e| e.to_string())?;
        println!("[✓] Saved profile '{name}' -> {}", path.display());
        return Ok(());
    }

    if let Some(ref name) = cli.load_profile {
        let cfg = load_profile(&cli.config, name)
            .map_err(|e| e.to_string())?
            .ok_or_else(|| format!("Profile '{name}' not found."))?;
        cfg.save_atomic(&cli.config).map_err(|e| e.to_string())?;
        let (_, rmsg) = reload_or_restart_service();
        println!("[✓] Loaded profile '{name}' ({} zones). {rmsg}", cfg.zones.len());
        return Ok(());
    }

    let mut cfg = Config::load(&cli.config)
        .map_err(|e| format!("Failed to read config: {e}"))?
        .unwrap_or_default();
    let bounds = resolve_bounds(Some(&cfg), cli.device.as_deref().or(cfg.device.as_deref()));

    if cli.clear_zones {
        if !cli.yes {
            print!("Clear all {} saved zone(s)? [y/N]: ", cfg.zones.len());
            let _ = io::stdout().flush();
            let mut line = String::new();
            let _ = io::stdin().read_line(&mut line);
            if !line.trim().eq_ignore_ascii_case("y") {
                println!("Cancelled.");
                return Ok(());
            }
        }
        cfg.zones.clear();
        cfg.save_atomic(&cli.config).map_err(|e| e.to_string())?;
        let (_, rmsg) = reload_or_restart_service();
        println!("[✓] Cleared all zones. {rmsg}");
        return Ok(());
    }

    if let Some(ref spec) = cli.remove_zone {
        let idxs = parse_index_selection(spec, cfg.zones.len())?;
        for &i in idxs.iter().rev() {
            cfg.zones.remove(i);
        }
        cfg.save_atomic(&cli.config).map_err(|e| e.to_string())?;
        let (_, rmsg) = reload_or_restart_service();
        println!("[✓] Removed {} zone(s). {rmsg}", idxs.len());
        return Ok(());
    }

    if cli.consolidate {
        let (merged, st) = consolidate_zones(&cfg.zones, 0.35);
        cfg.zones = merged;
        cfg.save_atomic(&cli.config).map_err(|e| e.to_string())?;
        let (_, rmsg) = reload_or_restart_service();
        println!(
            "[✓] Consolidated: removed {} subsumed, merged {} circles ({} zones left). {rmsg}",
            st.removed_subsumed,
            st.merged_circles,
            cfg.zones.len()
        );
        return Ok(());
    }

    if cli.status {
        let svc = get_service_status();
        let stats = DaemonStats::read(&cli.stats_file);
        let cov = estimate_blocked_coverage(&cfg.zones, bounds);
        println!("=== Touchscreen Deadzone Filter (tdf v{}) ===", env!("CARGO_PKG_VERSION"));
        println!(
            "Service : {} | active={} | enabled={} | pid={}",
            svc.unit,
            svc.active,
            svc.enabled,
            svc.pid.map(|p| p.to_string()).unwrap_or_else(|| "-".into())
        );
        println!(
            "Config  : {} | zones={} ({:.1}% area) | mode={}",
            cli.config.display(),
            cfg.zones.len(),
            cov,
            if cfg.strict_deadzone { "strict" } else { "pass-through" }
        );
        if let Some(st) = stats {
            println!(
                "Daemon  : device='{}' | bypass={} | blocked={} | passed={}",
                st.device,
                if st.bypass { "ON" } else { "OFF" },
                st.blocked_count,
                st.passed_count
            );
        }
        println!("{}", render_terminal_map(bounds, 44, 12, &cfg.zones, color));
        return Ok(());
    }

    if cli.zones || cli.map {
        if cli.zones {
            println!("Saved zones ({}):", cfg.zones.len());
            for (i, z) in cfg.zones.iter().enumerate() {
                println!("  [{i}] {}", z.format_summary(Some(bounds)));
            }
        }
        println!("{}", render_terminal_map(bounds, 48, 14, &cfg.zones, color));
        return Ok(());
    }

    if cli.detect {
        let (clusters, det_bounds, dev_name) =
            run_detect_cli(cli.device.as_deref(), cli.delay, cli.duration, cli.min_hits)?;
        if !clusters.is_empty() && cli.save {
            let mut added = 0;
            for (i, c) in clusters.iter().enumerate() {
                let z = c.to_zone(i);
                if find_duplicate_zone(&z, &cfg.zones, 15).is_none() {
                    cfg.zones.push(z);
                    added += 1;
                }
            }
            if cfg.device.is_none() {
                cfg.device = Some(dev_name);
            }
            cfg.bounds = Some(det_bounds);
            cfg.save_atomic(&cli.config).map_err(|e| e.to_string())?;
            let (_, rmsg) = reload_or_restart_service();
            println!("[✓] Saved {added} new detected zone(s). {rmsg}");
        }
        return Ok(());
    }

    if cli.calibrate {
        let (zone, cal_bounds, dev_name) = run_calibrate_cli(cli.device.as_deref(), cli.pad_pct)?;
        println!("[+] Calibrated: {}", zone.format_summary(Some(cal_bounds)));
        cfg.zones.push(zone);
        if cfg.device.is_none() {
            cfg.device = Some(dev_name);
        }
        cfg.bounds = Some(cal_bounds);
        cfg.save_atomic(&cli.config).map_err(|e| e.to_string())?;
        let (_, rmsg) = reload_or_restart_service();
        println!("[✓] Saved calibrated zone. {rmsg}");
        return Ok(());
    }

    if cli.grid_test {
        #[cfg(feature = "gui")]
        {
            return crate::grid_ui::run_grid_ui(&cli.config, &cli.stats_file, cli.device.as_deref());
        }
        #[cfg(not(feature = "gui"))]
        {
            return Err("Built without `gui` feature; rebuild with `--features gui`.".into());
        }
    }

    // Handle --save and/or --install-service with CLI zone flags
    let cli_zones = cli.build_cli_zones(bounds);
    if cli.save || cli.install_service {
        if !cli_zones.is_empty() {
            if cli.replace {
                cfg.zones = cli_zones;
            } else {
                for z in cli_zones {
                    if find_duplicate_zone(&z, &cfg.zones, 15).is_none() {
                        cfg.zones.push(z);
                    }
                }
            }
        }
        if cli.strict_deadzone {
            cfg.strict_deadzone = true;
        }
        if let Some(ref d) = cli.device {
            cfg.device = Some(d.clone());
        }
        cfg.bounds = Some(bounds);
        cfg.save_atomic(&cli.config).map_err(|e| e.to_string())?;
        println!(
            "[✓] Saved {} zone(s) to {}",
            cfg.zones.len(),
            cli.config.display()
        );
        if cli.install_service {
            let (ok, msg) = install_service(&cli.config.to_string_lossy());
            println!("[{}] {msg}", if ok { "✓" } else { "!" });
            return if ok { Ok(()) } else { Err(msg) };
        }
        let (_, rmsg) = reload_or_restart_service();
        println!("[*] {rmsg}");
        return Ok(());
    }

    // Foreground filter daemon (--run or CLI zone flags without --save)
    if cli.run || cli.has_zone_flags() {
        let zones = if !cli_zones.is_empty() {
            cli_zones
        } else {
            cfg.zones
        };
        let strict = cli.strict_deadzone || cfg.strict_deadzone;
        return run_daemon(DaemonOptions {
            device_spec: cli.device.or(cfg.device),
            config_path: cli.config,
            stats_path: cli.stats_file,
            initial_zones: zones,
            strict_deadzone: strict,
            killswitch_enabled: !cli.no_killswitch,
            killswitch_device: cli.killswitch_device,
            verbose: cli.verbose,
        });
    }

    // Default: launch 4-tab ratatui TUI
    crate::tui::run_tui(cli.config, cli.stats_file, cli.device)
}
