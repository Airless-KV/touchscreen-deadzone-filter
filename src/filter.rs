//! Pure, zero-IO Multi-Touch Protocol B (`TouchFilterMT`) and legacy Single-Touch
//! (`TouchFilterST`) filter engines operating on raw Linux input event triples.

use crate::zone::{evaluate_zones, Zone};
use std::collections::BTreeMap;
use std::time::{SystemTime, UNIX_EPOCH};

// Linux input event constants (matching linux/input-event-codes.h)
pub const EV_SYN: u16 = 0x00;
pub const EV_KEY: u16 = 0x01;
pub const EV_ABS: u16 = 0x03;

pub const SYN_REPORT: u16 = 0x00;
pub const BTN_TOUCH: u16 = 0x14a;

pub const ABS_X: u16 = 0x00;
pub const ABS_Y: u16 = 0x01;
pub const ABS_PRESSURE: u16 = 0x18;
pub const ABS_MT_SLOT: u16 = 0x2f;
pub const ABS_MT_TOUCH_MAJOR: u16 = 0x30;
pub const ABS_MT_POSITION_X: u16 = 0x35;
pub const ABS_MT_POSITION_Y: u16 = 0x36;
pub const ABS_MT_TRACKING_ID: u16 = 0x39;
pub const ABS_MT_PRESSURE: u16 = 0x3a;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RawEvent {
    pub ev_type: u16,
    pub code: u16,
    pub value: i32,
}

impl RawEvent {
    #[inline]
    pub const fn new(ev_type: u16, code: u16, value: i32) -> Self {
        Self { ev_type, code, value }
    }
}

fn unix_now_f64() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

#[derive(Debug, Clone)]
struct MtSlot {
    tracking_id: i32,
    x: Option<i32>,
    y: Option<i32>,
    props: BTreeMap<u16, i32>,
    down_ts: Option<f64>,
    origin_in_deadzone: bool,
    virtual_active: bool,
}

impl Default for MtSlot {
    fn default() -> Self {
        Self {
            tracking_id: -1,
            x: None,
            y: None,
            props: BTreeMap::new(),
            down_ts: None,
            origin_in_deadzone: false,
            virtual_active: false,
        }
    }
}

pub struct TouchFilterMT {
    pub deadzones: Vec<Zone>,
    pub has_st_compat: bool,
    pub allow_pass_through: bool,
    pub verbose: bool,
    pub bypass: bool,
    pub blocked_count: u64,
    pub passed_count: u64,
    pub last_blocked_at: Option<f64>,
    pub last_blocked_xy: Option<[i32; 2]>,
    slots: BTreeMap<i32, MtSlot>,
    current_slot: i32,
    virtual_btn_touch: i32,
    last_virt_x: Option<i32>,
    last_virt_y: Option<i32>,
}

impl TouchFilterMT {
    pub fn new(deadzones: Vec<Zone>, has_st_compat: bool, allow_pass_through: bool, verbose: bool) -> Self {
        Self {
            deadzones,
            has_st_compat,
            allow_pass_through,
            verbose,
            bypass: false,
            blocked_count: 0,
            passed_count: 0,
            last_blocked_at: None,
            last_blocked_xy: None,
            slots: BTreeMap::new(),
            current_slot: 0,
            virtual_btn_touch: 0,
            last_virt_x: None,
            last_virt_y: None,
        }
    }

    #[inline]
    pub fn is_in_deadzone(
        &self,
        x: i32,
        y: i32,
        pressure: Option<i32>,
        touch_major: Option<i32>,
        duration: Option<f64>,
    ) -> bool {
        if self.bypass {
            return false;
        }
        evaluate_zones(&self.deadzones, x, y, pressure, touch_major, duration)
    }

