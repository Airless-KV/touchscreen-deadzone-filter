"""Systemd service lifecycle, journalctl log inspection, and config persistence helpers."""

import math
import os
import re
import shlex
import struct
import subprocess
import sys
import time
from datetime import datetime, timezone

from touchfilter_app.core import (
    DEFAULT_CONFIG_PATH,
    SERVICE_PATH,
    STYLE,
    extract_existing_service_zones,
    find_duplicate_zone,
    is_zone_subsumed,
    load_config,
    load_profile,
    resolve_panel_dimensions_mm,
    resolve_stable_device_name,
    save_config,
)

DEFAULT_SCRIPT_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "touch_deadzone_filter.py"))
_JOURNAL_SHORT_RE = re.compile(
    r"^(?:[A-Z][a-z]{2}\s+\d{1,2}\s+(\d{2}:\d{2}:\d{2})|\d{4}-\d{2}-\d{2}[T ](\d{2}:\d{2}:\d{2})\S*)\s+\S+\s+([^\s:\[]+)(?:\[\d+\])?:\s*(.*)$"
)


def run_cmd(cmd, check=False, capture=False):
    """Runs a system command safely via subprocess without shell interpolation."""
    return subprocess.run(cmd, check=check, capture_output=capture, text=True)


def format_uptime_duration(seconds):
    """Formats elapsed seconds into compact duration like `2h 14m 08s` or `1d 02h 03m 04s`."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours:02d}h {mins:02d}m {secs:02d}s"
    if hours > 0:
        return f"{hours}h {mins:02d}m {secs:02d}s"
    if mins > 0:
        return f"{mins}m {secs:02d}s"
    return f"{secs}s"


def _parse_systemd_timestamp(since_str):
    """Best-effort parser for systemd `ActiveEnterTimestamp` strings into epoch seconds."""
    if not since_str:
        return None
    txt = since_str.strip()
    if not txt or txt.lower() in ("n/a", "0"):
        return None

    # Normalize numeric timezone suffixes like "+08" or "+08:00" -> "+0800"
    m_tz = re.match(r"^(.*\d{2}:\d{2}:\d{2})\s+([+-]\d{2})(?::?(\d{2}))?$", txt)
    if m_tz:
        base = m_tz.group(1)
        hh = m_tz.group(2)
        mm = m_tz.group(3) or "00"
        norm = f"{base} {hh}{mm}"
        for fmt in ("%a %Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S %z"):
            try:
                return datetime.strptime(norm, fmt).timestamp()
            except ValueError:
                pass

    for fmt in (
        "%a %Y-%m-%d %H:%M:%S %Z",
        "%Y-%m-%d %H:%M:%S %Z",
        "%a %Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
    ):
        try:
            dt = datetime.strptime(txt, fmt)
            if fmt.endswith("%Z") and txt.endswith(("UTC", "GMT")):
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass

    # Fallback: strip trailing timezone word and parse as local time
    parts = txt.rsplit(" ", 1)
    if len(parts) == 2:
        for fmt in ("%a %Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(parts[0], fmt).timestamp()
            except ValueError:
                pass
    return None


def compute_service_uptime(since_str, active_state, now_ts=None, monotonic_usec=None, now_monotonic=None):
    """
    Computes human-readable uptime (`2h 14m 08s` or `stopped`) from systemd properties.
    Prefers `ActiveEnterTimestampMonotonic` when available, falling back to `ActiveEnterTimestamp`.
    """
    if active_state != "active":
        return "stopped"
    if monotonic_usec is not None and monotonic_usec > 0:
        cur_mono = time.monotonic() if now_monotonic is None else float(now_monotonic)
        elapsed = cur_mono - (float(monotonic_usec) / 1_000_000.0)
        if elapsed >= 0:
            return format_uptime_duration(elapsed)
    start_ts = _parse_systemd_timestamp(since_str)
    if start_ts is not None:
        cur = time.time() if now_ts is None else float(now_ts)
        return format_uptime_duration(max(0.0, cur - start_ts))
    return "active"


_DECORATIVE_LOG_RE = re.compile(r"^[=\-_*~]{3,}$")


def is_decorative_log_line(text):
    """Returns True if `text` is empty or purely decorative separator characters (e.g. '=====')."""
    s = (text or "").strip()
    return not s or bool(_DECORATIVE_LOG_RE.fullmatch(s))


def format_journal_log_line(raw_line):
    """
    Compacts a `journalctl -o short` line by stripping hostname, PID, and redundant service
    prefixes into `[HH:MM:SS] [daemon] <message>` or `[HH:MM:SS] [systemd] <message>`.
    Returns `""` for empty or purely decorative separator lines.
    """
    line = (raw_line or "").strip()
    if is_decorative_log_line(line):
        return ""
    m = _JOURNAL_SHORT_RE.match(line)
    if not m:
        return line
    hhmmss = m.group(1) or m.group(2)
    proc = (m.group(3) or "").lower()
    msg = (m.group(4) or "").strip()
    if msg.startswith("touchscreen-deadzone.service:"):
        msg = msg[len("touchscreen-deadzone.service:"):].strip()
    if is_decorative_log_line(msg):
        return ""
    tag = "[systemd]" if proc == "systemd" else "[daemon]"
    return f"[{hhmmss}] {tag} {msg}".rstrip()


def get_service_status():
    """Returns dict describing systemd service installation, active, enabled, PID, start time, and uptime."""
    installed = os.path.exists(SERVICE_PATH)
    active = "unknown"
    enabled = "unknown"
    pid = None
    since = None
    mono_usec = None
    try:
        res_act = run_cmd(["systemctl", "is-active", "touchscreen-deadzone.service"], capture=True)
        active = (res_act.stdout or res_act.stderr or "inactive").strip() or "inactive"
        res_en = run_cmd(["systemctl", "is-enabled", "touchscreen-deadzone.service"], capture=True)
        enabled = (res_en.stdout or res_en.stderr or "disabled").strip() or "disabled"
        if active == "active":
            res_show = run_cmd(
                [
                    "systemctl", "show", "touchscreen-deadzone.service",
                    "-p", "MainPID",
                    "-p", "ActiveEnterTimestamp",
                    "-p", "ActiveEnterTimestampMonotonic",
                ],
                capture=True,
            )
            for ln in (res_show.stdout or "").splitlines():
                if ln.startswith("MainPID="):
                    val = ln.split("=", 1)[1].strip()
                    if val.isdigit() and int(val) > 0:
                        pid = int(val)
                elif ln.startswith("ActiveEnterTimestamp="):
                    val = ln.split("=", 1)[1].strip()
                    if val:
                        since = val
                elif ln.startswith("ActiveEnterTimestampMonotonic="):
                    val = ln.split("=", 1)[1].strip()
                    if val.isdigit() and int(val) > 0:
                        mono_usec = int(val)
    except FileNotFoundError:
        active = "systemctl-unavailable"
        enabled = "systemctl-unavailable"
    uptime = compute_service_uptime(since, active, monotonic_usec=mono_usec)
    return {
        "installed": installed,
        "active": active,
        "enabled": enabled,
        "pid": pid,
        "since": since,
        "uptime": uptime,
    }


def get_service_logs(lines=10, compact=True):
    """Fetches recent log lines for touchscreen-deadzone.service via journalctl."""
    try:
        res = run_cmd(
            ["journalctl", "-u", "touchscreen-deadzone.service", "-n", str(lines), "--no-pager", "-o", "short"],
            capture=True,
        )
        raw = (res.stdout or "").strip()
        if not raw:
            return ["(no journal logs yet)"]
        raw_lines = raw.splitlines()
        if compact:
            cleaned = [format_journal_log_line(ln) for ln in raw_lines]
            return [ln for ln in cleaned if ln] or ["(no journal logs yet)"]
        return [ln for ln in raw_lines if not is_decorative_log_line(ln)] or ["(no journal logs yet)"]
    except Exception as e:
        return [f"(could not read journalctl: {e})"]


def _resolve_python_executable(python_executable=None):
    """Returns the active Python interpreter path without dereferencing venv symlinks."""
    exe = python_executable or sys.executable or "/usr/bin/python3"
    return os.path.abspath(exe)


def _format_systemd_unit(exec_cmd):
    """Formats the `touchscreen-deadzone.service` systemd unit file contents."""
    return f"""[Unit]
