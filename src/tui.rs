//! 4-tab `ratatui` TUI matching the Python `tdf` visual layout & asset placement
//! (Dashboard 2x2 grid, Detect stats+heatmap+clusters, Zones list+map+inspector)
//! plus a `netusage`-style Service tab and one-key launch into the native Grid Test.

use crate::config::{Config, DaemonStats};
use crate::detect::{cluster_hits, DetectedCluster, LiveTouchReader};
use crate::device::{enumerate_devices, resolve_bounds, DeviceKind};
use crate::map::{compute_braille_map, CellState};
use crate::service::{
    control_service, get_service_logs, get_service_status, install_service,
    reload_or_restart_service, signal_service, DaemonProcStats, ProcResourceSampler, ServiceStatus,
};
use crate::zone::{
    consolidate_zones, estimate_blocked_coverage, find_duplicate_zone, find_subsumed_zones,
    ZoneShape,
};
use crossterm::event::{self, Event, KeyCode, KeyEventKind, KeyModifiers};
use crossterm::terminal::{
    disable_raw_mode, enable_raw_mode, EnterAlternateScreen, LeaveAlternateScreen,
};
use crossterm::ExecutableCommand;
use ratatui::backend::CrosstermBackend;
use ratatui::layout::{Constraint, Direction, Layout, Rect};
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, Borders, Clear, List, ListItem, Paragraph, Wrap};
use ratatui::{Frame, Terminal};
use std::collections::HashMap;
use std::io;
use std::path::PathBuf;
use std::time::{Duration, Instant};

const TABS: [&str; 4] = [
    "[1] Dashboard",
    "[2] Detect",
    "[3] Zones & Map",
    "[4] Service",
];

struct App {
    config_path: PathBuf,
    stats_path: PathBuf,
    device_spec: Option<String>,

    tab: usize,
    should_quit: bool,
    show_help: bool,
    launch_grid: bool,

    cfg: Config,
    bounds: [i32; 4],
    svc_status: ServiceStatus,
    daemon_stats: Option<DaemonStats>,
    proc_sampler: ProcResourceSampler,
    proc_stats: DaemonProcStats,
    touch_count: usize,
    dev_path_str: String,
    virt_path_str: String,
    is_mt: bool,
    logs: Vec<String>,

    // Dashboard focus: false = Saved Deadzones (left), true = Service Logs (right)
    dash_focus_logs: bool,
    dash_zone_scroll: usize,

    // Detect tab
    capturing: bool,
    capture_started: Option<Instant>,
    capture_virtual: bool,
    reader: Option<LiveTouchReader>,
    hits: HashMap<(i32, i32), usize>,
    total_samples: usize,
    min_hits: usize,
    clusters: Vec<DetectedCluster>,
    cluster_checked: Vec<bool>,
    cluster_sel: usize,

    // Zones tab
    zone_sel: usize,
    editing_zone: bool,

    // Service & Dashboard log viewport
    svc_log_scroll: usize,
    svc_log_follow: bool,
    svc_log_hscroll: usize,
    svc_log_vis: usize,

    // Toast
    toast: Option<(String, bool, Instant)>,
    last_refresh: Instant,
}

impl App {
    fn new(config_path: PathBuf, stats_path: PathBuf, device_spec: Option<String>) -> Self {
        let cfg = Config::load(&config_path).ok().flatten().unwrap_or_default();
        let bounds = resolve_bounds(Some(&cfg), device_spec.as_deref().or(cfg.device.as_deref()));
        let mut app = Self {
            config_path,
            stats_path,
            device_spec,
            tab: 0,
            should_quit: false,
            show_help: false,
            launch_grid: false,
            cfg,
            bounds,
            svc_status: ServiceStatus::default(),
            daemon_stats: None,
            proc_sampler: ProcResourceSampler::default(),
            proc_stats: DaemonProcStats::default(),
            touch_count: 0,
            dev_path_str: String::new(),
            virt_path_str: String::new(),
            is_mt: true,
            logs: Vec::new(),
            dash_focus_logs: false,
            dash_zone_scroll: 0,
            capturing: false,
            capture_started: None,
            capture_virtual: true,
            reader: None,
            hits: HashMap::new(),
            total_samples: 0,
            min_hits: 3,
            clusters: Vec::new(),
            cluster_checked: Vec::new(),
            cluster_sel: 0,
            zone_sel: 0,
            editing_zone: false,
            svc_log_scroll: 0,
            svc_log_follow: true,
            svc_log_hscroll: 0,
            svc_log_vis: 10,
            toast: None,
            last_refresh: Instant::now() - Duration::from_secs(10),
        };
        app.refresh(true);
        app
    }

    fn set_toast(&mut self, msg: impl Into<String>, is_err: bool) {
        self.toast = Some((msg.into(), is_err, Instant::now()));
    }

    fn refresh(&mut self, include_logs: bool) {
        if let Ok(Some(c)) = Config::load(&self.config_path) {
            self.cfg = c;
        }
        self.bounds = resolve_bounds(
            Some(&self.cfg),
            self.device_spec.as_deref().or(self.cfg.device.as_deref()),
        );
        self.svc_status = get_service_status();
        self.daemon_stats = DaemonStats::read(&self.stats_path);
        let pid = self
            .daemon_stats
            .as_ref()
            .and_then(|s| s.pid)
            .or(self.svc_status.pid);
        self.proc_stats = self.proc_sampler.sample(pid);

        let devs = enumerate_devices();
        self.touch_count = devs.iter().filter(|d| d.kind == DeviceKind::Touch).count();
        if let Some(t) = devs.iter().find(|d| d.kind == DeviceKind::Touch) {
            self.dev_path_str = format!("{} ({})", t.name, t.path.display());
            self.is_mt = t.is_mt;
        }
        if let Some(v) = devs.iter().find(|d| d.kind == DeviceKind::Virtual) {
            self.virt_path_str = format!("ACTIVE ({})", v.path.display());
        } else {
            self.virt_path_str = "INACTIVE".into();
        }

        if include_logs || self.tab == 0 || self.tab == 3 {
            self.logs = get_service_logs(100);
        }
        if !self.cfg.zones.is_empty() {
            self.zone_sel = self.zone_sel.min(self.cfg.zones.len() - 1);
        } else {
            self.zone_sel = 0;
        }
        self.last_refresh = Instant::now();
    }

    fn save_and_reload(&mut self, label: &str) {
        self.cfg.bounds = Some(self.bounds);
        match self.cfg.save_atomic(&self.config_path) {
            Ok(()) => {
                let (_, rmsg) = reload_or_restart_service();
                self.set_toast(format!("{label}. {rmsg}"), false);
            }
            Err(e) => self.set_toast(format!("Save failed (try sudo): {e}"), true),
        }
    }

    fn tick(&mut self) {
        if self.capturing {
            if let Some(ref mut r) = self.reader {
                let pts = r.poll_points();
                if !pts.is_empty() {
                    for pt in pts {
                        *self.hits.entry(pt).or_insert(0) += 1;
                        self.total_samples += 1;
                    }
                    self.recluster();
                }
            }
        }
        if self.last_refresh.elapsed() >= Duration::from_secs(2) {
            self.refresh(self.tab == 0 || self.tab == 3);
        }
        if let Some((_, _, ts)) = self.toast {
            if ts.elapsed() >= Duration::from_secs(5) {
                self.toast = None;
            }
        }
    }