    /// Process a single hardware frame (events up to `SYN_REPORT`) at monotonic timestamp `now_secs`.
    pub fn process_frame(&mut self, frame: &[RawEvent], now_secs: f64) -> Vec<RawEvent> {
        let mut cur_slot_id = self.current_slot;
        let mut frame_slot_events: BTreeMap<i32, Vec<RawEvent>> = BTreeMap::new();
        let mut other_events = Vec::new();

        for &ev in frame {
            if ev.ev_type == EV_SYN {
                continue;
            }
            if ev.ev_type == EV_ABS {
                match ev.code {
                    ABS_MT_SLOT => {
                        cur_slot_id = ev.value;
                        self.current_slot = cur_slot_id;
                    }
                    ABS_MT_TRACKING_ID => {
                        let s = self.slots.entry(cur_slot_id).or_default();
                        s.tracking_id = ev.value;
                        if ev.value != -1 && s.down_ts.is_none() {
                            s.down_ts = Some(now_secs);
                        }
                        frame_slot_events.entry(cur_slot_id).or_default().push(ev);
                    }
                    ABS_MT_POSITION_X => {
                        let s = self.slots.entry(cur_slot_id).or_default();
                        s.x = Some(ev.value);
                        s.props.insert(ev.code, ev.value);
                        frame_slot_events.entry(cur_slot_id).or_default().push(ev);
                    }
                    ABS_MT_POSITION_Y => {
                        let s = self.slots.entry(cur_slot_id).or_default();
                        s.y = Some(ev.value);
                        s.props.insert(ev.code, ev.value);
                        frame_slot_events.entry(cur_slot_id).or_default().push(ev);
                    }
                    ABS_X | ABS_Y => {}
                    _ => {
                        let s = self.slots.entry(cur_slot_id).or_default();
                        s.props.insert(ev.code, ev.value);
                        frame_slot_events.entry(cur_slot_id).or_default().push(ev);
                    }
                }
            } else if ev.ev_type == EV_KEY && ev.code == BTN_TOUCH {
                // Recomputed cleanly from active virtual slots below
            } else {
                other_events.push(ev);
            }
        }

        let mut out = Vec::with_capacity(frame.len() + 6);
        let mut last_emitted_slot: Option<i32> = None;

        let slot_ids: Vec<i32> = self.slots.keys().copied().collect();
        for slot_id in slot_ids {
            let (active, x_opt, y_opt, pressure, touch_major, duration, was_virt, was_origin_dz, tracking_id) = {
                let s = self.slots.get_mut(&slot_id).unwrap();
                let active = s.tracking_id != -1;
                if active && s.down_ts.is_none() {
                    s.down_ts = Some(now_secs);
                }
                let duration = if active {
                    s.down_ts.map(|ts| (now_secs - ts).max(0.0)).unwrap_or(0.0)
                } else {
                    0.0
                };
                (
                    active,
                    s.x,
                    s.y,
                    s.props.get(&ABS_MT_PRESSURE).copied(),
                    s.props.get(&ABS_MT_TOUCH_MAJOR).copied(),
                    duration,
                    s.virtual_active,
                    s.origin_in_deadzone,
                    s.tracking_id,
                )
            };

            let has_coords = x_opt.is_some() && y_opt.is_some();
            let in_dz = match (x_opt, y_opt) {
                (Some(x), Some(y)) => {
                    self.is_in_deadzone(x, y, pressure, touch_major, Some(duration))
                }
                _ => false,
            };

            let mut origin_in_dz = was_origin_dz;
            if active && !was_virt && !origin_in_dz && has_coords && in_dz {
                origin_in_dz = true;
                self.slots.get_mut(&slot_id).unwrap().origin_in_deadzone = true;
                self.blocked_count += 1;
                self.last_blocked_at = Some(unix_now_f64());
                self.last_blocked_xy = Some([x_opt.unwrap(), y_opt.unwrap()]);
            } else if active && origin_in_dz && frame_slot_events.contains_key(&slot_id) {
                self.blocked_count += 1;
                self.last_blocked_at = Some(unix_now_f64());
                if let (Some(x), Some(y)) = (x_opt, y_opt) {
                    self.last_blocked_xy = Some([x, y]);
                }
            }

            let exceeded_max_dur = if let (Some(x), Some(y)) = (x_opt, y_opt) {
                was_virt
                    && in_dz
                    && self.deadzones.iter().any(|dz| {
                        !dz.allow
                            && dz.max_duration.is_some_and(|md| duration > md)
                            && dz.contains(x, y)
                    })
            } else {
                false
            };

            let should_be_virt = if self.allow_pass_through {
                active && has_coords && !origin_in_dz && !exceeded_max_dur
            } else {
                active && has_coords && !in_dz
            };

            if should_be_virt {
                if !was_virt {
                    if last_emitted_slot != Some(slot_id) {
                        out.push(RawEvent::new(EV_ABS, ABS_MT_SLOT, slot_id));
                        last_emitted_slot = Some(slot_id);
                    }
                    out.push(RawEvent::new(EV_ABS, ABS_MT_TRACKING_ID, tracking_id));
                    if let Some(s) = self.slots.get(&slot_id) {
                        for (&code, &val) in &s.props {
                            out.push(RawEvent::new(EV_ABS, code, val));
                        }
                    }
                    self.slots.get_mut(&slot_id).unwrap().virtual_active = true;
                    self.passed_count += 1;
                    if self.verbose {
                        eprintln!(
                            "[FILTER] Slot {slot_id} VALID DOWN at ({}, {})",
                            x_opt.unwrap(),
                            y_opt.unwrap()
                        );
                    }
                } else if let Some(evs) = frame_slot_events.get(&slot_id) {
                    if last_emitted_slot != Some(slot_id) {
                        out.push(RawEvent::new(EV_ABS, ABS_MT_SLOT, slot_id));
                        last_emitted_slot = Some(slot_id);
                    }
                    for &ev in evs {
                        if ev.code != ABS_MT_TRACKING_ID {
                            out.push(ev);
                        }
                    }
                }
            } else {
                if was_virt {
                    if last_emitted_slot != Some(slot_id) {
                        out.push(RawEvent::new(EV_ABS, ABS_MT_SLOT, slot_id));
                        last_emitted_slot = Some(slot_id);
                    }
                    out.push(RawEvent::new(EV_ABS, ABS_MT_TRACKING_ID, -1));
                    self.slots.get_mut(&slot_id).unwrap().virtual_active = false;
                    if self.verbose {
                        let reason = if in_dz { "ENTERED DEADZONE" } else { "LIFTED" };
                        eprintln!("[FILTER] Slot {slot_id} RELEASED ({reason})");
                    }
                }
                if !active {
                    let s = self.slots.get_mut(&slot_id).unwrap();
                    s.props.clear();
                    s.x = None;
                    s.y = None;
                    s.down_ts = None;
                    s.origin_in_deadzone = false;
                }
            }
        }

        let primary_xy = self
            .slots
            .values()
            .find(|s| s.virtual_active && s.x.is_some() && s.y.is_some())
            .map(|s| (s.x.unwrap(), s.y.unwrap()));

        if self.has_st_compat {
            if let Some((px, py)) = primary_xy {
                if self.last_virt_x != Some(px) {
                    out.push(RawEvent::new(EV_ABS, ABS_X, px));
                    self.last_virt_x = Some(px);
                }
                if self.last_virt_y != Some(py) {
                    out.push(RawEvent::new(EV_ABS, ABS_Y, py));
                    self.last_virt_y = Some(py);
                }
            } else {
                self.last_virt_x = None;
                self.last_virt_y = None;
            }
        }

        let desired_btn = if primary_xy.is_some() { 1 } else { 0 };
        if desired_btn != self.virtual_btn_touch {
            out.push(RawEvent::new(EV_KEY, BTN_TOUCH, desired_btn));
            self.virtual_btn_touch = desired_btn;
        }

        if !out.is_empty() {
            out.extend(other_events);
            out.push(RawEvent::new(EV_SYN, SYN_REPORT, 0));
        }

        out
    }
}