Description=Touchscreen Deadzone Filter & Ghost Touch Ignorer
After=systemd-modules-load.service local-fs.target
Wants=systemd-modules-load.service

[Service]
Type=simple
ExecStart={exec_cmd}
Restart=always
RestartSec=3
KillMode=process

[Install]
WantedBy=multi-user.target
"""


def ensure_service_uses_config(config_path, script_path=None, python_executable=None):
    """Updates systemd service to use --config and restarts it."""
    target_script = os.path.abspath(script_path or DEFAULT_SCRIPT_PATH)
    py_exe = _resolve_python_executable(python_executable)
    exec_line = f"{shlex.quote(py_exe)} {shlex.quote(target_script)} --config {shlex.quote(config_path)}"
    content = _format_systemd_unit(exec_line)
    with open(SERVICE_PATH, "w") as f:
        f.write(content)
    run_cmd(["systemctl", "daemon-reload"])
    run_cmd(["systemctl", "enable", "--now", "touchscreen-deadzone.service"])
    run_cmd(["systemctl", "restart", "touchscreen-deadzone.service"])


def control_service(action):
    """Runs `systemctl <action> touchscreen-deadzone.service` and returns (ok, message)."""
    if os.geteuid() != 0:
        return False, "Root privileges required (run with sudo)."
    if action not in ("start", "stop", "restart", "enable", "disable"):
        return False, f"Unsupported action: {action}"
    res = run_cmd(["systemctl", action, "touchscreen-deadzone.service"], capture=True)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        return False, f"systemctl {action} failed: {detail}"
    return True, f"Service {action} succeeded."


def signal_service(sig_name="HUP"):
    """Sends a POSIX signal (e.g. HUP for reload, USR1 for bypass toggle) to the running service."""
    if os.geteuid() != 0:
        return False, "Root privileges required (run with sudo)."
    res = run_cmd(["systemctl", "kill", "-s", sig_name, "touchscreen-deadzone.service"], capture=True)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        return False, f"systemctl kill -s {sig_name} failed: {detail}"
    return True, f"Sent SIG{sig_name} to touchscreen-deadzone.service."


def reload_or_restart_service(config_path):
    """Hot-reloads running --config service via SIGHUP if active, otherwise updates & restarts."""
    svc = get_service_status()
    if svc["active"] == "active" and os.path.exists(SERVICE_PATH):
        try:
            with open(SERVICE_PATH, "r") as f:
                if "--config" in f.read():
                    ok, _ = signal_service("HUP")
                    if ok:
                        return "reloaded"
        except Exception:
            pass
    ensure_service_uses_config(config_path)
    return "restarted"


def generate_systemd_service(cmd_args, script_path=None, python_executable=None):
    """Generates a systemd service unit string."""
    target_script = os.path.abspath(script_path or DEFAULT_SCRIPT_PATH)
    py_exe = _resolve_python_executable(python_executable)
    strip_flags = {
        '--install-service', '--uninstall-service', '--print-service',
        '--no-color', '--yes', '-y', '--save', '--replace', '--menu', '--tui', '--run',
    }
    filtered_args = [a for a in cmd_args if a not in strip_flags]
    if not any(a == '--config' or a.startswith('--config=') for a in filtered_args):
        if os.path.exists(DEFAULT_CONFIG_PATH) and not filtered_args:
            filtered_args = ['--config', DEFAULT_CONFIG_PATH]
    joined_args = (" " + shlex.join(filtered_args)) if filtered_args else ""
    exec_cmd = f"{shlex.quote(py_exe)} {shlex.quote(target_script)}{joined_args}"

    return _format_systemd_unit(exec_cmd)


def install_service(cmd_args, script_path=None):
    """Installs and enables the systemd service."""
    if os.geteuid() != 0:
        print(STYLE.err("Error: Installing systemd service requires root privileges. Please run with sudo."), file=sys.stderr)
        sys.exit(1)

    service_content = generate_systemd_service(cmd_args, script_path=script_path)
    with open(SERVICE_PATH, "w") as f:
        f.write(service_content)

    run_cmd(["systemctl", "daemon-reload"])
    res = run_cmd(["systemctl", "enable", "--now", "touchscreen-deadzone.service"])
    if res.returncode != 0:
        print(STYLE.warn(f"[!] systemctl enable --now exited with code {res.returncode}"))
    else:
        print(STYLE.ok(f"[✓] Installed and started service at {SERVICE_PATH}"))
    print(STYLE.bold("[*] Status:"))
    run_cmd(["systemctl", "status", "touchscreen-deadzone.service", "--no-pager"])


def uninstall_service():
    """Stops and removes the systemd service."""
    if os.geteuid() != 0:
        print(STYLE.err("Error: Uninstalling systemd service requires root privileges. Please run with sudo."), file=sys.stderr)
        sys.exit(1)

    run_cmd(["systemctl", "stop", "touchscreen-deadzone.service"])
    run_cmd(["systemctl", "disable", "touchscreen-deadzone.service"])
    if os.path.exists(SERVICE_PATH):
        os.remove(SERVICE_PATH)
    run_cmd(["systemctl", "daemon-reload"])
    print(STYLE.ok("[✓] Service successfully uninstalled."))


def should_restart_service(config_path):
    """Only restart systemd service when modifying the default system config as root."""
    is_default = os.path.abspath(config_path) == os.path.abspath(DEFAULT_CONFIG_PATH)
    return is_default and os.path.exists(SERVICE_PATH) and os.geteuid() == 0


def load_zones_and_source(config_path):
    """Loads saved zones from JSON config or falls back to legacy systemd ExecStart."""
    cfg = load_config(config_path)
    if cfg is None:
        svc_dev, svc_zones = extract_existing_service_zones()
        return {"device": svc_dev, "strict_deadzone": False, "bounds": None, "zones": svc_zones}, SERVICE_PATH
    return cfg, config_path


def save_zones_to_config(config_path, new_zones, fallback_device_name, replace=False, strict_deadzone=None, bounds=None):
    """
    Merges `new_zones` into `config_path` (preserving existing device, bounds & strict_deadzone),
    skips near-duplicate zones, and restarts systemd service if updating system config.
    Returns (total_zones, added_count, skipped_dups).
    """
    cfg = load_config(config_path)
    if cfg is None:
        if os.path.abspath(config_path) == os.path.abspath(DEFAULT_CONFIG_PATH):
            svc_dev, svc_zones = extract_existing_service_zones()
        else:
            svc_dev, svc_zones = None, []
        existing_zones = [] if replace else svc_zones
        dev_name = resolve_stable_device_name(svc_dev) or fallback_device_name
        effective_strict = bool(strict_deadzone) if strict_deadzone is not None else False
        effective_bounds = bounds
    else:
        existing_zones = [] if replace else list(cfg["zones"])
        dev_name = resolve_stable_device_name(cfg.get("device")) or fallback_device_name
        effective_strict = cfg.get("strict_deadzone", False) if strict_deadzone is None else bool(strict_deadzone)
        effective_bounds = bounds or cfg.get("bounds")

    added = 0
    skipped = 0
    for z in new_zones:
        is_dup = (find_duplicate_zone(z, existing_zones) is not None)
        is_cov = any(is_zone_subsumed(z, ez) for ez in existing_zones)
        if not replace and (is_dup or is_cov):
            skipped += 1
        else:
            existing_zones.append(z)
            added += 1

    save_config(config_path, dev_name, existing_zones, strict_deadzone=effective_strict, bounds=effective_bounds)
    if should_restart_service(config_path):
        reload_or_restart_service(config_path)
    return len(existing_zones), added, skipped


def load_profile_into_config(config_path, profile_name):
    """Applies a named profile preset to `config_path` and hot-reloads service if active."""
    prof = load_profile(config_path, profile_name)
    cur = load_config(config_path)
    dev_name = prof.get("device") or (cur.get("device") if cur else None)
    bounds = prof.get("bounds") or (cur.get("bounds") if cur else None)
    save_config(
        config_path,
        dev_name,
        prof["zones"],
        strict_deadzone=prof.get("strict_deadzone", False),
        bounds=bounds,
    )
    if should_restart_service(config_path):
        reload_or_restart_service(config_path)
    return len(prof["zones"])


_EDID_HEADER = b"\x00\xff\xff\xff\xff\xff\xff\x00"
_DRM_CONNECTOR_RE = re.compile(r"^card\d+-(.+)$")
_MODE_LINE_RE = re.compile(r"^\s*(\d+)x(\d+)")


def parse_edid_dtd(edid_bytes):
    """
    Parses a binary EDID blob (>=128 bytes) and its first Detailed Timing Descriptor
    at `edid[54:72]`, returning `{'h_active', 'v_active', 'refresh_hz', 'w_mm', 'h_mm'}`
    or `None` if the EDID header/length is invalid.
    """
    if not edid_bytes or len(edid_bytes) < 128 or edid_bytes[:8] != _EDID_HEADER:
        return None
    dtd = edid_bytes[54:72]
    pixel_clock_10khz = struct.unpack_from("<H", dtd, 0)[0]
    h_active = None
    v_active = None
    refresh_hz = None
    w_mm = 0
    h_mm = 0

    if pixel_clock_10khz != 0:
        ha = dtd[2] | ((dtd[4] & 0xF0) << 4)
        hb = dtd[3] | ((dtd[4] & 0x0F) << 8)
        va = dtd[5] | ((dtd[7] & 0xF0) << 4)
        vb = dtd[6] | ((dtd[7] & 0x0F) << 8)
        if ha > 0 and va > 0:
            h_active = ha
            v_active = va
            total_px = (ha + hb) * (va + vb)
            if total_px > 0:
                refresh_hz = round((pixel_clock_10khz * 10000.0) / total_px, 2)
        w_mm = dtd[12] | ((dtd[14] & 0xF0) << 4)
        h_mm = dtd[13] | ((dtd[14] & 0x0F) << 8)

    if w_mm == 0 or h_mm == 0:
        w_mm = edid_bytes[21] * 10
        h_mm = edid_bytes[22] * 10

    return {
        "h_active": h_active,
        "v_active": v_active,
        "refresh_hz": refresh_hz,
        "w_mm": w_mm if w_mm > 0 else None,
        "h_mm": h_mm if h_mm > 0 else None,
    }


def _parse_drm_modes_file(modes_path):
    """Parses the first `WxH` resolution from a DRM connector's `modes` file."""
    try:
        with open(modes_path, "r") as f:
            for line in f:
                m = _MODE_LINE_RE.match(line)
                if m:
                    w, h = int(m.group(1)), int(m.group(2))
                    if w > 0 and h > 0:
                        return w, h
    except OSError:
        pass
    return None


