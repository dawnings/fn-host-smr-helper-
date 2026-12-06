//! systemd 单元同步：`--task reconcile-services` 与 `--task unregister` 的实现。
//!
//! 单元模板与文案取自生产版 0.1.21 的实测输出（逐字节对照过 NAS 上的
//! /etc/systemd/system/smr-manager-{identify,mapping}.service）。
//!
//! reconcile-services 只负责「按配置重建/启用/移除」单元，不启动、不清盘；
//! 启动由 systemd 在开机时完成，这一点与 install_callback 的注释一致。

use super::{data::ConfigFile, Env};
use smr_sys::exec;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

const SYSTEMCTL_TIMEOUT: Duration = Duration::from_secs(60);

/// 由 Rust 后端管理的两个 oneshot 单元。
pub const MANAGED_UNITS: [&str; 2] = ["smr-manager-identify.service", "smr-manager-mapping.service"];

/// 单元名 → 是否在配置里开启。
fn unit_enabled(config: &ConfigFile, unit: &str) -> bool {
    match unit {
        "smr-manager-identify.service" => config.services.identify,
        "smr-manager-mapping.service" => config.services.mapping,
        _ => false,
    }
}

/// smr-manager 可执行文件路径（写进 ExecStart）。
fn binary_path(env: &Env) -> PathBuf {
    env.root.join("bin").join("smr-manager")
}

/// identify 单元内容（与生产版逐字节一致）。
pub fn identify_unit(env: &Env) -> String {
    format!(
        "[Unit]\n\
         Description=SMR Manager identify\n\
         After=local-fs.target systemd-udev-settle.service\n\
         Before=smr-manager-mapping.service\n\
         [Service]\n\
         Type=oneshot\n\
         RemainAfterExit=yes\n\
         ExecStart={} --root {} --var {} --task identify\n\
         TimeoutStartSec=300\n\
         [Install]\n\
         WantedBy=multi-user.target\n",
        binary_path(env).display(),
        env.root.display(),
        env.var.display()
    )
}

/// mapping 单元内容（与生产版逐字节一致）。
pub fn mapping_unit(env: &Env) -> String {
    format!(
        "[Unit]\n\
         Description=SMR Manager mapping\n\
         After=local-fs.target systemd-udev-settle.service\n\
         After=smr-manager-identify.service\n\
         Before=trim_main.service filestor_service.service\n\
         [Service]\n\
         Type=oneshot\n\
         RemainAfterExit=yes\n\
         ExecStart={} --root {} --var {} --task mapping\n\
         TimeoutStartSec=300\n\
         [Install]\n\
         WantedBy=multi-user.target\n",
        binary_path(env).display(),
        env.root.display(),
        env.var.display()
    )
}

/// 按单元名取模板。
pub fn unit_text(env: &Env, unit: &str) -> Option<String> {
    match unit {
        "smr-manager-identify.service" => Some(identify_unit(env)),
        "smr-manager-mapping.service" => Some(mapping_unit(env)),
        _ => None,
    }
}

fn unit_path(env: &Env, unit: &str) -> PathBuf {
    env.systemd_dir.join(unit)
}

/// 是否已 enable。查询失败按「未启用」处理，保证 reconcile 幂等。
fn is_enabled(unit: &str) -> bool {
    match exec::output_any("systemctl", &["is-enabled", unit]) {
        Ok(output) => output.code == 0 && output.stdout.trim() == "enabled",
        Err(_) => false,
    }
}

fn daemon_reload() {
    // 失败不致命：单元文件已落盘，下一次 daemon-reload 会生效。
    let _ = exec::run_timeout("systemctl", &["daemon-reload"], SYSTEMCTL_TIMEOUT);
}

fn enable(unit: &str) -> Result<(), String> {
    exec::run_timeout("systemctl", &["enable", unit], SYSTEMCTL_TIMEOUT)
        .map(|_| ())
        .map_err(|error| error.to_string())
}

fn disable(unit: &str) -> Result<(), String> {
    exec::run_timeout("systemctl", &["disable", unit], SYSTEMCTL_TIMEOUT)
        .map(|_| ())
        .map_err(|error| error.to_string())
}

fn write_unit(path: &Path, text: &str) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|error| {
            format!("无法创建目录 {}：{error}", parent.display())
        })?;
    }
    smr_sys::journal::write_atomic(path, text)
        .map_err(|error| format!("写入 {} 失败：{error}", path.display()))?;
    // systemd 要求单元可读；write_atomic 用的是 0600，这里放宽到 0644。
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o644));
    }
    Ok(())
}

fn remove_file(path: &Path) -> Result<(), String> {
    match fs::remove_file(path) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(format!("删除 {} 失败：{error}", path.display())),
    }
}