    fn recluster(&mut self) {
        self.clusters = cluster_hits(&self.hits, self.bounds, self.min_hits);
        self.cluster_checked = self
            .clusters
            .iter()
            .map(|c| c.kind == crate::detect::ClusterKind::Ghost)
            .collect();
        if !self.clusters.is_empty() {
            self.cluster_sel = self.cluster_sel.min(self.clusters.len() - 1);
        } else {
            self.cluster_sel = 0;
        }
    }

    fn toggle_capture(&mut self) {
        if self.capturing {
            self.capturing = false;
            self.capture_started = None;
            self.reader = None;
            self.recluster();
            self.set_toast(
                format!(
                    "Capture stopped: {} samples, {} cluster(s).",
                    self.total_samples,
                    self.clusters.len()
                ),
                false,
            );
        } else {
            match LiveTouchReader::open(self.device_spec.as_deref(), self.capture_virtual) {
                Ok(r) => {
                    self.bounds = r.bounds;
                    let name = r.dev_name.clone();
                    self.reader = Some(r);
                    self.hits.clear();
                    self.total_samples = 0;
                    self.clusters.clear();
                    self.cluster_checked.clear();
                    self.capturing = true;
                    self.capture_started = Some(Instant::now());
                    self.set_toast(format!("Capturing on '{name}'..."), false);
                }
                Err(e) => self.set_toast(e, true),
            }
        }
    }

    fn scroll_logs(&mut self, code: KeyCode) -> bool {
        let total = self.logs.len();
        let max_scroll = total.saturating_sub(self.svc_log_vis);
        match code {
            KeyCode::Up | KeyCode::Char('k') => {
                self.svc_log_follow = false;
                self.svc_log_scroll = self.svc_log_scroll.saturating_sub(1);
                true
            }
            KeyCode::Down | KeyCode::Char('j') => {
                self.svc_log_scroll = (self.svc_log_scroll + 1).min(max_scroll);
                if self.svc_log_scroll >= max_scroll {
                    self.svc_log_follow = true;
                }
                true
            }
            KeyCode::PageUp => {
                self.svc_log_follow = false;
                self.svc_log_scroll = self.svc_log_scroll.saturating_sub(8);
                true
            }
            KeyCode::PageDown => {
                self.svc_log_scroll = (self.svc_log_scroll + 8).min(max_scroll);
                if self.svc_log_scroll >= max_scroll {
                    self.svc_log_follow = true;
                }
                true
            }
            KeyCode::Home => {
                self.svc_log_follow = false;
                self.svc_log_scroll = 0;
                true
            }
            KeyCode::End => {
                self.svc_log_follow = true;
                self.svc_log_scroll = max_scroll;
                true
            }
            KeyCode::Char('h') | KeyCode::Char('<') => {
                self.svc_log_hscroll = self.svc_log_hscroll.saturating_sub(4);
                true
            }
            KeyCode::Char('l') | KeyCode::Char('>') => {
                self.svc_log_hscroll = self.svc_log_hscroll.saturating_add(4);
                true
            }
            KeyCode::Char('0') => {
                self.svc_log_hscroll = 0;
                true
            }
            _ => false,
        }
    }

    fn handle_key(&mut self, code: KeyCode, mods: KeyModifiers) {
        if self.show_help {
            self.show_help = false;
            return;
        }
        if code == KeyCode::Char('c') && mods.contains(KeyModifiers::CONTROL) {
            self.should_quit = true;
            return;
        }

        if self.tab == 2 && self.editing_zone {
            self.handle_zone_edit_key(code, mods);
            return;
        }

        match code {
            KeyCode::Char('q') => {
                self.should_quit = true;
                return;
            }
            KeyCode::Char('?') => {
                self.show_help = true;
                return;
            }
            KeyCode::Char('1') => {
                self.tab = 0;
                return;
            }
            KeyCode::Char('2') => {
                self.tab = 1;
                return;
            }
            KeyCode::Char('3') => {
                self.tab = 2;
                return;
            }
            KeyCode::Char('4') => {
                self.tab = 3;
                self.refresh(true);
                return;
            }
            KeyCode::Tab => {
                self.tab = (self.tab + 1) % TABS.len();
                if self.tab == 0 || self.tab == 3 {
                    self.refresh(true);
                }
                return;
            }
            KeyCode::BackTab => {
                self.tab = (self.tab + TABS.len() - 1) % TABS.len();
                if self.tab == 0 || self.tab == 3 {
                    self.refresh(true);
                }
                return;
            }
            _ => {}
        }

        match self.tab {
            0 => self.handle_dashboard_key(code),
            1 => self.handle_detect_key(code),
            2 => self.handle_zones_key(code),
            3 => self.handle_service_key(code),
            _ => {}
        }
    }

    fn handle_dashboard_key(&mut self, code: KeyCode) {
        if code == KeyCode::Char('w') {
            self.dash_focus_logs = !self.dash_focus_logs;
            return;
        }
        if self.dash_focus_logs && self.scroll_logs(code) {
            return;
        }
        match code {
            KeyCode::Up | KeyCode::Char('k') => {
                self.dash_zone_scroll = self.dash_zone_scroll.saturating_sub(1);
            }
            KeyCode::Down | KeyCode::Char('j') => {
                if !self.cfg.zones.is_empty() {
                    self.dash_zone_scroll =
                        (self.dash_zone_scroll + 1).min(self.cfg.zones.len().saturating_sub(1));
                }
            }
            KeyCode::Char('g') | KeyCode::Char('G') => self.launch_grid = true,
            KeyCode::Char('d') | KeyCode::Char('D') => self.tab = 1,
            KeyCode::Char('m') | KeyCode::Char('M') => {
                self.cfg.strict_deadzone = !self.cfg.strict_deadzone;
                let mode = if self.cfg.strict_deadzone { "Strict" } else { "Pass-Through" };
                self.save_and_reload(&format!("Mode -> {mode}"));
            }
            KeyCode::Char('p') | KeyCode::Char('P') => {
                let (ok, msg) = signal_service("SIGUSR1");
                self.set_toast(msg, !ok);
                self.refresh(false);
            }
            KeyCode::Char('r') | KeyCode::Char('R') => {
                let (ok, msg) = control_service("restart");
                self.set_toast(msg, !ok);
                self.refresh(true);
            }
            _ => {}
        }
    }