def probe_drm_display(drm_root="/sys/class/drm", digitizer_mm=None):
    """
    Probes `/sys/class/drm/card*-*` for the primary connected panel (prioritizing
    `eDP-*`, `LVDS-*`, `DSI-*`) and parses EDID DTD timing + physical size, falling
    back to `modes` resolution and digitizer `AbsInfo.resolution` dimensions.
    """
    candidates = []
    if os.path.isdir(drm_root):
        try:
            entries = sorted(os.listdir(drm_root))
        except OSError:
            entries = []
        for entry in entries:
            m = _DRM_CONNECTOR_RE.match(entry)
            if not m:
                continue
            conn = m.group(1)
            conn_dir = os.path.join(drm_root, entry)
            try:
                with open(os.path.join(conn_dir, "status"), "r") as f:
                    if f.read().strip().lower() != "connected":
                        continue
            except OSError:
                continue
            prio = 0 if conn.startswith(("eDP-", "LVDS-", "DSI-")) else 1
            candidates.append((prio, conn, conn_dir))
        candidates.sort(key=lambda item: (item[0], item[1]))

    for _, conn, conn_dir in candidates:
        h_active = None
        v_active = None
        refresh_hz = None
        edid_mm = None

        edid_path = os.path.join(conn_dir, "edid")
        try:
            with open(edid_path, "rb") as f:
                parsed = parse_edid_dtd(f.read())
            if parsed:
                h_active = parsed["h_active"]
                v_active = parsed["v_active"]
                refresh_hz = parsed["refresh_hz"]
                if parsed["w_mm"] and parsed["h_mm"]:
                    edid_mm = (parsed["w_mm"], parsed["h_mm"])
        except OSError:
            pass

        if h_active is None or v_active is None:
            mode_res = _parse_drm_modes_file(os.path.join(conn_dir, "modes"))
            if mode_res:
                h_active, v_active = mode_res

        mm_dims = resolve_panel_dimensions_mm(edid_mm=edid_mm, digitizer_mm=digitizer_mm)
        w_mm, h_mm = mm_dims if mm_dims else (None, None)
        diag_in = round(math.hypot(w_mm, h_mm) / 25.4, 1) if (w_mm and h_mm) else None
        if h_active and v_active:
            return {
                "connector": conn,
                "h_active": h_active,
                "v_active": v_active,
                "refresh_hz": refresh_hz,
                "w_mm": w_mm,
                "h_mm": h_mm,
                "diag_in": diag_in,
                "aspect_ratio": format_aspect_ratio(h_active, v_active),
            }

    mm_dims = resolve_panel_dimensions_mm(edid_mm=None, digitizer_mm=digitizer_mm)
    if mm_dims:
        w_mm, h_mm = mm_dims
        return {
            "connector": None,
            "h_active": None,
            "v_active": None,
            "refresh_hz": None,
            "w_mm": w_mm,
            "h_mm": h_mm,
            "diag_in": round(math.hypot(w_mm, h_mm) / 25.4, 1),
            "aspect_ratio": format_aspect_ratio(w_mm, h_mm),
        }
    return None


