//! Native fullscreen in-app touch grid tester & visual zone editor
//! using `winit` + `softbuffer` (pure CPU 2D pixel buffer — zero browser,
//! zero HTTP server, zero GPU/WebView overhead).

use crate::config::{Config, DaemonStats};
use crate::device::resolve_bounds;
use crate::service::{reload_or_restart_service, signal_service};
use crate::zone::{Zone, ZoneShape};
use softbuffer::{Context, Surface};
use std::num::NonZeroU32;
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::time::{Duration, Instant};
use winit::application::ApplicationHandler;
use winit::dpi::PhysicalPosition;
use winit::event::{ElementState, MouseButton, TouchPhase, WindowEvent};
use winit::event_loop::{ActiveEventLoop, ControlFlow, EventLoop};
use winit::keyboard::{KeyCode, PhysicalKey};
use winit::window::{Fullscreen, Window, WindowId};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Tool {
    Test,
    Circle,
    Rect,
    AllowCircle,
    Delete,
}

impl Tool {
    fn label(self) -> &'static str {
        match self {
            Tool::Test => "1:TEST",
            Tool::Circle => "2:CIRCLE",
            Tool::Rect => "3:RECT",
            Tool::AllowCircle => "4:ALLOW",
            Tool::Delete => "5:DEL",
        }
    }
}

struct TouchDot {
    x: f64,
    y: f64,
    at: Instant,
}

struct HudButton {
    x0: i32,
    y0: i32,
    x1: i32,
    y1: i32,
    action: HudAction,
}

#[derive(Debug, Clone, Copy)]
enum HudAction {
    SetTool(Tool),
    Undo,
    ClearTrails,
    ToggleBypass,
    Save,
    Quit,
}

struct GridApp {
    config_path: PathBuf,
    cfg: Config,
    bounds: [i32; 4],
    undo_stack: Vec<Vec<Zone>>,
    tool: Tool,
    dirty: bool,
    bypass: bool,
    status_msg: String,

    window: Option<Rc<Window>>,
    surface: Option<Surface<Rc<Window>, Rc<Window>>>,
    width: u32,
    height: u32,

    cursor: (f64, f64),
    dragging: Option<(f64, f64)>,
    trails: Vec<TouchDot>,
    hud_buttons: Vec<HudButton>,
}

impl GridApp {
    fn new(config_path: PathBuf, stats_path: &Path, device_spec: Option<&str>) -> Self {
        let cfg = Config::load(&config_path).ok().flatten().unwrap_or_default();
        let bounds = resolve_bounds(Some(&cfg), device_spec.or(cfg.device.as_deref()));
        let bypass = DaemonStats::read(stats_path).is_some_and(|s| s.bypass);
        Self {
            config_path,
            cfg,
            bounds,
            undo_stack: Vec::new(),
            tool: Tool::Test,
            dirty: false,
            bypass,
            status_msg: "READY - TOUCH SCREEN TO TEST OR PICK TOOL".into(),
            window: None,
            surface: None,
            width: 1280,
            height: 720,
            cursor: (0.0, 0.0),
            dragging: None,
            trails: Vec::new(),
            hud_buttons: Vec::new(),
        }
    }

    fn px_to_raw(&self, px: f64, py: f64) -> (i32, i32) {
        let [xmin, xmax, ymin, ymax] = self.bounds;
        let w = (self.width.max(1) - 1).max(1) as f64;
        let h = (self.height.max(1) - 1).max(1) as f64;
        let rx = xmin + ((px / w).clamp(0.0, 1.0) * (xmax - xmin) as f64).round() as i32;
        let ry = ymin + ((py / h).clamp(0.0, 1.0) * (ymax - ymin) as f64).round() as i32;
        (rx, ry)
    }

    fn push_undo(&mut self) {
        self.undo_stack.push(self.cfg.zones.clone());
        if self.undo_stack.len() > 30 {
            self.undo_stack.remove(0);
        }
    }