    fn handle_detect_key(&mut self, code: KeyCode) {
        match code {
            KeyCode::Enter | KeyCode::Char(' ') => self.toggle_capture(),
            KeyCode::Char('v') => {
                self.capture_virtual = !self.capture_virtual;
                self.set_toast(
                    format!(
                        "Detect target: {}",
                        if self.capture_virtual { "Auto (Virtual if active)" } else { "Raw Physical" }
                    ),
                    false,
                );
            }
            KeyCode::Char('[') => {
                self.min_hits = self.min_hits.saturating_sub(1).max(1);
                self.recluster();
            }
            KeyCode::Char(']') => {
                self.min_hits = (self.min_hits + 1).min(500);
                self.recluster();
            }
            KeyCode::Up | KeyCode::Char('k') => {
                self.cluster_sel = self.cluster_sel.saturating_sub(1);
            }
            KeyCode::Down | KeyCode::Char('j') => {
                if !self.clusters.is_empty() {
                    self.cluster_sel = (self.cluster_sel + 1).min(self.clusters.len() - 1);
                }
            }
            KeyCode::Char('x') => {
                if let Some(flag) = self.cluster_checked.get_mut(self.cluster_sel) {
                    *flag = !*flag;
                }
            }
            KeyCode::Char('a') => {
                for f in &mut self.cluster_checked {
                    *f = true;
                }
            }
            KeyCode::Char('n') => {
                for f in &mut self.cluster_checked {
                    *f = false;
                }
            }
            KeyCode::Char('s') => {
                let mut added = 0usize;
                for (i, (c, &chk)) in self
                    .clusters
                    .iter()
                    .zip(self.cluster_checked.iter())
                    .enumerate()
                {
                    if !chk {
                        continue;
                    }
                    let z = c.to_zone(i);
                    if find_duplicate_zone(&z, &self.cfg.zones, 15).is_none() {
                        self.cfg.zones.push(z);
                        added += 1;
                    }
                }
                if added > 0 {
                    self.save_and_reload(&format!("Saved {added} detected zone(s)"));
                } else {
                    self.set_toast("No new checked clusters to save.", true);
                }
            }
            _ => {}
        }
    }

    fn handle_zones_key(&mut self, code: KeyCode) {
        match code {
            KeyCode::Up | KeyCode::Char('k') => {
                self.zone_sel = self.zone_sel.saturating_sub(1);
            }
            KeyCode::Down | KeyCode::Char('j') => {
                if !self.cfg.zones.is_empty() {
                    self.zone_sel = (self.zone_sel + 1).min(self.cfg.zones.len() - 1);
                }
            }
            KeyCode::Char('e') if !self.cfg.zones.is_empty() => {
                self.editing_zone = true;
                self.set_toast("Edit mode: Arrows/hjkl move, +/- resize, Enter save, Esc revert", false);
            }
            KeyCode::Char('d') if !self.cfg.zones.is_empty() => {
                self.cfg.zones.remove(self.zone_sel);
                if self.zone_sel >= self.cfg.zones.len() && self.zone_sel > 0 {
                    self.zone_sel -= 1;
                }
                self.save_and_reload("Deleted zone");
            }
            KeyCode::Char('X') if !self.cfg.zones.is_empty() => {
                self.cfg.zones.clear();
                self.zone_sel = 0;
                self.save_and_reload("Cleared all zones");
            }
            KeyCode::Char('m') => {
                let (merged, st) = consolidate_zones(&self.cfg.zones, 0.35);
                self.cfg.zones = merged;
                self.zone_sel = 0;
                self.save_and_reload(&format!(
                    "Merged {} circles, removed {} subsumed",
                    st.merged_circles, st.removed_subsumed
                ));
            }
            KeyCode::Char('t') => {
                self.cfg.strict_deadzone = !self.cfg.strict_deadzone;
                let mode = if self.cfg.strict_deadzone { "Strict" } else { "Pass-Through" };
                self.save_and_reload(&format!("Mode -> {mode}"));
            }
            KeyCode::Char('g') => self.launch_grid = true,
            _ => {}
        }
    }

    fn handle_zone_edit_key(&mut self, code: KeyCode, mods: KeyModifiers) {
        let [xmin, xmax, ymin, ymax] = self.bounds;
        let factor = if mods.contains(KeyModifiers::SHIFT) { 0.0025 } else { 0.01 };
        let dx = ((xmax - xmin) as f64 * factor).round().max(1.0) as i32;
        let dy = ((ymax - ymin) as f64 * factor).round().max(1.0) as i32;

        let Some(z) = self.cfg.zones.get_mut(self.zone_sel) else {
            self.editing_zone = false;
            return;
        };

        match code {
            KeyCode::Enter => {
                self.editing_zone = false;
                self.save_and_reload("Updated zone");
            }
            KeyCode::Esc => {
                self.editing_zone = false;
                self.refresh(false);
                self.set_toast("Edit reverted.", false);
            }
            KeyCode::Left | KeyCode::Char('h') | KeyCode::Char('H') => match &mut z.shape {
                ZoneShape::Circle { cx, .. } => *cx = (*cx - dx).clamp(xmin, xmax),
                ZoneShape::Rect { x1, x2, .. } => {
                    let w = *x2 - *x1;
                    *x1 = (*x1 - dx).clamp(xmin, xmax - w);
                    *x2 = *x1 + w;
                }
            },
            KeyCode::Right | KeyCode::Char('l') | KeyCode::Char('L') => match &mut z.shape {
                ZoneShape::Circle { cx, .. } => *cx = (*cx + dx).clamp(xmin, xmax),
                ZoneShape::Rect { x1, x2, .. } => {
                    let w = *x2 - *x1;
                    *x2 = (*x2 + dx).clamp(xmin + w, xmax);
                    *x1 = *x2 - w;
                }
            },
            KeyCode::Up | KeyCode::Char('k') | KeyCode::Char('K') => match &mut z.shape {
                ZoneShape::Circle { cy, .. } => *cy = (*cy - dy).clamp(ymin, ymax),
                ZoneShape::Rect { y1, y2, .. } => {
                    let h = *y2 - *y1;
                    *y1 = (*y1 - dy).clamp(ymin, ymax - h);
                    *y2 = *y1 + h;
                }
            },
            KeyCode::Down | KeyCode::Char('j') | KeyCode::Char('J') => match &mut z.shape {
                ZoneShape::Circle { cy, .. } => *cy = (*cy + dy).clamp(ymin, ymax),
                ZoneShape::Rect { y1, y2, .. } => {
                    let h = *y2 - *y1;
                    *y2 = (*y2 + dy).clamp(ymin + h, ymax);
                    *y1 = *y2 - h;
                }
            },
            KeyCode::Char('+') | KeyCode::Char('=') => match &mut z.shape {
                ZoneShape::Circle { radius, .. } => *radius = (*radius + dx).min((xmax - xmin) / 2),
                ZoneShape::Rect { x1, y1, x2, y2 } => {
                    *x1 = (*x1 - dx).max(xmin);
                    *x2 = (*x2 + dx).min(xmax);
                    *y1 = (*y1 - dy).max(ymin);
                    *y2 = (*y2 + dy).min(ymax);
                }
            },
            KeyCode::Char('-') => match &mut z.shape {
                ZoneShape::Circle { radius, .. } => *radius = (*radius - dx).max(5),
                ZoneShape::Rect { x1, y1, x2, y2 } => {
                    if *x2 - *x1 > dx * 2 + 10 {
                        *x1 += dx;
                        *x2 -= dx;
                    }
                    if *y2 - *y1 > dy * 2 + 10 {
                        *y1 += dy;
                        *y2 -= dy;
                    }
                }
            },
            _ => {}
        }
    }

