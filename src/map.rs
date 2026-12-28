//! High-resolution 2x4 Unicode Braille 2D screen map renderer shared by CLI and TUI.

use crate::zone::{evaluate_zones, Zone};
use std::collections::HashMap;

const BRAILLE_BITS: [[u8; 2]; 4] = [
    [0x01, 0x08],
    [0x02, 0x10],
    [0x04, 0x20],
    [0x40, 0x80],
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CellState {
    Empty,
    Blocked,
    AllowHole,
    Selected,
    HeatLow,
    HeatMed,
    HeatHigh,
}

#[derive(Debug, Clone, Copy)]
pub struct BrailleCell {
    pub ch: char,
    pub state: CellState,
}

/// Computes a `rows x cols` matrix of 2x4 Braille cells representing `zones`
/// and optional `(x, y) -> hit_count` heatmap points.
pub fn compute_braille_map(
    bounds: [i32; 4],
    cols: usize,
    rows: usize,
    zones: &[Zone],
    selected_idx: Option<usize>,
    hits: Option<&HashMap<(i32, i32), usize>>,
    min_hits: usize,
) -> Vec<Vec<BrailleCell>> {
    let cols = cols.max(4);
    let rows = rows.max(2);
    let [xmin, xmax, ymin, ymax] = bounds;
    let xspan = (xmax - xmin).max(1) as f64;
    let yspan = (ymax - ymin).max(1) as f64;

    let sub_w = cols * 2;
    let sub_h = rows * 4;

    // Bin hits into sub-pixel buckets
    let mut hit_grid = vec![0usize; sub_w * sub_h];
    if let Some(hit_map) = hits {
        for (&(hx, hy), &cnt) in hit_map {
            let sx = (((hx - xmin) as f64 / xspan) * (sub_w - 1) as f64)
                .round()
                .clamp(0.0, (sub_w - 1) as f64) as usize;
            let sy = (((hy - ymin) as f64 / yspan) * (sub_h - 1) as f64)
                .round()
                .clamp(0.0, (sub_h - 1) as f64) as usize;
            hit_grid[sy * sub_w + sx] += cnt;
        }
    }

    let sel_zone = selected_idx.and_then(|i| zones.get(i));
    let mut matrix = Vec::with_capacity(rows);

    for r in 0..rows {
        let mut row_cells = Vec::with_capacity(cols);
        for c in 0..cols {
            let mut bits: u8 = 0;
            let mut has_sel = false;
            let mut has_allow = false;
            let mut has_block = false;
            let mut max_hit = 0usize;

            for dr in 0..4 {
                let sy = r * 4 + dr;
                let y = ymin + (((sy as f64 + 0.5) / sub_h as f64) * yspan) as i32;
                for dc in 0..2 {
                    let sx = c * 2 + dc;
                    let x = xmin + (((sx as f64 + 0.5) / sub_w as f64) * xspan) as i32;

                    let h = hit_grid[sy * sub_w + sx];
                    if h > 0 {
                        bits |= BRAILLE_BITS[dr][dc];
                        max_hit = max_hit.max(h);
                        continue;
                    }
                    if let Some(sz) = sel_zone {
                        if sz.contains(x, y) {
                            bits |= BRAILLE_BITS[dr][dc];
                            has_sel = true;
                            continue;
                        }
                    }
                    if zones.iter().any(|z| z.allow && z.contains(x, y)) {
                        bits |= BRAILLE_BITS[dr][dc];
                        has_allow = true;
                        continue;
                    }
                    if evaluate_zones(zones, x, y, None, None, None) {
                        bits |= BRAILLE_BITS[dr][dc];
                        has_block = true;
                    }
                }
            }

            let state = if max_hit >= min_hits.saturating_mul(4).max(8) {
                CellState::HeatHigh
            } else if max_hit >= min_hits.max(2) {
                CellState::HeatMed
            } else if max_hit > 0 {
                CellState::HeatLow
            } else if has_sel {
                CellState::Selected
            } else if has_allow {
                CellState::AllowHole
            } else if has_block {
                CellState::Blocked
            } else {
                CellState::Empty
            };

            let ch = if bits == 0 {
                '·'
            } else {
                char::from_u32(0x2800 + bits as u32).unwrap_or('⣿')
            };
            row_cells.push(BrailleCell { ch, state });
        }
        matrix.push(row_cells);
    }

    matrix
}

/// Render a framed terminal map string (optionally ANSI-colored).
pub fn render_terminal_map(
    bounds: [i32; 4],
    cols: usize,
    rows: usize,
    zones: &[Zone],
    color: bool,
) -> String {
    let grid = compute_braille_map(bounds, cols, rows, zones, None, None, 2);
    let mut out = String::new();
    out.push('┌');
    for _ in 0..cols {
        out.push('─');
    }
    out.push_str("┐\n");

    for row in grid {
        out.push('│');
        for cell in row {
            if color {
                let code = match cell.state {
                    CellState::Empty => "\x1b[90m",
                    CellState::Blocked => "\x1b[31m",
                    CellState::AllowHole => "\x1b[32m",
                    CellState::Selected => "\x1b[93m",
                    CellState::HeatLow => "\x1b[36m",
                    CellState::HeatMed => "\x1b[33m",
                    CellState::HeatHigh => "\x1b[91m",
                };
                out.push_str(code);
                out.push(cell.ch);
                out.push_str("\x1b[0m");
            } else {
                out.push(cell.ch);
            }
        }
        out.push_str("│\n");
    }

    out.push('└');
    for _ in 0..cols {
        out.push('─');
    }
    out.push_str("┘");
    out
}
