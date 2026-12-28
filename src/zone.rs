//! Deadzone geometry (rectangles, pinpoint circles, allowlist holes),
//! conditional filtering, subsumption detection, and circle consolidation.

use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fmt;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "lowercase")]
pub enum ZoneShape {
    Rect { x1: i32, y1: i32, x2: i32, y2: i32 },
    Circle { cx: i32, cy: i32, radius: i32 },
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Zone {
    #[serde(flatten)]
    pub shape: ZoneShape,
    #[serde(default)]
    pub desc: String,
    #[serde(default, skip_serializing_if = "is_false")]
    pub allow: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub min_pressure: Option<i32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub min_touch_major: Option<i32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_duration: Option<f64>,
}

fn is_false(b: &bool) -> bool {
    !*b
}

impl Zone {
    pub fn rect(x1: i32, y1: i32, x2: i32, y2: i32, desc: impl Into<String>) -> Self {
        Self {
            shape: ZoneShape::Rect {
                x1: x1.min(x2),
                y1: y1.min(y2),
                x2: x1.max(x2),
                y2: y1.max(y2),
            },
            desc: desc.into(),
            allow: false,
            min_pressure: None,
            min_touch_major: None,
            max_duration: None,
        }
    }

    pub fn circle(cx: i32, cy: i32, radius: i32, desc: impl Into<String>) -> Self {
        Self {
            shape: ZoneShape::Circle {
                cx,
                cy,
                radius: radius.max(1),
            },
            desc: desc.into(),
            allow: false,
            min_pressure: None,
            min_touch_major: None,
            max_duration: None,
        }
    }

    pub fn with_allow(mut self, allow: bool) -> Self {
        self.allow = allow;
        self
    }

    pub fn with_conditions(
        mut self,
        min_pressure: Option<i32>,
        min_touch_major: Option<i32>,
        max_duration: Option<f64>,
    ) -> Self {
        self.min_pressure = min_pressure;
        self.min_touch_major = min_touch_major;
        self.max_duration = max_duration;
        self
    }

    /// Normalize rect coordinates (`x1 <= x2`, `y1 <= y2`) and circle radius (`>= 1`).
    pub fn normalized(mut self) -> Self {
        match &mut self.shape {
            ZoneShape::Rect { x1, y1, x2, y2 } => {
                if *x1 > *x2 {
                    std::mem::swap(x1, x2);
                }
                if *y1 > *y2 {
                    std::mem::swap(y1, y2);
                }
            }
            ZoneShape::Circle { radius, .. } => {
                if *radius < 1 {
                    *radius = 1;
                }
            }
        }
        self
    }

    #[inline]
    pub fn contains(&self, x: i32, y: i32) -> bool {
        match self.shape {
            ZoneShape::Rect { x1, y1, x2, y2 } => x >= x1 && x <= x2 && y >= y1 && y <= y2,
            ZoneShape::Circle { cx, cy, radius } => {
                let dx = (x as i64) - (cx as i64);
                let dy = (y as i64) - (cy as i64);
                let r = radius as i64;
                dx * dx + dy * dy <= r * r
            }
        }
    }

    #[inline]
    pub fn is_unconditional(&self) -> bool {
        self.min_pressure.is_none()
            && self.min_touch_major.is_none()
            && self.max_duration.is_none()
    }

    pub fn conditions_match(&self, other: &Zone) -> bool {
        self.min_pressure == other.min_pressure
            && self.min_touch_major == other.min_touch_major
            && self.max_duration == other.max_duration
    }

    pub fn blocks_contact(
        &self,
        pressure: Option<i32>,
        touch_major: Option<i32>,
        duration: Option<f64>,
    ) -> bool {
        if self.is_unconditional() {
            return true;
        }
        if let (Some(mp), Some(p)) = (self.min_pressure, pressure) {
            if p < mp {
                return true;
            }
        }
        if let (Some(mm), Some(m)) = (self.min_touch_major, touch_major) {
            if m < mm {
                return true;
            }
        }
        if let (Some(md), Some(d)) = (self.max_duration, duration) {
            if d > md {
                return true;
            }
        }
        false
    }