    fn handle_hud_action(&mut self, action: HudAction, event_loop: &ActiveEventLoop) {
        match action {
            HudAction::SetTool(t) => {
                self.tool = t;
                self.dragging = None;
                self.status_msg = format!("TOOL: {}", t.label());
            }
            HudAction::Undo => {
                if let Some(prev) = self.undo_stack.pop() {
                    self.cfg.zones = prev;
                    self.dirty = true;
                    self.status_msg = "UNDID LAST CHANGE".into();
                }
            }
            HudAction::ClearTrails => {
                self.trails.clear();
                self.status_msg = "CLEARED TRAILS".into();
            }
            HudAction::ToggleBypass => {
                let (ok, _) = signal_service("SIGUSR1");
                if ok {
                    self.bypass = !self.bypass;
                    self.status_msg = if self.bypass {
                        "BYPASS ON".into()
                    } else {
                        "BYPASS OFF".into()
                    };
                } else {
                    self.status_msg = "BYPASS SIGNAL FAILED (NEED SUDO OR RUNNING SERVICE)".into();
                }
            }
            HudAction::Save => {
                self.cfg.bounds = Some(self.bounds);
                match self.cfg.save_atomic(&self.config_path) {
                    Ok(()) => {
                        self.dirty = false;
                        let (_, rmsg) = reload_or_restart_service();
                        self.status_msg = format!("SAVED {} ZONES - {}", self.cfg.zones.len(), rmsg.to_ascii_uppercase());
                    }
                    Err(_) => {
                        self.status_msg = "SAVE FAILED - RUN WITH SUDO".into();
                    }
                }
            }
            HudAction::Quit => event_loop.exit(),
        }
    }

    fn hit_test_hud(&self, x: f64, y: f64) -> Option<HudAction> {
        let ix = x as i32;
        let iy = y as i32;
        for b in &self.hud_buttons {
            if ix >= b.x0 && ix <= b.x1 && iy >= b.y0 && iy <= b.y1 {
                return Some(b.action);
            }
        }
        None
    }

    fn finish_drag(&mut self, start: (f64, f64), end: (f64, f64)) {
        let (rx0, ry0) = self.px_to_raw(start.0, start.1);
        let (rx1, ry1) = self.px_to_raw(end.0, end.1);
        match self.tool {
            Tool::Circle | Tool::AllowCircle => {
                let dist = ((rx1 - rx0) as f64).hypot((ry1 - ry0) as f64).round() as i32;
                let default_r = ((self.bounds[1] - self.bounds[0]) as f64 * 0.025).round() as i32;
                let radius = if dist < 20 { default_r.max(30) } else { dist };
                self.push_undo();
                let is_allow = self.tool == Tool::AllowCircle;
                let z = Zone::circle(
                    rx0,
                    ry0,
                    radius,
                    if is_allow { "grid-allow" } else { "grid-circle" },
                )
                .with_allow(is_allow);
                self.cfg.zones.push(z);
                self.dirty = true;
                self.status_msg = if is_allow {
                    "ADDED ALLOW HOLE".into()
                } else {
                    "ADDED CIRCLE DEADZONE".into()
                };
            }
            Tool::Rect if (rx1 - rx0).abs() > 15 && (ry1 - ry0).abs() > 15 => {
                self.push_undo();
                self.cfg.zones.push(Zone::rect(rx0, ry0, rx1, ry1, "grid-rect"));
                self.dirty = true;
                self.status_msg = "ADDED RECT DEADZONE".into();
            }
            _ => {}
        }
    }

    fn delete_zone_at(&mut self, x: f64, y: f64) {
        let (rx, ry) = self.px_to_raw(x, y);
        if let Some(idx) = self.cfg.zones.iter().rposition(|z| z.contains(rx, ry)) {
            self.push_undo();
            self.cfg.zones.remove(idx);
            self.dirty = true;
            self.status_msg = format!("DELETED ZONE #{idx}");
        }
    }