    fn handle_service_key(&mut self, code: KeyCode) {
        if self.scroll_logs(code) {
            return;
        }
        match code {
            KeyCode::Char('S') => {
                let (ok, msg) = control_service("start");
                self.set_toast(msg, !ok);
                self.refresh(true);
            }
            KeyCode::Char('T') => {
                let (ok, msg) = control_service("stop");
                self.set_toast(msg, !ok);
                self.refresh(true);
            }
            KeyCode::Char('R') => {
                let (ok, msg) = control_service("restart");
                self.set_toast(msg, !ok);
                self.refresh(true);
            }
            KeyCode::Char('E') => {
                let (ok, msg) = control_service("enable");
                self.set_toast(msg, !ok);
                self.refresh(true);
            }
            KeyCode::Char('I') => {
                let (ok, msg) = install_service(&self.config_path.to_string_lossy());
                self.set_toast(msg, !ok);
                self.refresh(true);
            }
            KeyCode::Char('H') => {
                let (ok, msg) = signal_service("SIGHUP");
                self.set_toast(msg, !ok);
                self.refresh(true);
            }
            KeyCode::Char('P') => {
                let (ok, msg) = signal_service("SIGUSR1");
                self.set_toast(msg, !ok);
                self.refresh(false);
            }
            _ => {}
        }
    }

    fn draw(&mut self, f: &mut Frame) {
        let area = f.area();
        let rows = Layout::default()
            .direction(Direction::Vertical)
            .constraints([
                Constraint::Length(1), // Top accent banner
                Constraint::Length(1), // Flat tab bar
                Constraint::Min(10),   // Main content
                Constraint::Length(1), // Bottom keybind / toast footer
            ])
            .split(area);

        self.draw_header(f, rows[0], rows[1]);

        match self.tab {
            0 => self.draw_dashboard(f, rows[2]),
            1 => self.draw_detect(f, rows[2]),
            2 => self.draw_zones(f, rows[2]),
            3 => self.draw_service_tab(f, rows[2]),
            _ => {}
        }

        self.draw_footer(f, rows[3]);

        if self.show_help {
            self.draw_help_modal(f, area);
        }
    }

    /// 2-line Python-matching header: accent banner + flat tab strip.
    fn draw_header(&self, f: &mut Frame, banner_area: Rect, tab_area: Rect) {
        let mode_lbl = if self.daemon_stats.as_ref().is_some_and(|s| s.bypass) {
            "BYPASS"
        } else if self.cfg.strict_deadzone {
            "STRICT"
        } else {
            "PASS-THROUGH"
        };
        let svc_lbl = if self.svc_status.active == "active" {
            "SVC:ACTIVE"
        } else {
            "SVC:STOPPED"
        };
        let perm_lbl = if unsafe { libc::geteuid() } == 0 {
            "ROOT"
        } else {
            "READ-ONLY"
        };
        let left = " tdf Touchscreen Deadzone Filter";
        let right = format!("{mode_lbl} | {svc_lbl} | {perm_lbl} ");
        let pad = (banner_area.width as usize).saturating_sub(left.len() + right.len());
        let banner_txt = format!("{left}{}{right}", " ".repeat(pad));
        let banner = Paragraph::new(Line::from(Span::styled(
            banner_txt,
            Style::default()
                .fg(Color::White)
                .bg(Color::Rgb(115, 110, 225))
                .add_modifier(Modifier::BOLD),
        )));
        f.render_widget(banner, banner_area);

        // Flat tab strip
        let mut tab_spans = vec![Span::raw(" ")];
        for (i, &label) in TABS.iter().enumerate() {
            if i == self.tab {
                tab_spans.push(Span::styled(
                    format!(" {label} "),
                    Style::default()
                        .fg(Color::Black)
                        .bg(Color::Cyan)
                        .add_modifier(Modifier::BOLD),
                ));
            } else {
                tab_spans.push(Span::styled(
                    format!(" {label} "),
                    Style::default().fg(Color::Cyan),
                ));
            }
            tab_spans.push(Span::raw(" "));
        }
        f.render_widget(Paragraph::new(Line::from(tab_spans)), tab_area);
    }

    /// 1-line bottom keybind bar matching Python's yellow-key + white-label footer.
    fn draw_footer(&self, f: &mut Frame, area: Rect) {
        if let Some((ref msg, is_err, _)) = self.toast {
            let line = Line::from(Span::styled(
                format!(" {msg}"),
                Style::default()
                    .fg(if is_err { Color::LightRed } else { Color::LightGreen })
                    .add_modifier(Modifier::BOLD),
            ));
            f.render_widget(Paragraph::new(line), area);
            return;
        }

        let pairs: &[(&str, &str)] = match self.tab {
            0 => &[
                ("1-4", ":Tabs "),
                ("Up/Dn", ":Scroll "),
                ("w", ":Focus "),
                ("D", ":Detect "),
                ("G", ":Grid "),
                ("M", ":Mode "),
                ("P", ":Bypass "),
                ("R", ":Restart "),
                ("?", ":Help "),
                ("q", ":Quit"),
            ],
            1 => &[
                ("Space", ":Start/Stop "),
                ("[/]", ":MinHits "),
                ("v", ":Target "),
                ("x", ":Mark "),
                ("a/n", ":All/None "),
                ("s", ":Save "),
                ("?", ":Help "),
                ("q", ":Quit"),
            ],
            2 if self.editing_zone => &[
                ("Arrows/hjkl", ":Move "),
                ("+/-", ":Resize "),
                ("Shift", ":Fine "),
                ("Enter", ":Save "),
                ("Esc", ":Revert"),
            ],
            2 => &[
                ("Up/Dn", ":Select "),
                ("e", ":Edit "),
                ("m", ":Merge "),
                ("d", ":Delete "),
                ("X", ":Clear "),
                ("t", ":Mode "),
                ("g", ":Grid "),
                ("q", ":Quit"),
            ],
            _ => &[
                ("S", ":Start "),
                ("T", ":Stop "),
                ("R", ":Restart "),
                ("E", ":Enable "),
                ("I", ":Install "),
                ("H", ":Reload "),
                ("P", ":Bypass "),
                ("h/l/0", ":Pan "),
                ("q", ":Quit"),
            ],
        };

        let mut spans = vec![Span::raw(" ")];
        for &(k, desc) in pairs {
            spans.push(Span::styled(
                k,
                Style::default().fg(Color::Yellow).add_modifier(Modifier::BOLD),
            ));
            spans.push(Span::styled(desc, Style::default().fg(Color::White)));
        }
        f.render_widget(
            Paragraph::new(Line::from(spans)).style(Style::default().bg(Color::Rgb(24, 26, 36))),
            area,
        );
    }