pub struct TouchFilterST {
    pub deadzones: Vec<Zone>,
    pub verbose: bool,
    pub bypass: bool,
    pub blocked_count: u64,
    pub passed_count: u64,
    pub last_blocked_at: Option<f64>,
    pub last_blocked_xy: Option<[i32; 2]>,
    x: Option<i32>,
    y: Option<i32>,
    raw_btn_touch: i32,
    virtual_btn_touch: i32,
    down_ts: Option<f64>,
    other_props: BTreeMap<u16, i32>,
}

impl TouchFilterST {
    pub fn new(deadzones: Vec<Zone>, verbose: bool) -> Self {
        Self {
            deadzones,
            verbose,
            bypass: false,
            blocked_count: 0,
            passed_count: 0,
            last_blocked_at: None,
            last_blocked_xy: None,
            x: None,
            y: None,
            raw_btn_touch: 0,
            virtual_btn_touch: 0,
            down_ts: None,
            other_props: BTreeMap::new(),
        }
    }

    pub fn process_frame(&mut self, frame: &[RawEvent], now_secs: f64) -> Vec<RawEvent> {
        let mut dirty_coords = false;
        let mut other_events = Vec::new();

        for &ev in frame {
            if ev.ev_type == EV_SYN {
                continue;
            }
            if ev.ev_type == EV_ABS {
                match ev.code {
                    ABS_X => {
                        self.x = Some(ev.value);
                        dirty_coords = true;
                    }
                    ABS_Y => {
                        self.y = Some(ev.value);
                        dirty_coords = true;
                    }
                    _ => {
                        self.other_props.insert(ev.code, ev.value);
                    }
                }
            } else if ev.ev_type == EV_KEY && ev.code == BTN_TOUCH {
                self.raw_btn_touch = ev.value;
                if ev.value == 1 && self.down_ts.is_none() {
                    self.down_ts = Some(now_secs);
                } else if ev.value == 0 {
                    self.down_ts = None;
                }
            } else {
                other_events.push(ev);
            }
        }

        let duration = if self.raw_btn_touch == 1 {
            self.down_ts.map(|ts| (now_secs - ts).max(0.0)).unwrap_or(0.0)
        } else {
            0.0
        };
        let pressure = self.other_props.get(&ABS_PRESSURE).copied();
        let in_dz = if self.bypass {
            false
        } else if let (Some(x), Some(y)) = (self.x, self.y) {
            evaluate_zones(&self.deadzones, x, y, pressure, None, Some(duration))
        } else {
            false
        };

        let desired_btn = if self.raw_btn_touch == 1 && !in_dz { 1 } else { 0 };
        if self.raw_btn_touch == 1 && in_dz && (dirty_coords || self.virtual_btn_touch == 0) {
            self.blocked_count += 1;
            self.last_blocked_at = Some(unix_now_f64());
            if let (Some(x), Some(y)) = (self.x, self.y) {
                self.last_blocked_xy = Some([x, y]);
            }
        }

        let mut out = Vec::new();
        if desired_btn == 1 {
            if self.virtual_btn_touch == 0 {
                if let Some(x) = self.x {
                    out.push(RawEvent::new(EV_ABS, ABS_X, x));
                }
                if let Some(y) = self.y {
                    out.push(RawEvent::new(EV_ABS, ABS_Y, y));
                }
                for (&c, &v) in &self.other_props {
                    out.push(RawEvent::new(EV_ABS, c, v));
                }
                out.push(RawEvent::new(EV_KEY, BTN_TOUCH, 1));
                self.virtual_btn_touch = 1;
                self.passed_count += 1;
                if self.verbose {
                    eprintln!("[FILTER] ST VALID DOWN at ({:?}, {:?})", self.x, self.y);
                }
            } else if dirty_coords {
                if let Some(x) = self.x {
                    out.push(RawEvent::new(EV_ABS, ABS_X, x));
                }
                if let Some(y) = self.y {
                    out.push(RawEvent::new(EV_ABS, ABS_Y, y));
                }
            }
        } else if self.virtual_btn_touch == 1 {
            out.push(RawEvent::new(EV_KEY, BTN_TOUCH, 0));
            self.virtual_btn_touch = 0;
        }

        if !out.is_empty() {
            out.extend(other_events);
            out.push(RawEvent::new(EV_SYN, SYN_REPORT, 0));
        }

        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mt_blocks_ghost_while_passing_real_finger() {
        let zones = vec![Zone::circle(100, 100, 30, "ghost")];
        let mut f = TouchFilterMT::new(zones, true, true, false);

        // Slot 0 ghost inside circle
        let ghost = [
            RawEvent::new(EV_ABS, ABS_MT_SLOT, 0),
            RawEvent::new(EV_ABS, ABS_MT_TRACKING_ID, 1),
            RawEvent::new(EV_ABS, ABS_MT_POSITION_X, 105),
            RawEvent::new(EV_ABS, ABS_MT_POSITION_Y, 95),
        ];
        assert!(f.process_frame(&ghost, 1.0).is_empty());
        assert_eq!(f.blocked_count, 1);

        // Slot 1 real finger outside circle while slot 0 still down
        let real = [
            RawEvent::new(EV_ABS, ABS_MT_SLOT, 1),
            RawEvent::new(EV_ABS, ABS_MT_TRACKING_ID, 2),
            RawEvent::new(EV_ABS, ABS_MT_POSITION_X, 500),
            RawEvent::new(EV_ABS, ABS_MT_POSITION_Y, 500),
        ];
        let out = f.process_frame(&real, 1.1);
        assert!(out.contains(&RawEvent::new(EV_KEY, BTN_TOUCH, 1)));
        assert!(out.contains(&RawEvent::new(EV_ABS, ABS_MT_TRACKING_ID, 2)));
        assert_eq!(f.passed_count, 1);
    }

    #[test]
    fn mt_pass_through_vs_strict() {
        let zones = vec![Zone::rect(100, 100, 200, 200, "box")];
        let mut pt = TouchFilterMT::new(zones.clone(), true, true, false);
        let mut strict = TouchFilterMT::new(zones, true, false, false);

        let start = [
            RawEvent::new(EV_ABS, ABS_MT_SLOT, 0),
            RawEvent::new(EV_ABS, ABS_MT_TRACKING_ID, 10),
            RawEvent::new(EV_ABS, ABS_MT_POSITION_X, 50),
            RawEvent::new(EV_ABS, ABS_MT_POSITION_Y, 50),
        ];
        let drag_in = [
            RawEvent::new(EV_ABS, ABS_MT_SLOT, 0),
            RawEvent::new(EV_ABS, ABS_MT_POSITION_X, 150),
            RawEvent::new(EV_ABS, ABS_MT_POSITION_Y, 150),
        ];

        assert!(!pt.process_frame(&start, 1.0).is_empty());
        let pt_drag = pt.process_frame(&drag_in, 1.1);
        assert!(!pt_drag.contains(&RawEvent::new(EV_ABS, ABS_MT_TRACKING_ID, -1)));

        assert!(!strict.process_frame(&start, 1.0).is_empty());
        let st_drag = strict.process_frame(&drag_in, 1.1);
        assert!(st_drag.contains(&RawEvent::new(EV_ABS, ABS_MT_TRACKING_ID, -1)));
        assert!(st_drag.contains(&RawEvent::new(EV_KEY, BTN_TOUCH, 0)));
    }

    #[test]
    fn st_blocks_and_passes() {
        let zones = vec![Zone::rect(0, 0, 100, 100, "corner")];
        let mut f = TouchFilterST::new(zones, false);
        let blocked = [
            RawEvent::new(EV_ABS, ABS_X, 50),
            RawEvent::new(EV_ABS, ABS_Y, 50),
            RawEvent::new(EV_KEY, BTN_TOUCH, 1),
        ];
        assert!(f.process_frame(&blocked, 1.0).is_empty());
        assert_eq!(f.blocked_count, 1);

        let passed = [
            RawEvent::new(EV_ABS, ABS_X, 300),
            RawEvent::new(EV_ABS, ABS_Y, 300),
            RawEvent::new(EV_KEY, BTN_TOUCH, 1),
        ];
        let out = f.process_frame(&passed, 1.1);
        assert!(out.contains(&RawEvent::new(EV_KEY, BTN_TOUCH, 1)));
        assert_eq!(f.passed_count, 1);
    }
}