    fn render(&mut self) {
        // Expire old touch trails (> 4s)
        let now = Instant::now();
        self.trails.retain(|d| now.duration_since(d.at) < Duration::from_secs(4));

        let (Some(win), Some(surf)) = (self.window.as_ref(), self.surface.as_mut()) else {
            return;
        };
        let sz = win.inner_size();
        if sz.width == 0 || sz.height == 0 {
            return;
        }
        self.width = sz.width;
        self.height = sz.height;

        let (Some(nw), Some(nh)) = (NonZeroU32::new(self.width), NonZeroU32::new(self.height)) else {
            return;
        };
        let _ = surf.resize(nw, nh);
        let Ok(mut buf) = surf.buffer_mut() else {
            return;
        };

        let w = self.width as i32;
        let h = self.height as i32;

        // 1. Dark background (#07090f)
        buf.fill(0x0007_090F);

        // 2. 10% grid lines (#161e2e) + center crosshair (#24324a)
        for i in 1..10 {
            let gx = (w * i) / 10;
            let gy = (h * i) / 10;
            let col = if i == 5 { 0x0024_324A } else { 0x0016_1E2E };
            draw_vline(&mut buf, w, h, gx, 0, h - 1, col);
            draw_hline(&mut buf, w, h, 0, w - 1, gy, col);
        }

        // 3. Saved zones (red = blocked, green = allow hole)
        let bounds = self.bounds;
        for z in &self.cfg.zones {
            let (fill_col, border_col) = if z.allow {
                (0x0016_6534, 0x004A_DE80)
            } else {
                (0x007F_1D1D, 0x00F8_7171)
            };
            match z.shape {
                ZoneShape::Rect { x1, y1, x2, y2 } => {
                    let (px1, py1) = raw_to_px(bounds, self.width, self.height, x1, y1);
                    let (px2, py2) = raw_to_px(bounds, self.width, self.height, x2, y2);
                    fill_rect_blend(&mut buf, w, h, px1 as i32, py1 as i32, px2 as i32, py2 as i32, fill_col, 110);
                    draw_rect_outline(&mut buf, w, h, px1 as i32, py1 as i32, px2 as i32, py2 as i32, border_col);
                }
                ZoneShape::Circle { cx, cy, radius } => {
                    let (px, py) = raw_to_px(bounds, self.width, self.height, cx, cy);
                    let r_px = ((radius as f64) / ((bounds[1] - bounds[0]).max(1) as f64) * w as f64)
                        .round()
                        .max(4.0) as i32;
                    fill_circle_blend(&mut buf, w, h, px as i32, py as i32, r_px, fill_col, 110);
                    draw_circle_outline(&mut buf, w, h, px as i32, py as i32, r_px, border_col);
                }
            }
        }

        // 4. Active drag preview
        if let Some((sx, sy)) = self.dragging {
            let (ex, ey) = self.cursor;
            match self.tool {
                Tool::Circle | Tool::AllowCircle => {
                    let r = ((ex - sx).hypot(ey - sy)).round().max(10.0) as i32;
                    let col = if self.tool == Tool::AllowCircle { 0x004A_DE80 } else { 0x00FB_BF24 };
                    draw_circle_outline(&mut buf, w, h, sx as i32, sy as i32, r, col);
                }
                Tool::Rect => {
                    draw_rect_outline(&mut buf, w, h, sx as i32, sy as i32, ex as i32, ey as i32, 0x00FB_BF24);
                }
                _ => {}
            }
        }

        // 5. Fading live touch dots
        for dot in &self.trails {
            let age = now.duration_since(dot.at).as_secs_f64();
            let alpha = ((1.0 - (age / 4.0)).clamp(0.15, 1.0) * 230.0) as u8;
            fill_circle_blend(&mut buf, w, h, dot.x as i32, dot.y as i32, 10, 0x0038_BDF8, alpha);
        }

        // 6. Floating bottom HUD toolbar
        self.hud_buttons.clear();
        let specs: [(&str, HudAction, bool); 10] = [
            (Tool::Test.label(), HudAction::SetTool(Tool::Test), self.tool == Tool::Test),
            (Tool::Circle.label(), HudAction::SetTool(Tool::Circle), self.tool == Tool::Circle),
            (Tool::Rect.label(), HudAction::SetTool(Tool::Rect), self.tool == Tool::Rect),
            (Tool::AllowCircle.label(), HudAction::SetTool(Tool::AllowCircle), self.tool == Tool::AllowCircle),
            (Tool::Delete.label(), HudAction::SetTool(Tool::Delete), self.tool == Tool::Delete),
            ("U:UNDO", HudAction::Undo, false),
            ("C:CLEAR", HudAction::ClearTrails, false),
            ("P:BYPASS", HudAction::ToggleBypass, self.bypass),
            (if self.dirty { "S:SAVE*" } else { "S:SAVE" }, HudAction::Save, self.dirty),
            ("ESC:QUIT", HudAction::Quit, false),
        ];

        let scale = 2;
        let pad_x = 10;
        let gap = 6;
        let btn_h = 26;
        let total_w: i32 = specs
            .iter()
            .map(|(lbl, _, _)| lbl.len() as i32 * 6 * scale + pad_x * 2)
            .sum::<i32>()
            + gap * (specs.len() as i32 - 1);
        let mut bx = ((w - total_w) / 2).max(8);
        let by = (h - btn_h - 14).max(8);

        // HUD pill backdrop
        fill_rect_blend(&mut buf, w, h, bx - 8, by - 6, bx + total_w + 8, by + btn_h + 6, 0x0011_1827, 230);
        draw_rect_outline(&mut buf, w, h, bx - 8, by - 6, bx + total_w + 8, by + btn_h + 6, 0x0037_4151);

        for (label, action, active) in specs {
            let bw = label.len() as i32 * 6 * scale + pad_x * 2;
            let bg = if active { 0x0025_63EB } else { 0x001F_2937 };
            let bd = if active { 0x0060_A5FA } else { 0x004B_5563 };
            fill_rect_blend(&mut buf, w, h, bx, by, bx + bw, by + btn_h, bg, 240);
            draw_rect_outline(&mut buf, w, h, bx, by, bx + bw, by + btn_h, bd);
            draw_text(&mut buf, w, h, bx + pad_x, by + 6, label, 0x00F3_F4F6, scale);
            self.hud_buttons.push(HudButton {
                x0: bx,
                y0: by,
                x1: bx + bw,
                y1: by + btn_h,
                action,
            });
            bx += bw + gap;
        }

        // Top-left status pill
        let status = format!(
            "TDF GRID | ZONES:{} | {}",
            self.cfg.zones.len(),
            self.status_msg
        );
        let sw = (status.len() as i32 * 6 * 2 + 20).min(w - 20);
        fill_rect_blend(&mut buf, w, h, 10, 10, 10 + sw, 36, 0x000F_172A, 220);
        draw_rect_outline(&mut buf, w, h, 10, 10, 10 + sw, 36, 0x0047_5569);
        draw_text(&mut buf, w, h, 20, 16, &status, 0x00CB_D5E1, 2);

        let _ = buf.present();
    }
}