    /// Centered aspect-ratio-preserving framed Braille map with 0%/50%/100% rulers & legend,
    /// matching Python's `_draw_curses_grid`.
    fn draw_framed_map(
        &self,
        f: &mut Frame,
        area: Rect,
        title: &str,
        selected: Option<usize>,
        hits: Option<&HashMap<(i32, i32), usize>>,
    ) {
        let block = Block::default()
            .title(format!(" {title} "))
            .borders(Borders::ALL)
            .border_style(Style::default().fg(Color::Cyan));
        let inner = block.inner(area);
        f.render_widget(block, area);

        if inner.width < 16 || inner.height < 6 {
            return;
        }

        // Aspect ratio ~16:9 in terminal cells (cells are ~2x taller than wide)
        let max_grid_h = (inner.height as usize).saturating_sub(4).max(3);
        let max_grid_w = (inner.width as usize).saturating_sub(8).max(10);
        let [xmin, xmax, ymin, ymax] = self.bounds;
        let aspect = ((xmax - xmin).max(1) as f64) / ((ymax - ymin).max(1) as f64);
        let mut grid_h = max_grid_h;
        let mut grid_w = ((grid_h as f64) * aspect * 2.0).round() as usize;
        if grid_w > max_grid_w {
            grid_w = max_grid_w;
            grid_h = ((grid_w as f64) / (aspect * 2.0)).round().max(3.0) as usize;
            grid_h = grid_h.min(max_grid_h);
        }

        let grid = compute_braille_map(
            self.bounds,
            grid_w,
            grid_h,
            &self.cfg.zones,
            selected,
            hits,
            self.min_hits,
        );

        let left_margin = 5usize; // "100% "
        let total_w = left_margin + grid_w + 2;
        let pad_x = (inner.width as usize).saturating_sub(total_w) / 2;
        let pad_str = " ".repeat(pad_x);

        let mut lines: Vec<Line> = Vec::with_capacity(grid_h + 4);

        // Top percentage ruler: 0%   50%   100%
        let mid_gap = grid_w.saturating_sub(2 + 3 + 4) / 2;
        let right_gap = grid_w.saturating_sub(2 + 3 + 4 + mid_gap);
        lines.push(Line::from(Span::styled(
            format!(
                "{pad_str}{}0%{}50%{}100%",
                " ".repeat(left_margin + 1),
                " ".repeat(mid_gap),
                " ".repeat(right_gap)
            ),
            Style::default().fg(Color::DarkGray),
        )));

        // Top box border
        lines.push(Line::from(Span::styled(
            format!("{pad_str}{}┌{}┐", " ".repeat(left_margin), "─".repeat(grid_w)),
            Style::default().fg(Color::DarkGray),
        )));

        for (r, row) in grid.into_iter().enumerate() {
            let y_lbl = if r == 0 {
                "  0% "
            } else if r == grid_h / 2 {
                " 50% "
            } else if r + 1 == grid_h {
                "100% "
            } else {
                "     "
            };
            let mut spans = Vec::with_capacity(grid_w + 4);
            spans.push(Span::styled(
                format!("{pad_str}{y_lbl}│"),
                Style::default().fg(Color::DarkGray),
            ));
            for c in row {
                let color = match c.state {
                    CellState::Empty => Color::DarkGray,
                    CellState::Blocked => Color::LightRed,
                    CellState::AllowHole => Color::LightGreen,
                    CellState::Selected => Color::Yellow,
                    CellState::HeatLow => Color::Cyan,
                    CellState::HeatMed => Color::Yellow,
                    CellState::HeatHigh => Color::LightRed,
                };
                spans.push(Span::styled(c.ch.to_string(), Style::default().fg(color)));
            }
            spans.push(Span::styled("│", Style::default().fg(Color::DarkGray)));
            lines.push(Line::from(spans));
        }

        // Bottom box border
        lines.push(Line::from(Span::styled(
            format!("{pad_str}{}└{}┘", " ".repeat(left_margin), "─".repeat(grid_w)),
            Style::default().fg(Color::DarkGray),
        )));

        // Legend line
        lines.push(Line::from(vec![
            Span::raw(format!("{pad_str}{}", " ".repeat(left_margin))),
            Span::styled("· ", Style::default().fg(Color::DarkGray)),
            Span::styled("active  ", Style::default().fg(Color::Gray)),
            Span::styled("⣿ ", Style::default().fg(Color::LightRed)),
            Span::styled("blocked  ", Style::default().fg(Color::Gray)),
            Span::styled("⣿ ", Style::default().fg(Color::LightGreen)),
            Span::styled("allow", Style::default().fg(Color::Gray)),
        ]));

        f.render_widget(Paragraph::new(lines), inner);
    }

