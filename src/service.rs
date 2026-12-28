//! systemd unit management, journalctl log reader, signal delivery,
//! and lightweight `/proc` RSS/CPU sampler (modeled on `netusage/src/service.rs`).

use std::fs;
use std::path::Path;
use std::process::Command;
use std::time::Instant;

pub const UNIT_NAME: &str = "touchscreen-deadzone.service";
pub const UNIT_PATH: &str = "/etc/systemd/system/touchscreen-deadzone.service";

#[derive(Debug, Clone)]
pub struct ServiceStatus {
    pub unit: String,
    #[allow(dead_code)]
    pub installed: bool,
    pub active: String,
    pub enabled: String,
    pub pid: Option<u32>,
    pub since: Option<String>,
}

impl Default for ServiceStatus {
    fn default() -> Self {
        Self {
            unit: UNIT_NAME.to_string(),
            installed: false,
            active: "unknown".to_string(),
            enabled: "unknown".to_string(),
            pid: None,
            since: None,
        }
    }
}

fn run_systemctl(args: &[&str]) -> (i32, String, String) {
    match Command::new("systemctl").args(args).output() {
        Ok(out) => (
            out.status.code().unwrap_or(1),
            String::from_utf8_lossy(&out.stdout).trim().to_string(),
            String::from_utf8_lossy(&out.stderr).trim().to_string(),
        ),
        Err(e) => (1, String::new(), e.to_string()),
    }
}

pub fn get_service_status() -> ServiceStatus {
    let mut info = ServiceStatus {
        installed: Path::new(UNIT_PATH).exists(),
        ..Default::default()
    };
    let (rc, out, _) = run_systemctl(&[
        "show",
        UNIT_NAME,
        "--property=ActiveState,UnitFileState,MainPID,ActiveEnterTimestamp",
    ]);
    if rc == 0 {
        for line in out.lines() {
            if let Some((k, v)) = line.split_once('=') {
                match k {
                    "ActiveState" if !v.is_empty() => info.active = v.to_string(),
                    "UnitFileState" if !v.is_empty() => info.enabled = v.to_string(),
                    "MainPID" => {
                        if let Ok(p) = v.parse::<u32>() {
                            if p > 0 {
                                info.pid = Some(p);
                            }
                        }
                    }
                    "ActiveEnterTimestamp" if !v.is_empty() => info.since = Some(v.to_string()),
                    _ => {}
                }
            }
        }
    }
    info
}

pub fn control_service(action: &str) -> (bool, String) {
    if !matches!(action, "start" | "stop" | "restart" | "enable" | "disable") {
        return (false, format!("Unsupported action: {action}"));
    }
    let euid = unsafe { libc::geteuid() };
    let mut cmd = if euid != 0 {
        let mut c = Command::new("sudo");
        c.arg("systemctl");
        c
    } else {
        Command::new("systemctl")
    };
    cmd.args([action, UNIT_NAME]);

    match cmd.output() {
        Ok(out) if out.status.success() => (true, format!("Service {action} OK ({UNIT_NAME})")),
        Ok(out) => {
            let err = String::from_utf8_lossy(&out.stderr).trim().to_string();
            let stdout = String::from_utf8_lossy(&out.stdout).trim().to_string();
            let msg = if !err.is_empty() {
                err
            } else if !stdout.is_empty() {
                stdout
            } else {
                format!("Failed to {action} {UNIT_NAME}")
            };
            (false, msg)
        }
        Err(e) => (false, e.to_string()),
    }
}

pub fn signal_service(sig: &str) -> (bool, String) {
    let euid = unsafe { libc::geteuid() };
    let mut cmd = if euid != 0 {
        let mut c = Command::new("sudo");
        c.arg("systemctl");
        c
    } else {
        Command::new("systemctl")
    };
    cmd.args(["kill", "-s", sig, UNIT_NAME]);
    match cmd.output() {
        Ok(out) if out.status.success() => (true, format!("Sent {sig} to {UNIT_NAME}")),
        Ok(out) => (
            false,
            String::from_utf8_lossy(&out.stderr).trim().to_string(),
        ),
        Err(e) => (false, e.to_string()),
    }
}

pub fn reload_or_restart_service() -> (bool, String) {
    let st = get_service_status();
    if st.active != "active" {
        return (true, "Service is not running; config saved.".into());
    }
    let (ok, msg) = signal_service("SIGHUP");
    if ok {
        (true, "Hot-reloaded running service (SIGHUP).".into())
    } else {
        let (rok, rmsg) = control_service("restart");
        if rok {
            (true, rmsg)
        } else {
            (false, format!("{msg}; restart failed: {rmsg}"))
        }
    }
}

pub fn generate_systemd_unit(config_path: &str) -> String {
    let exe = std::env::current_exe()
        .ok()
        .and_then(|p| p.to_str().map(String::from))
        .unwrap_or_else(|| "/usr/local/bin/tdf".to_string());
    format!(
        "[Unit]\n\
         Description=Touchscreen Deadzone Filter & Ghost Touch Ignorer\n\
         After=systemd-modules-load.service local-fs.target\n\
         Wants=systemd-modules-load.service\n\
         \n\
         [Service]\n\
         Type=simple\n\
         ExecStart={exe} --run --config {config_path}\n\
         Restart=always\n\
         RestartSec=3\n\
         KillMode=process\n\
         \n\
         [Install]\n\
         WantedBy=multi-user.target\n"
    )
}