impl ApplicationHandler for GridApp {
    fn resumed(&mut self, event_loop: &ActiveEventLoop) {
        if self.window.is_none() {
            let attrs = Window::default_attributes()
                .with_title("tdf — Native Touch Grid Test & Visual Zone Editor")
                .with_fullscreen(Some(Fullscreen::Borderless(None)));
            let win = Rc::new(event_loop.create_window(attrs).expect("create window"));
            let ctx = Context::new(win.clone()).expect("softbuffer context");
            let surf = Surface::new(&ctx, win.clone()).expect("softbuffer surface");
            self.window = Some(win);
            self.surface = Some(surf);
            self.render();
        }
    }

    fn window_event(&mut self, event_loop: &ActiveEventLoop, _id: WindowId, event: WindowEvent) {
        match event {
            WindowEvent::CloseRequested => event_loop.exit(),
            WindowEvent::Resized(_) | WindowEvent::RedrawRequested => self.render(),
            WindowEvent::KeyboardInput { event, .. } if event.state == ElementState::Pressed => {
                if let PhysicalKey::Code(code) = event.physical_key {
                    match code {
                        KeyCode::Escape | KeyCode::KeyQ => event_loop.exit(),
                        KeyCode::Digit1 => self.handle_hud_action(HudAction::SetTool(Tool::Test), event_loop),
                        KeyCode::Digit2 => self.handle_hud_action(HudAction::SetTool(Tool::Circle), event_loop),
                        KeyCode::Digit3 => self.handle_hud_action(HudAction::SetTool(Tool::Rect), event_loop),
                        KeyCode::Digit4 => self.handle_hud_action(HudAction::SetTool(Tool::AllowCircle), event_loop),
                        KeyCode::Digit5 => self.handle_hud_action(HudAction::SetTool(Tool::Delete), event_loop),
                        KeyCode::KeyU => self.handle_hud_action(HudAction::Undo, event_loop),
                        KeyCode::KeyC => self.handle_hud_action(HudAction::ClearTrails, event_loop),
                        KeyCode::KeyP => self.handle_hud_action(HudAction::ToggleBypass, event_loop),
                        KeyCode::KeyS => self.handle_hud_action(HudAction::Save, event_loop),
                        _ => {}
                    }
                    self.render();
                }
            }
            WindowEvent::CursorMoved { position: PhysicalPosition { x, y }, .. } => {
                self.cursor = (x, y);
                if self.dragging.is_some() {
                    if self.tool == Tool::Test {
                        self.trails.push(TouchDot { x, y, at: Instant::now() });
                    }
                    self.render();
                }
            }
            WindowEvent::MouseInput { state, button: MouseButton::Left, .. } => {
                let (x, y) = self.cursor;
                match state {
                    ElementState::Pressed => {
                        if let Some(act) = self.hit_test_hud(x, y) {
                            self.handle_hud_action(act, event_loop);
                        } else if self.tool == Tool::Delete {
                            self.delete_zone_at(x, y);
                        } else {
                            self.dragging = Some((x, y));
                            if self.tool == Tool::Test {
                                self.trails.push(TouchDot { x, y, at: Instant::now() });
                            }
                        }
                        self.render();
                    }
                    ElementState::Released => {
                        if let Some(start) = self.dragging.take() {
                            self.finish_drag(start, (x, y));
                            self.render();
                        }
                    }
                }
            }
            WindowEvent::Touch(t) => {
                let (x, y) = (t.location.x, t.location.y);
                self.cursor = (x, y);
                match t.phase {
                    TouchPhase::Started => {
                        if let Some(act) = self.hit_test_hud(x, y) {
                            self.handle_hud_action(act, event_loop);
                        } else if self.tool == Tool::Delete {
                            self.delete_zone_at(x, y);
                        } else {
                            self.dragging = Some((x, y));
                            self.trails.push(TouchDot { x, y, at: Instant::now() });
                        }
                    }
                    TouchPhase::Moved => {
                        self.trails.push(TouchDot { x, y, at: Instant::now() });
                    }
                    TouchPhase::Ended | TouchPhase::Cancelled => {
                        if let Some(start) = self.dragging.take() {
                            self.finish_drag(start, (x, y));
                        }
                    }
                }
                self.render();
            }
            _ => {}
        }
    }