    pub fn format_summary(&self, bounds: Option<[i32; 4]>) -> String {
        let mut tags = Vec::new();
        if self.allow {
            tags.push("ALLOW".to_string());
        }
        if let Some(p) = self.min_pressure {
            tags.push(format!("p<{p}"));
        }
        if let Some(m) = self.min_touch_major {
            tags.push(format!("maj<{m}"));
        }
        if let Some(d) = self.max_duration {
            tags.push(format!("t>{d:.1}s"));
        }
        let tag_str = if tags.is_empty() {
            String::new()
        } else {
            format!(" [{}]", tags.join(","))
        };
        let label = if self.desc.is_empty() {
            String::new()
        } else {
            format!(" ({})", self.desc)
        };

        match self.shape {
            ZoneShape::Circle { cx, cy, radius } => {
                if let Some([xmin, xmax, ymin, ymax]) = bounds {
                    let xp = to_pct(cx, xmin, xmax);
                    let yp = to_pct(cy, ymin, ymax);
                    let rp = (radius as f64) / ((xmax - xmin).max(1) as f64) * 100.0;
                    format!("Circle ({xp:.1}%, {yp:.1}%) r={rp:.1}%{tag_str}{label}")
                } else {
                    format!("Circle ({cx}, {cy}) r={radius}{tag_str}{label}")
                }
            }
            ZoneShape::Rect { x1, y1, x2, y2 } => {
                if let Some([xmin, xmax, ymin, ymax]) = bounds {
                    let x1p = to_pct(x1, xmin, xmax);
                    let y1p = to_pct(y1, ymin, ymax);
                    let x2p = to_pct(x2, xmin, xmax);
                    let y2p = to_pct(y2, ymin, ymax);
                    format!("Rect X:{x1p:.1}%..{x2p:.1}% Y:{y1p:.1}%..{y2p:.1}%{tag_str}{label}")
                } else {
                    format!("Rect X:{x1}..{x2} Y:{y1}..{y2}{tag_str}{label}")
                }
            }
        }
    }
}

impl fmt::Display for Zone {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}", self.format_summary(None))
    }
}

#[inline]
pub fn to_pct(val: i32, lo: i32, hi: i32) -> f64 {
    let span = (hi - lo).max(1) as f64;
    ((val - lo) as f64 / span * 100.0).clamp(0.0, 100.0)
}

#[inline]
pub fn from_pct(pct: f64, lo: i32, hi: i32) -> i32 {
    let span = (hi - lo).max(1) as f64;
    lo + ((pct / 100.0) * span).round() as i32
}

/// Evaluates whether `(x, y)` should be blocked by `zones`.
/// Allowlist holes (`allow == true`) take precedence over blocking zones.
#[inline]
pub fn evaluate_zones(
    zones: &[Zone],
    x: i32,
    y: i32,
    pressure: Option<i32>,
    touch_major: Option<i32>,
    duration: Option<f64>,
) -> bool {
    for z in zones {
        if z.allow && z.contains(x, y) {
            return false;
        }
    }
    for z in zones {
        if !z.allow && z.contains(x, y) && z.blocks_contact(pressure, touch_major, duration) {
            return true;
        }
    }
    false
}

/// Returns index of an existing zone if `zone` closely duplicates it.
pub fn find_duplicate_zone(zone: &Zone, existing: &[Zone], tol: i32) -> Option<usize> {
    let tol_f = tol as f64;
    for (idx, ez) in existing.iter().enumerate() {
        if zone.allow != ez.allow {
            continue;
        }
        match (&zone.shape, &ez.shape) {
            (
                ZoneShape::Circle { cx: x1, cy: y1, radius: r1 },
                ZoneShape::Circle { cx: x2, cy: y2, radius: r2 },
            ) => {
                let d = (((x1 - x2) as f64).powi(2) + ((y1 - y2) as f64).powi(2)).sqrt();
                if d <= tol_f && (r1 - r2).abs() <= tol {
                    return Some(idx);
                }
            }
            (
                ZoneShape::Rect { x1: ax1, y1: ay1, x2: ax2, y2: ay2 },
                ZoneShape::Rect { x1: bx1, y1: by1, x2: bx2, y2: by2 },
            ) => {
                if (ax1 - bx1).abs() <= tol
                    && (ay1 - by1).abs() <= tol
                    && (ax2 - bx2).abs() <= tol
                    && (ay2 - by2).abs() <= tol
                {
                    return Some(idx);
                }
            }
            _ => {}
        }
    }
    None
}