pub fn install_service(config_path: &str) -> (bool, String) {
    let unit = generate_systemd_unit(config_path);
    if let Err(e) = fs::write(UNIT_PATH, unit) {
        return (false, format!("Failed to write {UNIT_PATH} (run with sudo): {e}"));
    }
    let _ = run_systemctl(&["daemon-reload"]);
    let (ok_en, msg_en) = control_service("enable");
    let (ok_re, msg_re) = control_service("restart");
    if ok_en && ok_re {
        (true, format!("Installed & started {UNIT_NAME}"))
    } else {
        (false, format!("{msg_en}; {msg_re}"))
    }
}

pub fn uninstall_service() -> (bool, String) {
    let _ = control_service("stop");
    let _ = control_service("disable");
    if Path::new(UNIT_PATH).exists() {
        if let Err(e) = fs::remove_file(UNIT_PATH) {
            return (false, format!("Failed to remove {UNIT_PATH}: {e}"));
        }
    }
    let _ = run_systemctl(&["daemon-reload"]);
    (true, format!("Uninstalled {UNIT_NAME}"))
}

pub fn get_service_logs(lines: usize) -> Vec<String> {
    match Command::new("journalctl")
        .args([
            "-u",
            UNIT_NAME,
            "-n",
            &lines.max(10).to_string(),
            "--no-pager",
            "-o",
            "short",
        ])
        .output()
    {
        Ok(out) => {
            if !out.status.success() {
                let err = String::from_utf8_lossy(&out.stderr).trim().to_string();
                return vec![if err.is_empty() {
                    "No logs available yet.".to_string()
                } else {
                    err
                }];
            }
            let out_lines: Vec<String> = String::from_utf8_lossy(&out.stdout)
                .lines()
                .filter(|l| !l.trim().is_empty())
                .map(|l| l.to_string())
                .collect();
            if out_lines.is_empty() {
                vec!["No journal entries yet.".to_string()]
            } else {
                out_lines
            }
        }
        Err(e) => vec![format!("Error reading logs: {e}")],
    }
}

#[derive(Debug, Clone, Default)]
pub struct DaemonProcStats {
    pub rss_mb: Option<f64>,
    pub cpu_pct: Option<f64>,
}

pub struct ProcResourceSampler {
    last_cpu_ticks: Option<u64>,
    last_wall: Option<Instant>,
    clk_tck: f64,
}

impl Default for ProcResourceSampler {
    fn default() -> Self {
        let tck = unsafe { libc::sysconf(libc::_SC_CLK_TCK) };
        Self {
            last_cpu_ticks: None,
            last_wall: None,
            clk_tck: if tck > 0 { tck as f64 } else { 100.0 },
        }
    }
}

impl ProcResourceSampler {
    pub fn sample(&mut self, pid: Option<u32>) -> DaemonProcStats {
        let Some(pid) = pid.filter(|&p| p > 0) else {
            self.last_cpu_ticks = None;
            self.last_wall = None;
            return DaemonProcStats::default();
        };
        let stat_path = format!("/proc/{pid}/stat");
        if !Path::new(&stat_path).exists() {
            self.last_cpu_ticks = None;
            self.last_wall = None;
            return DaemonProcStats::default();
        }

        let mut rss_mb = None;
        if let Ok(status) = fs::read_to_string(format!("/proc/{pid}/status")) {
            for line in status.lines() {
                if let Some(rest) = line.strip_prefix("VmRSS:") {
                    if let Some(kb) = rest.split_whitespace().next().and_then(|s| s.parse::<f64>().ok()) {
                        rss_mb = Some((kb / 1024.0 * 10.0).round() / 10.0);
                    }
                    break;
                }
            }
        }

        let mut cpu_pct = None;
        if let Ok(stat) = fs::read_to_string(&stat_path) {
            if let Some((_, after_comm)) = stat.rsplit_once(')') {
                let fields: Vec<&str> = after_comm.split_whitespace().collect();
                if fields.len() > 12 {
                    if let (Ok(utime), Ok(stime)) =
                        (fields[11].parse::<u64>(), fields[12].parse::<u64>())
                    {
                        let total = utime + stime;
                        let now = Instant::now();
                        if let (Some(prev_ticks), Some(prev_wall)) =
                            (self.last_cpu_ticks, self.last_wall)
                        {
                            let dt = now.duration_since(prev_wall).as_secs_f64().max(0.05);
                            let d_ticks = total.saturating_sub(prev_ticks) as f64;
                            let pct = ((d_ticks / self.clk_tck) / dt) * 100.0;
                            cpu_pct = Some((pct * 10.0).round() / 10.0);
                        }
                        self.last_cpu_ticks = Some(total);
                        self.last_wall = Some(now);
                    }
                }
            }
        }

        DaemonProcStats { rss_mb, cpu_pct }
    }
}