    fn about_to_wait(&mut self, event_loop: &ActiveEventLoop) {
        if !self.trails.is_empty() {
            event_loop.set_control_flow(ControlFlow::WaitUntil(
                Instant::now() + Duration::from_millis(50),
            ));
            if let Some(w) = &self.window {
                w.request_redraw();
            }
        } else {
            event_loop.set_control_flow(ControlFlow::Wait);
        }
    }
}

pub fn run_grid_ui(
    config_path: &Path,
    stats_path: &Path,
    device_spec: Option<&str>,
) -> Result<(), String> {
    let event_loop = EventLoop::new().map_err(|e| format!("Failed to open Wayland/X11 event loop: {e}"))?;
    let mut app = GridApp::new(config_path.to_path_buf(), stats_path, device_spec);
    event_loop
        .run_app(&mut app)
        .map_err(|e| format!("Grid UI error: {e}"))
}

// --- Minimal CPU 2D drawing primitives (zero extra crates) ---

#[inline]
fn raw_to_px(bounds: [i32; 4], width: u32, height: u32, rx: i32, ry: i32) -> (f64, f64) {
    let [xmin, xmax, ymin, ymax] = bounds;
    let xspan = (xmax - xmin).max(1) as f64;
    let yspan = (ymax - ymin).max(1) as f64;
    let px = ((rx - xmin) as f64 / xspan) * (width.max(1) - 1) as f64;
    let py = ((ry - ymin) as f64 / yspan) * (height.max(1) - 1) as f64;
    (px, py)
}