    /// Tab 1: 2x2 Quadrant Dashboard matching `docs/tui-dashboard.png`.
    fn draw_dashboard(&mut self, f: &mut Frame, area: Rect) {
        let top_h = (area.height * 40 / 100).clamp(12, 16);
        let v_split = Layout::default()
            .direction(Direction::Vertical)
            .constraints([Constraint::Length(top_h), Constraint::Min(6)])
            .split(area);

        let top_cols = Layout::default()
            .direction(Direction::Horizontal)
            .constraints([Constraint::Percentage(50), Constraint::Percentage(50)])
            .split(v_split[0]);

        let bot_cols = Layout::default()
            .direction(Direction::Horizontal)
            .constraints([Constraint::Percentage(50), Constraint::Percentage(50)])
            .split(v_split[1]);

        // 1. Top-Left: System & Device
        let cov = estimate_blocked_coverage(&self.cfg.zones, self.bounds);
        let n_circles = self
            .cfg
            .zones
            .iter()
            .filter(|z| !z.allow && matches!(z.shape, ZoneShape::Circle { .. }))
            .count();
        let n_rects = self
            .cfg
            .zones
            .iter()
            .filter(|z| !z.allow && matches!(z.shape, ZoneShape::Rect { .. }))
            .count();
        let n_allows = self.cfg.zones.iter().filter(|z| z.allow).count();
        let st = self.daemon_stats.as_ref();
        let rss = self
            .proc_stats
            .rss_mb
            .map(|m| format!("{m:.1} MB RSS"))
            .unwrap_or_else(|| "- RSS".into());
        let cpu = self
            .proc_stats
            .cpu_pct
            .map(|c| format!("{c:.1}% CPU"))
            .unwrap_or_else(|| "- CPU".into());
        let pid_str = self
            .svc_status
            .pid
            .map(|p| format!("PID {p}"))
            .unwrap_or_else(|| "PID -".into());

        let dev_lbl = if !self.dev_path_str.is_empty() {
            self.dev_path_str.clone()
        } else {
            st.map(|s| s.device.clone())
                .filter(|s| !s.is_empty())
                .or_else(|| self.cfg.device.clone())
                .unwrap_or_else(|| "auto-detect".into())
        };
        let [xmin, xmax, ymin, ymax] = self.bounds;
        let svc_color = if self.svc_status.active == "active" {
            Color::LightGreen
        } else {
            Color::DarkGray
        };

        let sys_lines = vec![
            kv_line("Device:  ", &dev_lbl, Color::White),
            kv_line(
                "Proto:   ",
                if self.is_mt { "Multi-Touch (MT-B)" } else { "Single-Touch (ST)" },
                Color::White,
            ),
            kv_line("Virtual: ", &self.virt_path_str, svc_color),
            kv_line(
                "Service: ",
                &format!("{} ({}) · {pid_str}", self.svc_status.active, self.svc_status.enabled),
                svc_color,
            ),
            kv_line("Daemon:  ", &format!("{cpu} | {rss}"), svc_color),
            kv_line(
                "Live:    ",
                &format!(
                    "Blocked: {} | Passed: {} | Bypass: {}",
                    st.map(|s| s.blocked_count).unwrap_or(0),
                    st.map(|s| s.passed_count).unwrap_or(0),
                    if st.is_some_and(|s| s.bypass) { "ON" } else { "OFF" }
                ),
                Color::LightGreen,
            ),
            kv_line(
                "Mode:    ",
                if self.cfg.strict_deadzone {
                    "Strict (drop on drag-in)"
                } else {
                    "Pass-through (default)"
                },
                Color::LightGreen,
            ),
            kv_line(
                "Covered: ",
                &format!("{cov:.1}% blocked ({n_circles}C/{n_rects}R/{n_allows}A)"),
                Color::White,
            ),
            kv_line(
                "Config:  ",
                &format!("{} ({} zones)", self.config_path.display(), self.cfg.zones.len()),
                Color::White,
            ),
            kv_line(
                "Bounds:  ",
                &format!("X=[{xmin}..{xmax}] Y=[{ymin}..{ymax}]"),
                Color::White,
            ),
        ];

        let sys_block = Block::default()
            .title(" System & Device ")
            .borders(Borders::ALL)
            .border_style(Style::default().fg(Color::Cyan));
        f.render_widget(Paragraph::new(sys_lines).block(sys_block), top_cols[0]);

        // 2. Top-Right: Visual Screen Map
        self.draw_framed_map(f, top_cols[1], "Visual Screen Map", None, None);

        // 3. Bottom-Left: Saved Deadzones
        let dz_border = if !self.dash_focus_logs {
            Style::default().fg(Color::Cyan).add_modifier(Modifier::BOLD)
        } else {
            Style::default().fg(Color::DarkGray)
        };
        let dz_items: Vec<ListItem> = if self.cfg.zones.is_empty() {
            vec![ListItem::new(Span::styled(
                " (no saved deadzones — press G for Native Grid or D for Detect)",
                Style::default().fg(Color::DarkGray),
            ))]
        } else {
            self.cfg
                .zones
                .iter()
                .enumerate()
                .skip(self.dash_zone_scroll)
                .map(|(i, z)| {
                    let style = if z.allow {
                        Style::default().fg(Color::LightGreen)
                    } else {
                        Style::default().fg(Color::White)
                    };
                    ListItem::new(Span::styled(
                        format!(" [{i}] {}", z.format_summary(Some(self.bounds))),
                        style,
                    ))
                })
                .collect()
        };
        let dz_footer = if !self.dash_focus_logs {
            " Focused · Up/Dn:Scroll "
        } else {
            " w:Focus Deadzones "
        };
        let dz_block = Block::default()
            .title(format!(" Saved Deadzones ({}) ", self.cfg.zones.len()))
            .title_bottom(Line::from(dz_footer).right_aligned())
            .borders(Borders::ALL)
            .border_style(dz_border);
        f.render_widget(List::new(dz_items).block(dz_block), bot_cols[0]);

        // 4. Bottom-Right: Service Logs [TAIL] with quick-action bar
        let log_border = if self.dash_focus_logs {
            Style::default().fg(Color::Cyan).add_modifier(Modifier::BOLD)
        } else {
            Style::default().fg(Color::DarkGray)
        };
        let tail = if self.svc_log_follow { "TAIL" } else { "PAUSED" };
        let log_footer = if self.dash_focus_logs {
            " Focused · Up/Dn:Scroll · h/l:Pan "
        } else {
            " w:Focus Logs "
        };
        let log_block = Block::default()
            .title(format!(" Service Logs [{tail}] "))
            .title_bottom(Line::from(log_footer).right_aligned())
            .borders(Borders::ALL)
            .border_style(log_border);
        let log_inner = log_block.inner(bot_cols[1]);
        f.render_widget(log_block, bot_cols[1]);

        let vis = log_inner.height.saturating_sub(1).max(1) as usize;
        self.svc_log_vis = vis;
        let total = self.logs.len();
        if self.svc_log_follow {
            self.svc_log_scroll = total.saturating_sub(vis);
        } else {
            self.svc_log_scroll = self.svc_log_scroll.min(total.saturating_sub(vis));
        }

        let mut lines = vec![Line::from(vec![
            Span::styled(" [D] Detect  ", Style::default().fg(Color::Cyan).add_modifier(Modifier::BOLD)),
            Span::styled("[G] Native Grid  ", Style::default().fg(Color::Cyan).add_modifier(Modifier::BOLD)),
            Span::styled("[P] Bypass  ", Style::default().fg(Color::Cyan).add_modifier(Modifier::BOLD)),
            Span::styled("[R] Restart", Style::default().fg(Color::Cyan).add_modifier(Modifier::BOLD)),
        ])];
        let bw = log_inner.width as usize;
        for ln in self.logs.iter().skip(self.svc_log_scroll).take(vis) {
            let sliced: String = ln.chars().skip(self.svc_log_hscroll).take(bw).collect();
            lines.push(Line::from(Span::styled(sliced, Style::default().fg(Color::Gray))));
        }
        f.render_widget(Paragraph::new(lines), log_inner);
    }

    /// Tab 2: Detect — Top-Left General Stats, Top-Right Live Heatmap, Bottom Clusters.
    fn draw_detect(&self, f: &mut Frame, area: Rect) {
        let top_h = (area.height * 45 / 100).clamp(11, 15);
        let v_split = Layout::default()
            .direction(Direction::Vertical)
            .constraints([Constraint::Length(top_h), Constraint::Min(6)])
            .split(area);
        let top_cols = Layout::default()
            .direction(Direction::Horizontal)
            .constraints([Constraint::Percentage(46), Constraint::Percentage(54)])
            .split(v_split[0]);

        let elapsed = self
            .capture_started
            .map(|t| t.elapsed().as_secs())
            .unwrap_or(0);
        let (mins, secs) = (elapsed / 60, elapsed % 60);
        let status_txt = if self.capturing {
            "CAPTURING LIVE (Space/Enter to stop)"
        } else {
            "IDLE — Press [Space] or [Enter] to start"
        };
        let stats_lines = vec![
            kv_line(
                "Status:  ",
                status_txt,
                if self.capturing { Color::LightGreen } else { Color::Cyan },
            ),
            kv_line(
                "Device:  ",
                if !self.dev_path_str.is_empty() {
                    &self.dev_path_str
                } else {
                    "auto-detect"
                },
                Color::White,
            ),
            kv_line(
                "Target:  ",
                if self.capture_virtual {
                    "Auto (Virtual if active) ([v] toggle)"
                } else {
                    "Raw Physical ([v] toggle)"
                },
                Color::White,
            ),
            kv_line("Timer:   ", &format!("{mins:02}:{secs:02}"), Color::White),
            kv_line(
                "Hits:    ",
                &format!(
                    "{} total | {} unique | Clusters: {}",
                    self.total_samples,
                    self.hits.len(),
                    self.clusters.len()
                ),
                Color::White,
            ),
            kv_line(
                "Config:  ",
                &format!("MinHits: {} ([ / ] to adjust)", self.min_hits),
                Color::White,
            ),
        ];
        let stats_block = Block::default()
            .title(" 1. GENERAL STATS ")
            .borders(Borders::ALL)
            .border_style(Style::default().fg(Color::Cyan));
        f.render_widget(Paragraph::new(stats_lines).block(stats_block), top_cols[0]);

        self.draw_framed_map(f, top_cols[1], "LIVE SCREEN HEATMAP", None, Some(&self.hits));

        let items: Vec<ListItem> = if self.clusters.is_empty() {
            vec![ListItem::new(Span::styled(
                " Waiting for touch events... (Leave screen untouched while capturing)",
                Style::default().fg(Color::DarkGray),
            ))]
        } else {
            self.clusters
                .iter()
                .enumerate()
                .map(|(i, c)| {
                    let chk = if *self.cluster_checked.get(i).unwrap_or(&false) { "[x]" } else { "[ ]" };
                    let sel = if i == self.cluster_sel { ">" } else { " " };
                    let z = c.to_zone(i);
                    let line = format!(
                        "{sel}{chk} Z{:02} [{:<5}]: {} ({}h)",
                        i + 1,
                        c.kind.label(),
                        z.format_summary(Some(self.bounds)),
                        c.hits
                    );
                    let style = if i == self.cluster_sel {
                        Style::default().fg(Color::Yellow).add_modifier(Modifier::BOLD)
                    } else if *self.cluster_checked.get(i).unwrap_or(&false) {
                        Style::default().fg(Color::LightGreen)
                    } else {
                        Style::default()
                    };
                    ListItem::new(Span::styled(line, style))
                })
                .collect()
        };
        let bot_block = Block::default()
            .title(format!(" 2. DETECTED CLUSTERS ({}) ", self.clusters.len()))
            .title_bottom(Line::from(" x:Mark  a/n:All/None  s:Save Checked ").right_aligned())
            .borders(Borders::ALL)
            .border_style(Style::default().fg(Color::Cyan));
        f.render_widget(List::new(items).block(bot_block), v_split[1]);
    }

