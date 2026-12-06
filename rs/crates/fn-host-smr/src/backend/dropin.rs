//! trim_main 的 systemd drop-in：让飞牛存储服务加载 compat/smr-parser.so。
//!
//! 这是本后端最关键的副作用：没有它，飞牛的存储页看不到 SMR 盘的空间与
//! 成员盘信息。内容与生产版 0.1.21 写出的文件逐字节一致（210 字节，
//! md5 a75167d964eb1b33820851a64f66af9c）：
//!
//! ```ini
//! [Service]
//! Environment=LD_PRELOAD=<root>/compat/smr-parser.so
//! Environment=SMR_ROOT=<root>
//! Environment=SMR_VAR=<var>
//! ```
//!
//! 写入门控（与生产版实测一致，只去掉历史包袱 storage.hdl 哈希白名单）：
//!   1. 归属功能开启：<var>/association.enabled 存在且 config.services.association
//!   2. 解析器存在：<root>/compat/smr-parser.so
//!   3. 至少一个已初始化的原生空间：config.disks 里有 mode=native 记录
//!   4. 飞牛存储处理器存在：/usr/trim/bin/handlers/storage.hdl
//!
//! 生产版在第 4 步还会比对 storage.hdl 的 sha256 是否命中编译期白名单，
//! 不在表内就报「当前飞牛存储组件 storage.hdl 哈希 xxx 不在归属适配表内，
//! 已拒绝启用」。新版解析器不再依赖 storage.hdl 内的硬编码偏移，所以本实现
//! 只看文件是否存在。

use super::{data::ConfigFile, Env};
use std::fs;
use std::path::PathBuf;

/// drop-in 文件名（与生产版一致）。
pub const DROPIN_NAME: &str = "70-smr-manager.conf";
/// drop-in 目录：<systemd_dir>/trim_main.service.d
pub fn dropin_dir(env: &Env) -> PathBuf {
    env.systemd_dir.join("trim_main.service.d")
}

/// drop-in 文件路径。
pub fn dropin_path(env: &Env) -> PathBuf {
    dropin_dir(env).join(DROPIN_NAME)
}

/// 解析器路径：<root>/compat/smr-parser.so
pub fn parser_path(env: &Env) -> PathBuf {
    env.root.join("compat").join("smr-parser.so")
}

/// drop-in 文本（三行 Environment，末尾换行）。
pub fn dropin_text(env: &Env) -> String {
    format!(
        "[Service]\n\
         Environment=LD_PRELOAD={}\n\
         Environment=SMR_ROOT={}\n\
         Environment=SMR_VAR={}\n",
        parser_path(env).display(),
        env.root.display(),
        env.var.display()
    )
}

/// 归属功能是否已在应用侧开启。
pub fn association_enabled(env: &Env, config: &ConfigFile) -> bool {
    config.services.association && env.service_marker("association").is_file()
}

/// 是否已经有本应用管理着的飞牛原生空间。
///
/// 两种形态：
///   * 旧式 native —— dm-zoned + LVM + Btrfs，记录在 config.json
///   * fnos-xfs  —— XFS on dm-linear，记录在 volumes.json（编译后端不认识这种卷，
///     写进 config.json 只会让它的映射服务去动这块盘，所以刻意不写）
///
/// 只检查 config.json 会把 fnos-xfs 空间判成「没有已初始化的空间」，归属开关
/// 因此永远打不开，尽管空间就挂在 /vol<n> 上。
fn has_native_space(env: &Env, config: &ConfigFile) -> bool {
    if config.disks.iter().any(|record| record.mode == "native") {
        return true;
    }
    let path = env.var.join("volumes.json");
    let Ok(text) = fs::read_to_string(&path) else {
        return false;
    };
    let Ok(data) = serde_json::from_str::<serde_json::Value>(&text) else {
        return false;
    };
    data.as_object()
        .map(|map| {
            map.values().any(|entry| {
                entry.get("mode").and_then(|mode| mode.as_str()) == Some("fnos-xfs")
            })
        })
        .unwrap_or(false)
}

/// 门控：不满足时返回可直接展示的中文原因。
pub fn refusal(env: &Env, config: &ConfigFile) -> Result<(), String> {
    if !parser_path(env).is_file() {
        return Err(format!("缺少归属库 {}", parser_path(env).display()));
    }
    if !has_native_space(env, config) {
        return Err("没有已初始化的飞牛原生空间（native 或 fnos-xfs），无法启用归属"
            .to_string());
    }
    if !env.trim_storage_handler().is_file() {
        return Err(format!(
            "缺少飞牛存储处理器 {}，无法启用归属",
            env.trim_storage_handler().display()
        ));
    }
    Ok(())
}

fn write_dropin(env: &Env, text: &str) -> Result<(), String> {
    let path = dropin_path(env);
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|error| format!("无法创建目录 {}：{error}", parent.display()))?;
    }
    smr_sys::journal::write_atomic(&path, text)
        .map_err(|error| format!("写入 {} 失败：{error}", path.display()))?;
    // systemd 要求 drop-in 可读；write_atomic 落的是 0600。
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(&path, fs::Permissions::from_mode(0o644));
    }
    Ok(())
}

fn remove_dropin(env: &Env) -> Result<bool, String> {
    let path = dropin_path(env);
    match fs::remove_file(&path) {
        Ok(()) => Ok(true),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(format!("删除 {} 失败：{error}", path.display())),
    }
}

