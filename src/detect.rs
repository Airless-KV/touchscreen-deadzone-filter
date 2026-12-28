//! Live ghost-touch capture, DBSCAN spatial clustering, behavior classification
//! (`GHOST` / `SWIPE` / `STRAY`), and interactive 2-tap corner calibration.

use crate::device::{find_target_device, get_axis_ranges};
use crate::zone::{to_pct, Zone};
use evdev::{AbsoluteAxisCode, EventType, KeyCode};
use std::collections::{HashMap, VecDeque};
use std::io::{self, Write};
use std::time::{Duration, Instant};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ClusterKind {
    Ghost,
    Swipe,
    Stray,
}

impl ClusterKind {
    pub fn label(self) -> &'static str {
        match self {
            ClusterKind::Ghost => "GHOST",
            ClusterKind::Swipe => "SWIPE",
            ClusterKind::Stray => "STRAY",
        }
    }
}

#[derive(Debug, Clone)]
pub struct DetectedCluster {
    pub cx: i32,
    pub cy: i32,
    pub radius: i32,
    pub hits: usize,
    pub kind: ClusterKind,
}

impl DetectedCluster {
    pub fn to_zone(&self, idx: usize) -> Zone {
        Zone::circle(
            self.cx,
            self.cy,
            self.radius.max(15),
            format!("detect-{}", idx + 1),
        )
    }
}

/// Cluster raw `(x, y) -> hit_count` samples using DBSCAN and classify each cluster.
pub fn cluster_hits(
    hits: &HashMap<(i32, i32), usize>,
    bounds: [i32; 4],
    min_hits: usize,
) -> Vec<DetectedCluster> {
    if hits.is_empty() {
        return Vec::new();
    }
    let [xmin, xmax, ymin, ymax] = bounds;
    let diag = (((xmax - xmin).max(1) as f64).hypot((ymax - ymin).max(1) as f64)).max(1.0);
    let eps = (diag * 0.025).clamp(25.0, 450.0);
    let eps_sq = eps * eps;
    let pad = (diag * 0.008).clamp(15.0, 120.0);

    let pts: Vec<(i32, i32, usize)> = hits.iter().map(|(&(x, y), &c)| (x, y, c)).collect();
    let n = pts.len();
    let mut visited = vec![false; n];
    let mut assigned = vec![false; n];
    let mut clusters = Vec::new();

    for i in 0..n {
        if visited[i] {
            continue;
        }
        visited[i] = true;
        let neighbors = region_query(&pts, i, eps_sq);
        let weight: usize = neighbors.iter().map(|&j| pts[j].2).sum();
        if weight < min_hits.max(1) {
            continue;
        }

        let mut members = Vec::new();
        let mut queue: VecDeque<usize> = neighbors.into_iter().collect();
        while let Some(curr) = queue.pop_front() {
            if !visited[curr] {
                visited[curr] = true;
                let n2 = region_query(&pts, curr, eps_sq);
                let w2: usize = n2.iter().map(|&j| pts[j].2).sum();
                if w2 >= min_hits.max(1) {
                    for nb in n2 {
                        if !visited[nb] {
                            queue.push_back(nb);
                        }
                    }
                }
            }
            if !assigned[curr] {
                assigned[curr] = true;
                members.push(curr);
            }
        }

        if members.is_empty() {
            continue;
        }

        let mut sum_w = 0.0;
        let mut sum_x = 0.0;
        let mut sum_y = 0.0;
        for &m in &members {
            let (x, y, c) = pts[m];
            let w = c as f64;
            sum_w += w;
            sum_x += x as f64 * w;
            sum_y += y as f64 * w;
        }
        let cx = (sum_x / sum_w).round() as i32;
        let cy = (sum_y / sum_w).round() as i32;

        let mut max_dist = 0.0f64;
        for &m in &members {
            let (x, y, _) = pts[m];
            let d = ((x - cx) as f64).hypot((y - cy) as f64);
            max_dist = max_dist.max(d);
        }

        let total_hits = sum_w as usize;
        let spread_pct = (max_dist / diag) * 100.0;
        let kind = if total_hits >= min_hits.max(3) && spread_pct <= 2.5 {
            ClusterKind::Ghost
        } else if spread_pct > 2.5 {
            ClusterKind::Swipe
        } else {
            ClusterKind::Stray
        };

        let radius = (max_dist + pad).ceil() as i32;
        clusters.push(DetectedCluster {
            cx,
            cy,
            radius,
            hits: total_hits,
            kind,
        });
    }

    clusters.sort_by_key(|c| std::cmp::Reverse(c.hits));
    clusters
}

fn region_query(pts: &[(i32, i32, usize)], idx: usize, eps_sq: f64) -> Vec<usize> {
    let (x0, y0, _) = pts[idx];
    let mut out = Vec::new();
    for (j, &(x1, y1, _)) in pts.iter().enumerate() {
        let dx = (x1 - x0) as f64;
        let dy = (y1 - y0) as f64;
        if dx * dx + dy * dy <= eps_sq {
            out.push(j);
        }
    }
    out
}