    /// Tab 3: Zones & Map — Left List, Right-Top Interactive Map, Right-Bottom Zone Details.
    fn draw_zones(&self, f: &mut Frame, area: Rect) {
        let cols = Layout::default()
            .direction(Direction::Horizontal)
            .constraints([Constraint::Percentage(54), Constraint::Percentage(46)])
            .split(area);

        let subsumed = find_subsumed_zones(&self.cfg.zones);
        let mode = if self.cfg.strict_deadzone { "STRICT" } else { "PASS-THROUGH" };
        let edit_lbl = if self.editing_zone { " [EDITING]" } else { "" };

        let items: Vec<ListItem> = if self.cfg.zones.is_empty() {
            vec![ListItem::new(Span::styled(
                " No saved zones. Press 'g' for Native Grid Editor or [2] for Detect.",
                Style::default().fg(Color::DarkGray),
            ))]
        } else {
            self.cfg
                .zones
                .iter()
                .enumerate()
                .map(|(i, z)| {
                    let marker = if i == self.zone_sel {
                        if self.editing_zone { "*" } else { ">" }
                    } else {
                        " "
                    };
                    let red = subsumed
                        .get(&i)
                        .map(|c| format!(" [redundant: #{c}]"))
                        .unwrap_or_default();
                    let style = if i == self.zone_sel {
                        Style::default()
                            .fg(if self.editing_zone { Color::LightGreen } else { Color::Yellow })
                            .add_modifier(Modifier::BOLD)
                    } else if z.allow {
                        Style::default().fg(Color::LightGreen)
                    } else if subsumed.contains_key(&i) {
                        Style::default().fg(Color::Yellow)
                    } else {
                        Style::default().fg(Color::White)
                    };
                    ListItem::new(Span::styled(
                        format!("{marker}[{i:2}] {}{red}", z.format_summary(Some(self.bounds))),
                        style,
                    ))
                })
                .collect()
        };

        let left_block = Block::default()
            .title(format!(
                " Saved Deadzones ({}) [{mode}]{edit_lbl} ",
                self.cfg.zones.len()
            ))
            .borders(Borders::ALL)
            .border_style(
                Style::default()
                    .fg(if self.editing_zone { Color::Yellow } else { Color::Cyan })
                    .add_modifier(Modifier::BOLD),
            );
        f.render_widget(List::new(items).block(left_block), cols[0]);

        // Right pane: Top Interactive Screen Map, Bottom Selected Zone Details
        let right_split = Layout::default()
            .direction(Direction::Vertical)
            .constraints([Constraint::Min(8), Constraint::Length(8)])
            .split(cols[1]);

        let sel = if self.cfg.zones.is_empty() { None } else { Some(self.zone_sel) };
        self.draw_framed_map(f, right_split[0], "Interactive Screen Map", sel, None);

        let det_title = if self.editing_zone {
            " Selected Zone Details [EDIT MODE] "
        } else {
            " Selected Zone Details "
        };
        let det_block = Block::default()
            .title(det_title)
            .borders(Borders::ALL)
            .border_style(Style::default().fg(if self.editing_zone { Color::Yellow } else { Color::Cyan }));

        let det_lines = if let Some(z) = self.cfg.zones.get(self.zone_sel) {
            let kind_str = if z.allow {
                "Allowlist Hole (clickable)"
            } else if matches!(z.shape, ZoneShape::Circle { .. }) {
                "Circular Micro-Deadzone"
            } else {
                "Rectangular Deadzone"
            };
            let z_cov = estimate_blocked_coverage(std::slice::from_ref(z), self.bounds);
            let mut conds = Vec::new();
            if let Some(p) = z.min_pressure {
                conds.push(format!("pressure < {p}"));
            }
            if let Some(m) = z.min_touch_major {
                conds.push(format!("size < {m}"));
            }
            if let Some(d) = z.max_duration {
                conds.push(format!("hold > {d:.1}s"));
            }
            let cond_str = if conds.is_empty() {
                "Unconditional (always active)".into()
            } else {
                conds.join(", ")
            };
            vec![
                kv_line("Type:       ", &format!("{kind_str} (~{z_cov:.1}% area)"), Color::White),
                kv_line("Coords:     ", &z.format_summary(Some(self.bounds)), Color::White),
                kv_line("Conditions: ", &cond_str, Color::White),
                kv_line(
                    "Label:      ",
                    if z.desc.is_empty() { "(none)" } else { &z.desc },
                    Color::Gray,
                ),
            ]
        } else {
            vec![Line::styled(
                " Select a zone to inspect details.",
                Style::default().fg(Color::DarkGray),
            )]
        };
        f.render_widget(Paragraph::new(det_lines).block(det_block), right_split[1]);
    }