/// Returns true if blocking zone `inner` is completely covered by blocking zone `outer`.
pub fn is_zone_subsumed(inner: &Zone, outer: &Zone) -> bool {
    if inner.allow || outer.allow {
        return false;
    }
    if !outer.is_unconditional() && !inner.conditions_match(outer) {
        return false;
    }
    match (&inner.shape, &outer.shape) {
        (
            ZoneShape::Rect { x1: ix1, y1: iy1, x2: ix2, y2: iy2 },
            ZoneShape::Rect { x1: ox1, y1: oy1, x2: ox2, y2: oy2 },
        ) => ox1 <= ix1 && ix2 <= ox2 && oy1 <= iy1 && iy2 <= oy2,
        (
            ZoneShape::Circle { cx: icx, cy: icy, radius: ir },
            ZoneShape::Circle { cx: ocx, cy: ocy, radius: or },
        ) => {
            let d = (((icx - ocx) as f64).powi(2) + ((icy - ocy) as f64).powi(2)).sqrt();
            d + (*ir as f64) <= (*or as f64)
        }
        (
            ZoneShape::Circle { cx, cy, radius },
            ZoneShape::Rect { x1, y1, x2, y2 },
        ) => {
            *x1 <= cx - radius && cx + radius <= *x2 && *y1 <= cy - radius && cy + radius <= *y2
        }
        (
            ZoneShape::Rect { x1, y1, x2, y2 },
            ZoneShape::Circle { .. },
        ) => {
            outer.contains(*x1, *y1)
                && outer.contains(*x1, *y2)
                && outer.contains(*x2, *y1)
                && outer.contains(*x2, *y2)
        }
    }
}

pub fn find_subsumed_zones(zones: &[Zone]) -> HashMap<usize, usize> {
    let mut candidates: HashMap<usize, Vec<usize>> = HashMap::new();
    for (i, zi) in zones.iter().enumerate() {
        if zi.allow {
            continue;
        }
        let mut covers = Vec::new();
        for (j, zj) in zones.iter().enumerate() {
            if i == j || zj.allow {
                continue;
            }
            if is_zone_subsumed(zi, zj) {
                if is_zone_subsumed(zj, zi) && j > i {
                    continue;
                }
                covers.push(j);
            }
        }
        if !covers.is_empty() {
            candidates.insert(i, covers);
        }
    }
    let mut result = HashMap::new();
    for (&i, covers) in &candidates {
        let preferred = covers
            .iter()
            .copied()
            .find(|j| !candidates.contains_key(j))
            .unwrap_or(covers[0]);
        result.insert(i, preferred);
    }
    result
}

fn circle_overlap_ratio(c1: &Zone, c2: &Zone) -> f64 {
    let (cx1, cy1, r1) = match c1.shape {
        ZoneShape::Circle { cx, cy, radius } => (cx as f64, cy as f64, radius as f64),
        _ => return 0.0,
    };
    let (cx2, cy2, r2) = match c2.shape {
        ZoneShape::Circle { cx, cy, radius } => (cx as f64, cy as f64, radius as f64),
        _ => return 0.0,
    };
    let d = (cx1 - cx2).hypot(cy1 - cy2);
    if d >= r1 + r2 {
        return 0.0;
    }
    if d + r1.min(r2) <= r1.max(r2) {
        return 1.0;
    }
    let a1 = ((d * d + r1 * r1 - r2 * r2) / (2.0 * d * r1)).clamp(-1.0, 1.0);
    let a2 = ((d * d + r2 * r2 - r1 * r1) / (2.0 * d * r2)).clamp(-1.0, 1.0);
    let part1 = r1 * r1 * a1.acos();
    let part2 = r2 * r2 * a2.acos();
    let part3 = 0.5 * ((-d + r1 + r2) * (d + r1 - r2) * (d - r1 + r2) * (d + r1 + r2)).max(0.0).sqrt();
    let inter = (part1 + part2 - part3).max(0.0);
    let min_area = std::f64::consts::PI * r1.min(r2).powi(2);
    (inter / min_area.max(1e-6)).min(1.0)
}