/// Non-blocking live touch coordinate reader shared by CLI `--detect` and TUI Detect tab.
pub struct LiveTouchReader {
    dev: evdev::Device,
    pub dev_name: String,
    pub bounds: [i32; 4],
    cur_slot: i32,
    slot_xy: HashMap<i32, (Option<i32>, Option<i32>)>,
    st_x: Option<i32>,
    st_y: Option<i32>,
    st_down: bool,
}

impl LiveTouchReader {
    pub fn open(device_spec: Option<&str>, prefer_virtual: bool) -> Result<Self, String> {
        let (_, dev) = find_target_device(device_spec, prefer_virtual)?;
        let dev_name = dev.name().unwrap_or("Touchscreen").to_string();
        let (_, bounds_opt) = get_axis_ranges(&dev);
        let bounds = bounds_opt.unwrap_or([0, 32767, 0, 32767]);
        dev.set_nonblocking(true)
            .map_err(|e| format!("Failed to set nonblocking on {dev_name}: {e}"))?;
        Ok(Self {
            dev,
            dev_name,
            bounds,
            cur_slot: 0,
            slot_xy: HashMap::new(),
            st_x: None,
            st_y: None,
            st_down: false,
        })
    }

    /// Drain pending touch coordinates without blocking.
    pub fn poll_points(&mut self) -> Vec<(i32, i32)> {
        let mut pts = Vec::new();
        let Ok(events) = self.dev.fetch_events() else {
            return pts;
        };
        let mut dirty_slots = Vec::new();
        let mut st_dirty = false;

        for ev in events {
            match ev.event_type() {
                EventType::ABSOLUTE => match AbsoluteAxisCode(ev.code()) {
                    AbsoluteAxisCode::ABS_MT_SLOT => self.cur_slot = ev.value(),
                    AbsoluteAxisCode::ABS_MT_POSITION_X => {
                        let e = self.slot_xy.entry(self.cur_slot).or_insert((None, None));
                        e.0 = Some(ev.value());
                        dirty_slots.push(self.cur_slot);
                    }
                    AbsoluteAxisCode::ABS_MT_POSITION_Y => {
                        let e = self.slot_xy.entry(self.cur_slot).or_insert((None, None));
                        e.1 = Some(ev.value());
                        dirty_slots.push(self.cur_slot);
                    }
                    AbsoluteAxisCode::ABS_MT_TRACKING_ID if ev.value() == -1 => {
                        self.slot_xy.remove(&self.cur_slot);
                    }
                    AbsoluteAxisCode::ABS_X => {
                        self.st_x = Some(ev.value());
                        st_dirty = true;
                    }
                    AbsoluteAxisCode::ABS_Y => {
                        self.st_y = Some(ev.value());
                        st_dirty = true;
                    }
                    _ => {}
                },
                EventType::KEY if KeyCode(ev.code()) == KeyCode::BTN_TOUCH => {
                    self.st_down = ev.value() != 0;
                    if self.st_down {
                        st_dirty = true;
                    }
                }
                EventType::SYNCHRONIZATION => {
                    dirty_slots.sort_unstable();
                    dirty_slots.dedup();
                    if !dirty_slots.is_empty() {
                        for s in dirty_slots.drain(..) {
                            if let Some(&(Some(x), Some(y))) = self.slot_xy.get(&s) {
                                pts.push((x, y));
                            }
                        }
                    } else if st_dirty && self.st_down {
                        if let (Some(x), Some(y)) = (self.st_x, self.st_y) {
                            pts.push((x, y));
                        }
                    }
                    st_dirty = false;
                }
                _ => {}
            }
        }
        pts
    }
}