    /// Tab 4: Service tab modeled directly after `netusage/src/tui.rs`.
    fn draw_service_tab(&mut self, f: &mut Frame, area: Rect) {
        let top_h = (area.height / 2).clamp(7, 10);
        let split = Layout::default()
            .direction(Direction::Vertical)
            .constraints([Constraint::Length(top_h), Constraint::Min(4)])
            .split(area);

        let top_block = Block::default()
            .title(" Filter Service & Device Diagnostics ")
            .title_bottom(
                Line::from(" S:Start  T:Stop  R:Restart  E:Enable  I:Install  H:Reload  P:Bypass ")
                    .right_aligned(),
            )
            .borders(Borders::ALL)
            .border_style(Style::default().fg(Color::Cyan));
        let top_inner = top_block.inner(split[0]);
        f.render_widget(top_block, split[0]);

        let st = self.daemon_stats.as_ref();
        let pid_str = self
            .svc_status
            .pid
            .map(|p| p.to_string())
            .unwrap_or_else(|| "-".into());
        let rss = self
            .proc_stats
            .rss_mb
            .map(|m| format!("{m:.1} MB"))
            .unwrap_or_else(|| "-".into());
        let cpu = self
            .proc_stats
            .cpu_pct
            .map(|c| format!("{c:.1}%"))
            .unwrap_or_else(|| "-".into());
        let writable = if Config::can_write(&self.config_path) {
            "writable"
        } else {
            "read-only"
        };

        let diag_lines = vec![
            Line::raw(format!(
                "Unit       : {} (system) | Active: {} | Enabled: {} | PID: {pid_str}",
                self.svc_status.unit, self.svc_status.active, self.svc_status.enabled
            )),
            Line::raw(format!(
                "Config     : {} ({writable}) | Zones: {} | Mode: {}",
                self.config_path.display(),
                self.cfg.zones.len(),
                if self.cfg.strict_deadzone { "Strict" } else { "Pass-Through" }
            )),
            Line::raw(format!(
                "Device     : {} | Virtual: {} | Touchscreens: {}",
                st.map(|s| s.device.as_str())
                    .filter(|s| !s.is_empty())
                    .or(self.cfg.device.as_deref())
                    .unwrap_or("auto-detect"),
                self.virt_path_str,
                self.touch_count
            )),
            Line::raw(format!(
                "Counters   : blocked={} | passed={} | bypass={} | RSS={rss} | CPU={cpu}",
                st.map(|s| s.blocked_count).unwrap_or(0),
                st.map(|s| s.passed_count).unwrap_or(0),
                if st.is_some_and(|s| s.bypass) { "ON" } else { "OFF" }
            )),
            Line::raw("Engine     : Native Rust (ratatui + evdev/uinput + softbuffer)"),
        ];
        f.render_widget(Paragraph::new(diag_lines), top_inner);

        let vis = split[1].height.saturating_sub(2).max(1) as usize;
        self.svc_log_vis = vis;
        let total = self.logs.len();
        if self.svc_log_follow {
            self.svc_log_scroll = total.saturating_sub(vis);
        } else {
            self.svc_log_scroll = self.svc_log_scroll.min(total.saturating_sub(vis));
        }
        let tail = if self.svc_log_follow { "TAIL" } else { "PAUSED" };
        let bot_block = Block::default()
            .title(format!(" Service Logs (journalctl) [{tail}] "))
            .title_bottom(Line::from(" h/l:Pan · 0:Reset · Up/Dn/Home/End:Scroll ").right_aligned())
            .borders(Borders::ALL)
            .border_style(Style::default().fg(Color::Cyan).add_modifier(Modifier::BOLD));
        let bot_inner = bot_block.inner(split[1]);
        f.render_widget(bot_block, split[1]);

        let bw = bot_inner.width as usize;
        let log_lines: Vec<Line> = self
            .logs
            .iter()
            .skip(self.svc_log_scroll)
            .take(vis)
            .map(|ln| {
                let sliced: String = ln.chars().skip(self.svc_log_hscroll).take(bw).collect();
                Line::from(Span::styled(sliced, Style::default().fg(Color::DarkGray)))
            })
            .collect();
        f.render_widget(Paragraph::new(log_lines), bot_inner);
    }

    fn draw_help_modal(&self, f: &mut Frame, area: Rect) {
        let w = 72.min(area.width.saturating_sub(4));
        let h = 13.min(area.height.saturating_sub(2));
        let rect = Rect::new(
            area.x + (area.width.saturating_sub(w)) / 2,
            area.y + (area.height.saturating_sub(h)) / 2,
            w,
            h,
        );
        f.render_widget(Clear, rect);
        let block = Block::default()
            .title(" tdf Keyboard Reference ")
            .title_bottom(Line::from(" Any key:Close ").right_aligned())
            .borders(Borders::ALL)
            .border_style(Style::default().fg(Color::Cyan).add_modifier(Modifier::BOLD));
        let lines = vec![
            Line::raw("Global     : 1-4 / Tab switch tabs | ? help | q quit"),
            Line::raw("Dashboard  : w switch focus | G native Grid Test | D Detect | M Mode | P Bypass | R Restart"),
            Line::raw("Detect     : Space/Enter capture | [/] min-hits | v Virt/Phys | x mark | a/n all/none | s save"),
            Line::raw("Zones      : j/k select | e edit (arrows/+/-) | m merge | d del | X clear | t mode | g Grid"),
            Line::raw("Service    : S Start | T Stop | R Restart | E Enable | I Install | H Reload | P Bypass"),
            Line::raw("Logs       : Up/Dn/PgUp/PgDn/Home/End scroll | h/l pan | 0 reset"),
            Line::raw("Grid Test  : 1 Test | 2 Circle | 3 Rect | 4 Allow | 5 Del | u Undo | s Save | Esc Close"),
        ];
        f.render_widget(Paragraph::new(lines).block(block).wrap(Wrap { trim: false }), rect);
    }
}

fn kv_line<'a>(label: &'a str, val: &str, color: Color) -> Line<'a> {
    Line::from(vec![
        Span::styled(label, Style::default().fg(Color::White).add_modifier(Modifier::BOLD)),
        Span::styled(val.to_string(), Style::default().fg(color)),
    ])
}

pub fn run_tui(
    config_path: PathBuf,
    stats_path: PathBuf,
    device_spec: Option<String>,
) -> Result<(), String> {
    let mut app = App::new(config_path.clone(), stats_path.clone(), device_spec.clone());

    loop {
        enable_raw_mode().map_err(|e| e.to_string())?;
        let mut stdout = io::stdout();
        stdout
            .execute(EnterAlternateScreen)
            .map_err(|e| e.to_string())?;
        let backend = CrosstermBackend::new(stdout);
        let mut terminal = Terminal::new(backend).map_err(|e| e.to_string())?;

        while !app.should_quit && !app.launch_grid {
            terminal.draw(|f| app.draw(f)).map_err(|e| e.to_string())?;
            if event::poll(Duration::from_millis(80)).map_err(|e| e.to_string())? {
                if let Event::Key(k) = event::read().map_err(|e| e.to_string())? {
                    if k.kind == KeyEventKind::Press {
                        app.handle_key(k.code, k.modifiers);
                    }
                }
            }
            app.tick();
        }

        disable_raw_mode().ok();
        terminal.backend_mut().execute(LeaveAlternateScreen).ok();

        if app.launch_grid {
            app.launch_grid = false;
            #[cfg(feature = "gui")]
            {
                if let Err(e) =
                    crate::grid_ui::run_grid_ui(&config_path, &stats_path, device_spec.as_deref())
                {
                    app.set_toast(format!("Grid Test error: {e}"), true);
                } else {
                    app.refresh(true);
                    app.set_toast("Returned from Native Grid Test.", false);
                }
            }
            #[cfg(not(feature = "gui"))]
            {
                app.set_toast("Built without `gui` feature.", true);
            }
            continue;
        }
        break;
    }

    Ok(())
}