fn minimal_enclosing_circle(c1: &Zone, c2: &Zone) -> Zone {
    let (cx1, cy1, r1) = match c1.shape {
        ZoneShape::Circle { cx, cy, radius } => (cx as f64, cy as f64, radius as f64),
        _ => return c1.clone(),
    };
    let (cx2, cy2, r2) = match c2.shape {
        ZoneShape::Circle { cx, cy, radius } => (cx as f64, cy as f64, radius as f64),
        _ => return c2.clone(),
    };
    let d = (cx2 - cx1).hypot(cy2 - cy1);
    let desc = if !c1.desc.is_empty() {
        c1.desc.clone()
    } else {
        c2.desc.clone()
    };
    if d + r2 <= r1 {
        return Zone::circle(cx1.round() as i32, cy1.round() as i32, r1.round() as i32, desc);
    }
    if d + r1 <= r2 {
        return Zone::circle(cx2.round() as i32, cy2.round() as i32, r2.round() as i32, desc);
    }
    let new_r = ((d + r1 + r2) / 2.0).ceil() as i32;
    let (new_cx, new_cy) = if d > 1e-6 {
        let t = (d + r2 - r1) / (2.0 * d);
        (
            (cx1 + t * (cx2 - cx1)).round() as i32,
            (cy1 + t * (cy2 - cy1)).round() as i32,
        )
    } else {
        (cx1.round() as i32, cy1.round() as i32)
    };
    let desc = if desc.is_empty() {
        format!("merged-{new_cx},{new_cy}")
    } else {
        desc
    };
    Zone::circle(new_cx, new_cy, new_r, desc)
}

#[derive(Debug, Clone, Default)]
pub struct ConsolidateStats {
    pub removed_subsumed: usize,
    pub merged_circles: usize,
}

/// Removes subsumed blocking zones and merges heavily overlapping unconditional circles,
/// while preserving all allowlist holes (`allow == true`).
pub fn consolidate_zones(zones: &[Zone], overlap_ratio: f64) -> (Vec<Zone>, ConsolidateStats) {
    let allow_zones: Vec<Zone> = zones.iter().filter(|z| z.allow).cloned().collect();
    let sub_map = find_subsumed_zones(zones);
    let mut removed_subsumed = sub_map.len();

    let mut circles = Vec::new();
    let mut other_blocking = Vec::new();
    for (idx, z) in zones.iter().enumerate() {
        if z.allow || sub_map.contains_key(&idx) {
            continue;
        }
        if matches!(z.shape, ZoneShape::Circle { .. }) && z.is_unconditional() {
            circles.push(z.clone());
        } else {
            other_blocking.push(z.clone());
        }
    }

    let mut merged_circles = 0;
    let mut changed = true;
    while changed && circles.len() > 1 {
        changed = false;
        'outer: for i in 0..circles.len() {
            for j in (i + 1)..circles.len() {
                if circle_overlap_ratio(&circles[i], &circles[j]) >= overlap_ratio {
                    let merged = minimal_enclosing_circle(&circles[i], &circles[j]);
                    circles[i] = merged;
                    circles.remove(j);
                    merged_circles += 1;
                    changed = true;
                    break 'outer;
                }
            }
        }
    }

    let mut combined_blocking = other_blocking;
    combined_blocking.extend(circles);
    let post_sub = find_subsumed_zones(&combined_blocking);
    if !post_sub.is_empty() {
        removed_subsumed += post_sub.len();
        combined_blocking = combined_blocking
            .into_iter()
            .enumerate()
            .filter(|(idx, _)| !post_sub.contains_key(idx))
            .map(|(_, z)| z)
            .collect();
    }

    combined_blocking.extend(allow_zones);
    (
        combined_blocking,
        ConsolidateStats {
            removed_subsumed,
            merged_circles,
        },
    )
}