_STANDARD_ASPECT_RATIOS = (
    (16, 9),
    (16, 10),
    (3, 2),
    (4, 3),
    (5, 4),
    (21, 9),
    (32, 9),
    (1, 1),
    (9, 16),
    (10, 16),
    (2, 3),
    (3, 4),
)


def format_aspect_ratio(width, height):
    """Formats width/height into a readable aspect ratio like `16:9`, `16:10`, or `3:2`."""
    if not width or not height or width <= 0 or height <= 0:
        return None
    ratio = float(width) / float(height)
    best = None
    best_err = 0.03
    for rw, rh in _STANDARD_ASPECT_RATIOS:
        err = abs(ratio - (rw / rh)) / (rw / rh)
        if err <= best_err:
            best_err = err
            best = f"{rw}:{rh}"
    if best:
        return best
    if float(width).is_integer() and float(height).is_integer():
        g = math.gcd(int(width), int(height))
        sw, sh = int(width) // g, int(height) // g
        if sw <= 25 and sh <= 25:
            return f"{sw}:{sh}"
    return f"{ratio:.2f}:1"


def format_display_specs(display_info):
    """Formats probed display specs concisely, e.g. `1920x1080@60Hz (eDP-1) | 14.0\" (16:9)`."""
    if not display_info:
        return "Unavailable"
    ha = display_info.get("h_active")
    va = display_info.get("v_active")
    hz = display_info.get("refresh_hz")
    conn = display_info.get("connector")
    diag = display_info.get("diag_in")
    aspect = display_info.get("aspect_ratio")
    if not aspect:
        if ha and va:
            aspect = format_aspect_ratio(ha, va)
        elif display_info.get("w_mm") and display_info.get("h_mm"):
            aspect = format_aspect_ratio(display_info["w_mm"], display_info["h_mm"])
    parts = []
    if ha and va:
        res_str = f"{int(ha)}x{int(va)}"
        if hz:
            res_str += f"@{int(round(hz))}Hz"
        if conn:
            res_str += f" ({conn})"
        parts.append(res_str)
    if diag or aspect:
        tail = f'{diag:.1f}"' if diag else ""
        if aspect:
            tail = f"{tail} ({aspect})" if tail else aspect
        parts.append(tail)
    return " | ".join(parts) if parts else "Unavailable"