/// reconcile-services：按 config.services 重建/启用/移除 identify 与 mapping 单元。
///
/// 返回需要打印的输出行；调用方逐行输出（生产版每行一条信息）。
pub fn reconcile_services(env: &Env, config: &ConfigFile) -> Vec<String> {
    let mut lines = Vec::new();
    let mut changed = false;

    for unit in MANAGED_UNITS {
        let enabled = unit_enabled(config, unit);
        let path = unit_path(env, unit);

        if enabled {
            let Some(text) = unit_text(env, unit) else {
                continue;
            };
            let current = fs::read_to_string(&path).ok();
            if current.as_deref() != Some(text.as_str()) {
                match write_unit(&path, &text) {
                    Ok(()) => {
                        lines.push(format!("已同步单元 {unit}"));
                        changed = true;
                        daemon_reload();
                    }
                    Err(error) => lines.push(format!("同步单元 {unit} 失败：{error}")),
                }
            }
            if !is_enabled(unit) {
                match enable(unit) {
                    Ok(()) => {
                        lines.push(format!("已确保 {unit} enabled"));
                        changed = true;
                    }
                    Err(error) => lines.push(format!("启用 {unit} 失败：{error}")),
                }
            }
        } else if path.exists() {
            match disable(unit) {
                Ok(()) => lines.push(format!("已 disable {unit}")),
                Err(error) => lines.push(format!("disable {unit} 失败：{error}")),
            }
            match remove_file(&path) {
                Ok(()) => {
                    lines.push(format!("已删除 {}", path.display()));
                    changed = true;
                }
                Err(error) => lines.push(error),
            }
        }
    }

    if !changed {
        lines.clear();
        lines.push("服务状态与配置一致，无需同步".to_string());
    }
    daemon_reload();
    lines
}

/// unregister：撤销 identify/mapping 单元、归属 drop-in 与 /etc/smr-manager 里的策略文件。
///
/// 生产版会递归删除 /etc/smr-manager（连带 alpm/speed）；本实现只删自己写的
/// controllers，目录非空时保留，避免误删同目录下的其它配置。
pub fn unregister(env: &Env) -> Vec<String> {
    let mut lines = Vec::new();

    for unit in MANAGED_UNITS {
        let path = unit_path(env, unit);
        if path.exists() || is_enabled(unit) {
            match disable(unit) {
                Ok(()) => lines.push(format!("已 disable {unit}")),
                Err(error) => lines.push(format!("disable {unit} 失败：{error}")),
            }
        }
        if path.exists() {
            match remove_file(&path) {
                Ok(()) => lines.push(format!("已删除 {}", path.display())),
                Err(error) => lines.push(error),
            }
        }
    }
    daemon_reload();
    lines
}

/// 删除 /etc/smr-manager/controllers（策略文件），返回输出行。
pub fn remove_controllers(env: &Env) -> Vec<String> {
    let mut lines = Vec::new();
    let controllers = env.controllers_file();
    if controllers.exists() {
        match remove_file(&controllers) {
            Ok(()) => lines.push(format!("已删除 {}", controllers.display())),
            Err(error) => lines.push(error),
        }
    }
    lines
}

/// 尝试删除空的 /etc/smr-manager；非空时保留（不递归删除，避免误删 alpm/speed）。
pub fn remove_etc_dir(env: &Env) -> Vec<String> {
    let mut lines = Vec::new();
    let etc = env.etc_dir.clone();
    if etc.is_dir() {
        match fs::remove_dir(&etc) {
            Ok(()) => lines.push(format!("已删除 {}", etc.display())),
            Err(_) => lines.push(format!(
                "保留 {}（仍有其它配置文件，未递归删除）",
                etc.display()
            )),
        }
    }
    lines
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU32, Ordering};

    static COUNTER: AtomicU32 = AtomicU32::new(0);

    fn temp_env(tag: &str) -> (Env, PathBuf) {
        let unique = COUNTER.fetch_add(1, Ordering::SeqCst);
        let root = std::env::temp_dir().join(format!(
            "smr-units-{}-{}-{}",
            std::process::id(),
            tag,
            unique
        ));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join("var")).expect("建 var");
        fs::create_dir_all(root.join("systemd")).expect("建 systemd 目录");
        let env = Env::new(&root, root.join("var"), &root).with_system_dirs(
            root.join("systemd"),
            root.join("trim/bin/handlers/storage.hdl"),
            root.join("etc/smr-manager"),
        );
        (env, root)
    }

    #[test]
    fn unit_text_matches_production_bytes() {
        // 生产版在 --root /tmp/ns/app2 --var /tmp/ns/var2 下生成的单元分别是
        // 319 / 367 字节（NAS 实测）。
        let env = Env::new("/tmp/ns/app2", "/tmp/ns/var2", "/sys");
        let identify = identify_unit(&env);
        let mapping = mapping_unit(&env);
        assert_eq!(identify.len(), 319, "identify 单元：{identify:?}");
        assert_eq!(mapping.len(), 367, "mapping 单元：{mapping:?}");
        assert!(identify.contains("ExecStart=/tmp/ns/app2/bin/smr-manager --root /tmp/ns/app2 --var /tmp/ns/var2 --task identify"));
        assert!(mapping.contains("--task mapping"));
        assert!(identify.ends_with("WantedBy=multi-user.target\n"));
    }

    #[test]
    fn reconcile_writes_and_removes_units() {
        let (env, root) = temp_env("reconcile");
        let mut config = ConfigFile::default();
        config.services.identify = true;
        config.services.mapping = true;

        let lines = reconcile_services(&env, &config);
        // 本机没有 systemctl，enable 会失败，但单元文件必须写出来。
        assert!(env.systemd_dir.join("smr-manager-identify.service").is_file());
        assert!(env.systemd_dir.join("smr-manager-mapping.service").is_file());
        assert!(
            lines.iter().any(|line| line.contains("已同步单元 smr-manager-identify.service")),
            "实际 {lines:?}"
        );

        config.services.mapping = false;
        let lines = reconcile_services(&env, &config);
        assert!(!env.systemd_dir.join("smr-manager-mapping.service").exists());
        assert!(
            lines.iter().any(|line| line.contains("已删除")),
            "实际 {lines:?}"
        );
        let _ = fs::remove_dir_all(&root);
    }
}