/// Parse index/range specifications such as `"0"` or `"1,3-5"`.
pub fn parse_index_selection(spec: &str, max_len: usize) -> Result<Vec<usize>, String> {
    let mut out = Vec::new();
    for tok in spec.split(',').map(|s| s.trim()).filter(|s| !s.is_empty()) {
        if let Some((a, b)) = tok.split_once('-') {
            let start: usize = a
                .trim()
                .parse()
                .map_err(|_| format!("Invalid range start: '{tok}'"))?;
            let end: usize = b
                .trim()
                .parse()
                .map_err(|_| format!("Invalid range end: '{tok}'"))?;
            let (lo, hi) = if start <= end { (start, end) } else { (end, start) };
            for idx in lo..=hi {
                if idx >= max_len {
                    return Err(format!("Index {idx} out of range (0..{max_len})"));
                }
                if !out.contains(&idx) {
                    out.push(idx);
                }
            }
        } else {
            let idx: usize = tok
                .parse()
                .map_err(|_| format!("Invalid index: '{tok}'"))?;
            if idx >= max_len {
                return Err(format!("Index {idx} out of range (0..{max_len})"));
            }
            if !out.contains(&idx) {
                out.push(idx);
            }
        }
    }
    out.sort_unstable();
    Ok(out)
}

/// Estimate percentage of the screen blocked by `zones` via a coarse grid sample.
pub fn estimate_blocked_coverage(zones: &[Zone], bounds: [i32; 4]) -> f64 {
    if zones.is_empty() {
        return 0.0;
    }
    let [xmin, xmax, ymin, ymax] = bounds;
    let cols = 64;
    let rows = 36;
    let mut blocked = 0usize;
    let total = cols * rows;
    for r in 0..rows {
        let y = ymin + (((r as f64 + 0.5) / rows as f64) * (ymax - ymin) as f64) as i32;
        for c in 0..cols {
            let x = xmin + (((c as f64 + 0.5) / cols as f64) * (xmax - xmin) as f64) as i32;
            if evaluate_zones(zones, x, y, None, None, None) {
                blocked += 1;
            }
        }
    }
    (blocked as f64 / total as f64) * 100.0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rect_and_circle_containment() {
        let r = Zone::rect(100, 200, 50, 150, "r");
        assert!(r.contains(75, 175));
        assert!(!r.contains(49, 175));

        let c = Zone::circle(100, 100, 10, "c");
        assert!(c.contains(100, 110));
        assert!(!c.contains(108, 108));
    }

    #[test]
    fn allowlist_hole_precedence() {
        let zones = vec![
            Zone::rect(0, 0, 1000, 1000, "big"),
            Zone::circle(500, 500, 50, "hole").with_allow(true),
        ];
        assert!(evaluate_zones(&zones, 100, 100, None, None, None));
        assert!(!evaluate_zones(&zones, 500, 500, None, None, None));
    }

    #[test]
    fn conditional_blocking() {
        let z = Zone::rect(0, 0, 100, 100, "cond").with_conditions(Some(30), Some(10), Some(2.0));
        assert!(!z.blocks_contact(Some(40), Some(15), Some(0.5)));
        assert!(z.blocks_contact(Some(20), Some(15), Some(0.5)));
        assert!(z.blocks_contact(Some(40), Some(5), Some(0.5)));
        assert!(z.blocks_contact(Some(40), Some(15), Some(2.5)));
    }

    #[test]
    fn consolidation_merges_circles_and_keeps_holes() {
        let zones = vec![
            Zone::circle(100, 100, 30, "a"),
            Zone::circle(110, 100, 30, "b"),
            Zone::circle(105, 100, 5, "hole").with_allow(true),
        ];
        let (out, stats) = consolidate_zones(&zones, 0.35);
        assert_eq!(stats.merged_circles, 1);
        assert_eq!(out.len(), 2);
        assert!(out.iter().any(|z| z.allow));
    }

    #[test]
    fn index_selection_parsing() {
        assert_eq!(parse_index_selection("0,2-4", 6).unwrap(), vec![0, 2, 3, 4]);
        assert!(parse_index_selection("7", 6).is_err());
    }
}