fn daemon_reload() {
    let _ = smr_sys::exec::run_timeout(
        "systemctl",
        &["daemon-reload"],
        std::time::Duration::from_secs(60),
    );
}

/// 同步 drop-in：开启且门控通过时写入，关闭时删除。
///
/// 返回 `Ok(true)` 表示文件有变化；`Err` 是门控拒绝原因（调用方按
/// 「归属同步失败：<原因>」展示，不视为整体失败——生产版同样是 rc=0）。
pub fn sync(env: &Env, config: &ConfigFile) -> Result<bool, String> {
    let enabled = association_enabled(env, config);
    let path = dropin_path(env);

    if !enabled {
        let removed = remove_dropin(env)?;
        if removed {
            daemon_reload();
        }
        return Ok(removed);
    }

    refusal(env, config)?;
    let text = dropin_text(env);
    if fs::read_to_string(&path).ok().as_deref() == Some(text.as_str()) {
        return Ok(false);
    }
    write_dropin(env, &text)?;
    daemon_reload();
    Ok(true)
}

/// 无条件移除（卸载路径），返回是否真的删除了文件。
pub fn remove(env: &Env) -> Result<bool, String> {
    let removed = remove_dropin(env)?;
    if removed {
        daemon_reload();
    }
    Ok(removed)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU32, Ordering};

    static COUNTER: AtomicU32 = AtomicU32::new(0);

    fn temp_env(tag: &str) -> (Env, PathBuf) {
        let unique = COUNTER.fetch_add(1, Ordering::SeqCst);
        let root = std::env::temp_dir().join(format!(
            "smr-dropin-{}-{}-{}",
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

    fn native_config() -> ConfigFile {
        let mut config = ConfigFile::default();
        config.services.association = true;
        config.disks.push(super::super::data::Record::new(
            "VEGDW3MY",
            "/dev/disk/by-id/x",
            "SMR_VEGDW3MY",
            "trim_x",
            "uuid-x",
            "native",
        ));
        config
    }

    #[test]
    fn dropin_text_matches_production_bytes() {
        // 生产版在 NAS 上写出的真实文件：210 字节。
        let env = Env::new(
            "/usr/local/apps/@appcenter/smr-manager",
            "/usr/local/apps/@appdata/smr-manager",
            "/sys",
        );
        let text = dropin_text(&env);
        assert_eq!(
            text,
            "[Service]\n\
             Environment=LD_PRELOAD=/usr/local/apps/@appcenter/smr-manager/compat/smr-parser.so\n\
             Environment=SMR_ROOT=/usr/local/apps/@appcenter/smr-manager\n\
             Environment=SMR_VAR=/usr/local/apps/@appdata/smr-manager\n"
        );
        assert_eq!(text.len(), 210, "实际 {}", text.len());
    }

    #[test]
    fn gate_reports_each_missing_prerequisite() {
        let (env, root) = temp_env("gate");
        let config = native_config();

        // 1) 缺解析器
        let error = refusal(&env, &config).expect_err("应拒绝");
        assert!(error.starts_with("缺少归属库"), "实际 {error}");

        // 2) 有解析器但没有原生空间
        fs::create_dir_all(parser_path(&env).parent().unwrap()).expect("建 compat");
        fs::write(parser_path(&env), b"\x7fELF").expect("写 .so");
        let mut empty = config.clone();
        empty.disks.clear();
        let error = refusal(&env, &empty).expect_err("应拒绝");
        assert!(error.contains("没有已初始化的飞牛原生空间"), "实际 {error}");

        // 3) 有原生空间但缺 storage.hdl
        let error = refusal(&env, &config).expect_err("应拒绝");
        assert!(error.contains("缺少飞牛存储处理器"), "实际 {error}");

        // 4) 全部满足
        fs::create_dir_all(env.trim_storage_handler().parent().unwrap()).expect("建 handlers");
        fs::write(env.trim_storage_handler(), b"hdl").expect("写 hdl");
        refusal(&env, &config).expect("门控应通过");
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn sync_writes_and_removes_dropin() {
        let (env, root) = temp_env("sync");
        fs::create_dir_all(parser_path(&env).parent().unwrap()).expect("建 compat");
        fs::write(parser_path(&env), b"\x7fELF").expect("写 .so");
        fs::create_dir_all(env.trim_storage_handler().parent().unwrap()).expect("建 handlers");
        fs::write(env.trim_storage_handler(), b"hdl").expect("写 hdl");

        let mut config = native_config();
        // 未开 marker：不写
        assert_eq!(sync(&env, &config).expect("同步应成功"), false);
        assert!(!dropin_path(&env).exists());

        fs::write(env.service_marker("association"), b"1\n").expect("写 marker");
        assert_eq!(sync(&env, &config).expect("同步应成功"), true);
        let text = fs::read_to_string(dropin_path(&env)).expect("读 drop-in");
        assert!(text.starts_with("[Service]\n"));
        assert!(text.contains("Environment=SMR_ROOT="));
        // 幂等：第二次不再变化
        assert_eq!(sync(&env, &config).expect("同步应成功"), false);

        config.services.association = false;
        assert_eq!(sync(&env, &config).expect("同步应成功"), true);
        assert!(!dropin_path(&env).exists());
        let _ = fs::remove_dir_all(&root);
    }
}