#[inline]
fn blend_px(dst: u32, src: u32, alpha: u8) -> u32 {
    let a = alpha as u32;
    let ia = 255 - a;
    let r = (((src >> 16) & 0xFF) * a + ((dst >> 16) & 0xFF) * ia) / 255;
    let g = (((src >> 8) & 0xFF) * a + ((dst >> 8) & 0xFF) * ia) / 255;
    let b = ((src & 0xFF) * a + (dst & 0xFF) * ia) / 255;
    (r << 16) | (g << 8) | b
}

#[inline]
fn put_px(buf: &mut [u32], w: i32, h: i32, x: i32, y: i32, col: u32) {
    if x >= 0 && x < w && y >= 0 && y < h {
        buf[(y * w + x) as usize] = col;
    }
}

fn draw_hline(buf: &mut [u32], w: i32, h: i32, x0: i32, x1: i32, y: i32, col: u32) {
    if y < 0 || y >= h {
        return;
    }
    let lo = x0.min(x1).max(0);
    let hi = x0.max(x1).min(w - 1);
    let row = (y * w) as usize;
    for x in lo..=hi {
        buf[row + x as usize] = col;
    }
}

fn draw_vline(buf: &mut [u32], w: i32, h: i32, x: i32, y0: i32, y1: i32, col: u32) {
    if x < 0 || x >= w {
        return;
    }
    let lo = y0.min(y1).max(0);
    let hi = y0.max(y1).min(h - 1);
    for y in lo..=hi {
        buf[(y * w + x) as usize] = col;
    }
}