def read_proc_rss_mb(pid, proc_root="/proc"):
    """Reads `VmRSS` from `/proc/<pid>/status` and returns resident memory in MB, or `None`."""
    if not pid or int(pid) <= 0:
        return None
    status_path = os.path.join(proc_root, str(int(pid)), "status")
    try:
        with open(status_path, "r") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        return round(int(parts[1]) / 1024.0, 1)
    except OSError:
        pass
    return None


def read_proc_cpu_ticks(pid, proc_root="/proc"):
    """Reads `(utime + stime)` clock ticks from `/proc/<pid>/stat`, or `None`."""
    if not pid or int(pid) <= 0:
        return None
    stat_path = os.path.join(proc_root, str(int(pid)), "stat")
    try:
        with open(stat_path, "r") as f:
            raw = f.read().strip()
        rparen = raw.rfind(")")
        if rparen == -1:
            return None
        rest = raw[rparen + 1:].split()
        if len(rest) <= 12:
            return None
        return int(rest[11]) + int(rest[12])
    except (OSError, ValueError):
        return None


class ProcResourceSampler:
    """Lightweight `/proc/<pid>` sampler computing RSS (MB) and CPU% delta between refresh ticks."""

    def __init__(self, proc_root="/proc", clk_tck=None):
        self.proc_root = proc_root
        if clk_tck is None:
            try:
                clk_tck = os.sysconf("SC_CLK_TCK")
            except (AttributeError, ValueError, OSError):
                clk_tck = 100
        self.clk_tck = max(1, int(clk_tck))
        self._prev_pid = None
        self._prev_ticks = None
        self._prev_wall = None
        self._last_cpu_pct = None

    def sample(self, pid, now=None):
        """Samples `{'rss_mb', 'cpu_pct'}` for `pid`, failing gracefully if process is absent."""
        if not pid or int(pid) <= 0:
            self._prev_pid = None
            self._prev_ticks = None
            self._prev_wall = None
            self._last_cpu_pct = None
            return {"rss_mb": None, "cpu_pct": None}

        pid = int(pid)
        ts = time.monotonic() if now is None else float(now)
        rss_mb = read_proc_rss_mb(pid, self.proc_root)
        ticks = read_proc_cpu_ticks(pid, self.proc_root)

        if ticks is None:
            self._prev_pid = None
            self._prev_ticks = None
            self._prev_wall = None
            self._last_cpu_pct = None
        elif self._prev_pid != pid or self._prev_ticks is None or self._prev_wall is None:
            self._prev_pid = pid
            self._prev_ticks = ticks
            self._prev_wall = ts
            self._last_cpu_pct = 0.0
        else:
            dt = ts - self._prev_wall
            if dt >= 0.05:
                dticks = max(0, ticks - self._prev_ticks)
                self._last_cpu_pct = round(((dticks / float(self.clk_tck)) / dt) * 100.0, 1)
                self._prev_ticks = ticks
                self._prev_wall = ts

        return {"rss_mb": rss_mb, "cpu_pct": self._last_cpu_pct}


def format_daemon_telemetry(daemon_stats=None, proc_sample=None):
    """Formats scoped `tdf` daemon metrics like `0.1% CPU | 18.4 MB RSS | 0.08 ms | ~100 Hz poll`."""
    parts = []
    if proc_sample:
        if proc_sample.get("cpu_pct") is not None:
            parts.append(f"{proc_sample['cpu_pct']:.1f}% CPU")
        if proc_sample.get("rss_mb") is not None:
            parts.append(f"{proc_sample['rss_mb']:.1f} MB RSS")
    if daemon_stats and daemon_stats.get("active"):
        if daemon_stats.get("latency_ms") is not None:
            parts.append(f"{float(daemon_stats['latency_ms']):.2f} ms")
        poll_hz = daemon_stats.get("poll_hz")
        if poll_hz is not None:
            if float(poll_hz) > 0:
                parts.append(f"~{int(round(float(poll_hz)))} Hz poll")
            else:
                parts.append("idle")
    return " | ".join(parts) if parts else "Inactive (service stopped)"