/// CLI interactive ghost-touch detector.
pub fn run_detect_cli(
    device_spec: Option<&str>,
    delay_secs: u64,
    duration_secs: Option<u64>,
    min_hits: usize,
) -> Result<(Vec<DetectedCluster>, [i32; 4], String), String> {
    let mut reader = LiveTouchReader::open(device_spec, device_spec.is_none())?;
    let bounds = reader.bounds;
    let dev_name = reader.dev_name.clone();

    if delay_secs > 0 {
        for rem in (1..=delay_secs).rev() {
            print!("\r[*] Hands off screen! Starting ghost capture in {rem}s... ");
            let _ = io::stdout().flush();
            std::thread::sleep(Duration::from_secs(1));
        }
        println!("\r[*] Capturing on '{}' (Ctrl+C to stop)...            ", dev_name);
    } else {
        println!("[*] Capturing on '{}' (Ctrl+C to stop)...", dev_name);
    }

    let stop = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let _ = signal_hook::flag::register(signal_hook::consts::SIGINT, std::sync::Arc::clone(&stop));

    let mut hits: HashMap<(i32, i32), usize> = HashMap::new();
    let start = Instant::now();
    let mut last_print = Instant::now();
    let mut total_events = 0usize;

    while !stop.load(std::sync::atomic::Ordering::Relaxed) {
        if let Some(dur) = duration_secs {
            if start.elapsed() >= Duration::from_secs(dur) {
                break;
            }
        }
        for pt in reader.poll_points() {
            *hits.entry(pt).or_insert(0) += 1;
            total_events += 1;
        }
        if last_print.elapsed() >= Duration::from_millis(500) {
            let clusters = cluster_hits(&hits, bounds, min_hits);
            print!(
                "\r[*] Elapsed: {:>3}s | Samples: {:>5} | Clusters: {:>2}  ",
                start.elapsed().as_secs(),
                total_events,
                clusters.len()
            );
            let _ = io::stdout().flush();
            last_print = Instant::now();
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    println!();

    let clusters = cluster_hits(&hits, bounds, min_hits);
    if clusters.is_empty() {
        println!("[*] No ghost clusters detected (min_hits={min_hits}).");
    } else {
        println!("[+] Detected {} cluster(s):", clusters.len());
        for (i, c) in clusters.iter().enumerate() {
            let xp = to_pct(c.cx, bounds[0], bounds[1]);
            let yp = to_pct(c.cy, bounds[2], bounds[3]);
            println!(
                "  [{i}] {:<5} ({xp:>5.1}%, {yp:>5.1}%) raw=({}, {}) r={} hits={}",
                c.kind.label(),
                c.cx,
                c.cy,
                c.radius,
                c.hits
            );
        }
    }
    Ok((clusters, bounds, dev_name))
}

/// CLI interactive 2-tap rectangular corner calibration wizard.
pub fn run_calibrate_cli(
    device_spec: Option<&str>,
    pad_pct: f64,
) -> Result<(Zone, [i32; 4], String), String> {
    let mut reader = LiveTouchReader::open(device_spec, false)?;
    let bounds = reader.bounds;
    let dev_name = reader.dev_name.clone();
    println!("[*] 2-Tap Calibration on '{dev_name}' (padding={pad_pct:.1}%)");

    let wait_tap = |r: &mut LiveTouchReader, prompt: &str| -> Result<(i32, i32), String> {
        println!("{prompt}");
        // Drain stale events
        let _ = r.poll_points();
        let deadline = Instant::now() + Duration::from_secs(30);
        while Instant::now() < deadline {
            let pts = r.poll_points();
            if let Some(&pt) = pts.first() {
                // Brief settle delay to avoid double-registering the same tap
                std::thread::sleep(Duration::from_millis(350));
                let _ = r.poll_points();
                return Ok(pt);
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        Err("Timed out waiting for tap (30s).".into())
    };

    let (x1, y1) = wait_tap(&mut reader, "  1/2: Tap TOP-LEFT corner of the deadzone...")?;
    println!(
        "      Captured ({x1}, {y1}) ({:.1}%, {:.1}%)",
        to_pct(x1, bounds[0], bounds[1]),
        to_pct(y1, bounds[2], bounds[3])
    );
    let (x2, y2) = wait_tap(&mut reader, "  2/2: Tap BOTTOM-RIGHT corner of the deadzone...")?;
    println!(
        "      Captured ({x2}, {y2}) ({:.1}%, {:.1}%)",
        to_pct(x2, bounds[0], bounds[1]),
        to_pct(y2, bounds[2], bounds[3])
    );

    let pad_x = (((bounds[1] - bounds[0]) as f64) * (pad_pct / 100.0)).round() as i32;
    let pad_y = (((bounds[3] - bounds[2]) as f64) * (pad_pct / 100.0)).round() as i32;
    let rx1 = (x1.min(x2) - pad_x).clamp(bounds[0], bounds[1]);
    let rx2 = (x1.max(x2) + pad_x).clamp(bounds[0], bounds[1]);
    let ry1 = (y1.min(y2) - pad_y).clamp(bounds[2], bounds[3]);
    let ry2 = (y1.max(y2) + pad_y).clamp(bounds[2], bounds[3]);

    let zone = Zone::rect(rx1, ry1, rx2, ry2, "calibrated");
    Ok((zone, bounds, dev_name))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dbscan_clusters_tight_ghost_spot() {
        let mut hits = HashMap::new();
        hits.insert((100, 200), 10);
        hits.insert((105, 202), 8);
        hits.insert((102, 198), 7);
        hits.insert((2000, 2000), 1); // noise below min_hits
        let clusters = cluster_hits(&hits, [0, 32767, 0, 32767], 5);
        assert_eq!(clusters.len(), 1);
        assert_eq!(clusters[0].kind, ClusterKind::Ghost);
        assert_eq!(clusters[0].hits, 25);
    }
}