#[allow(clippy::too_many_arguments)]
fn fill_rect_blend(buf: &mut [u32], w: i32, h: i32, x0: i32, y0: i32, x1: i32, y1: i32, col: u32, alpha: u8) {
    let lx = x0.min(x1).max(0);
    let rx = x0.max(x1).min(w - 1);
    let ty = y0.min(y1).max(0);
    let by = y0.max(y1).min(h - 1);
    for y in ty..=by {
        let row = (y * w) as usize;
        for x in lx..=rx {
            let idx = row + x as usize;
            buf[idx] = blend_px(buf[idx], col, alpha);
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn draw_rect_outline(buf: &mut [u32], w: i32, h: i32, x0: i32, y0: i32, x1: i32, y1: i32, col: u32) {
    draw_hline(buf, w, h, x0, x1, y0, col);
    draw_hline(buf, w, h, x0, x1, y1, col);
    draw_vline(buf, w, h, x0, y0, y1, col);
    draw_vline(buf, w, h, x1, y0, y1, col);
}

#[allow(clippy::too_many_arguments)]
fn fill_circle_blend(buf: &mut [u32], w: i32, h: i32, cx: i32, cy: i32, r: i32, col: u32, alpha: u8) {
    let r2 = (r as i64) * (r as i64);
    let ty = (cy - r).max(0);
    let by = (cy + r).min(h - 1);
    let lx = (cx - r).max(0);
    let rx = (cx + r).min(w - 1);
    for y in ty..=by {
        let dy = (y - cy) as i64;
        let row = (y * w) as usize;
        for x in lx..=rx {
            let dx = (x - cx) as i64;
            if dx * dx + dy * dy <= r2 {
                let idx = row + x as usize;
                buf[idx] = blend_px(buf[idx], col, alpha);
            }
        }
    }
}

fn draw_circle_outline(buf: &mut [u32], w: i32, h: i32, cx: i32, cy: i32, r: i32, col: u32) {
    let mut x = r;
    let mut y = 0;
    let mut err = 1 - x;
    while x >= y {
        for &(px, py) in &[
            (cx + x, cy + y), (cx + y, cy + x), (cx - y, cy + x), (cx - x, cy + y),
            (cx - x, cy - y), (cx - y, cy - x), (cx + y, cy - x), (cx + x, cy - y),
        ] {
            put_px(buf, w, h, px, py, col);
        }
        y += 1;
        if err < 0 {
            err += 2 * y + 1;
        } else {
            x -= 1;
            err += 2 * (y - x + 1);
        }
    }
}

/// Tiny 5x7 uppercase/digit bitmap font for HUD labels.
fn glyph_5x7(ch: char) -> [u8; 7] {
    match ch.to_ascii_uppercase() {
        'A' => [0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11],
        'B' => [0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E],
        'C' => [0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E],
        'D' => [0x1E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x1E],
        'E' => [0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F],
        'F' => [0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10],
        'G' => [0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F],
        'H' => [0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11],
        'I' => [0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E],
        'J' => [0x07, 0x02, 0x02, 0x02, 0x12, 0x12, 0x0C],
        'K' => [0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11],
        'L' => [0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F],
        'M' => [0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11],
        'N' => [0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11],
        'O' => [0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E],
        'P' => [0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10],
        'Q' => [0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D],
        'R' => [0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11],
        'S' => [0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E],
        'T' => [0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04],
        'U' => [0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E],
        'V' => [0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04],
        'W' => [0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11],
        'X' => [0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11],
        'Y' => [0x11, 0x11, 0x0A, 0x04, 0x04, 0x04, 0x04],
        'Z' => [0x1F, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1F],
        '0' => [0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E],
        '1' => [0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E],
        '2' => [0x0E, 0x11, 0x01, 0x02, 0x04, 0x08, 0x1F],
        '3' => [0x1E, 0x01, 0x01, 0x0E, 0x01, 0x01, 0x1E],
        '4' => [0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02],
        '5' => [0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E],
        '6' => [0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E],
        '7' => [0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08],
        '8' => [0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E],
        '9' => [0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C],
        ':' => [0x00, 0x04, 0x04, 0x00, 0x04, 0x04, 0x00],
        '-' => [0x00, 0x00, 0x00, 0x1F, 0x00, 0x00, 0x00],
        '|' => [0x04, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04],
        '*' => [0x00, 0x15, 0x0E, 0x1F, 0x0E, 0x15, 0x00],
        '#' => [0x0A, 0x1F, 0x0A, 0x0A, 0x1F, 0x0A, 0x00],
        '.' => [0x00, 0x00, 0x00, 0x00, 0x00, 0x0C, 0x0C],
        '(' => [0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02],
        ')' => [0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08],
        _ => [0x00; 7],
    }
}

#[allow(clippy::too_many_arguments)]
fn draw_text(buf: &mut [u32], w: i32, h: i32, x0: i32, y0: i32, text: &str, col: u32, scale: i32) {
    let mut cx = x0;
    for ch in text.chars() {
        let rows = glyph_5x7(ch);
        for (ry, &bits) in rows.iter().enumerate() {
            for rx in 0..5 {
                if (bits & (1 << (4 - rx))) != 0 {
                    for sy in 0..scale {
                        for sx in 0..scale {
                            put_px(buf, w, h, cx + rx * scale + sx, y0 + ry as i32 * scale + sy, col);
                        }
                    }
                }
            }
        }
        cx += 6 * scale;
    }
}
