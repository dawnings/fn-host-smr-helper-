//! 服务开关与控制器策略实现。
//!
//! service.feature ∈ {association, identify, mapping}：
//!   * 写 <var>/<feature>.enabled marker 并同步 config.json；
//!   * 同步 systemd 单元（identify/mapping）；
//!   * association 额外同步 trim_main 的 drop-in（见 backend::dropin）。
//! policy 写 /etc/smr-manager/controllers，供 initramfs 钩子 00-smr-manager 读取。

use super::{data::ConfigFile, load_config, save_config, ActionError, Env};
use smr_core::hardware;
use std::fs;
use std::path::Path;

/// 该 feature 是否是已知服务。
pub fn feature_supported(feature: &str) -> bool {
    matches!(feature, "association" | "identify" | "mapping")
}

fn feature_title(feature: &str) -> &'static str {
    match feature {
        "association" => "飞牛硬盘归属",
        "identify" => "自动识别",
        "mapping" => "自动映射与挂载",
        _ => "未知服务",
    }
}

/// 硬盘归属是否受支持（需要 fnOS trim 的 storage handler）。
pub fn association_supported(env: &Env) -> bool {
    env.trim_storage_handler().is_file()
}

/// 开关一个服务。
///
/// `_admin` 保留参数位以兼容调用方；生产版的门户身份校验不在此处实现，
/// 详见 backend::Backend::submit 的注释。
pub fn set_service(
    env: &Env,
    feature: &str,
    enabled: bool,
    _admin: bool,
) -> Result<String, ActionError> {
    if !feature_supported(feature) {
        return Err(ActionError::bad_request(format!("未知服务：{feature}")));
    }
    if feature == "association" && enabled && !association_supported(env) {
        return Err(ActionError::conflict("当前飞牛版本不支持硬盘归属"));
    }

    let marker = env.service_marker(feature);
    if enabled {
        if let Some(parent) = marker.parent() {
            fs::create_dir_all(parent)?;
        }
        fs::write(&marker, b"1\n")?;
    } else if marker.exists() {
        fs::remove_file(&marker)?;
    }

    let (mut config, warnings) = load_config(env);
    let previous = config.services.association;
    config.services.set(feature, enabled);
    save_config(env, &config)?;

    // 开关服务后立刻同步 systemd 单元；归属还要同步 trim_main 的 drop-in。
    let mut synced = super::units::reconcile_services(env, &config);
    if feature == "association" {
        match super::dropin::sync(env, &config) {
            Ok(_changed) => {}
            Err(reason) => {
                if enabled {
                    // 门控不通过：回滚本次开启，避免「marker 说开着但没有注入」。
                    let _ = fs::remove_file(env.service_marker("association"));
                    config.services.association = previous;
                    let _ = save_config(env, &config);
                    return Err(ActionError::conflict(format!("归属同步失败：{reason}")));
                }
                synced.push(format!("归属同步失败：{reason}"));
            }
        }
    }

    let operation = match feature {
        "mapping" => "service-mapping",
        "identify" => "service-identify",
        _ => "service-association",
    };
    let detail = format!(
        "{}{}",
        if enabled { "开启" } else { "关闭" },
        feature_title(feature)
    );
    // service 类动作没有序列号，subject 固定用 config（文件名保持 <op>-<subject>-<epoch>-<seq>.json）。
    let mut entry = env
        .journal_log()
        .begin(operation, "config", &detail)
        .map_err(|error| ActionError::internal(format!("写入 journal 失败：{error}")))?;
    entry
        .done(1, &detail)
        .map_err(|error| ActionError::internal(format!("写入 journal 失败：{error}")))?;

    let mut message = format!("{detail}成功");
    if !synced.is_empty() {
        message.push_str(&format!("；{}", synced.join("；")));
    }
    if !warnings.is_empty() {
        message.push_str(&format!("（{}）", warnings.join("；")));
    }
    Ok(message)
}

/// 应用控制器策略（NCQ / 32 位 DMA）。
pub fn apply_policy(
    env: &Env,
    identity: &str,
    disable_ncq: bool,
    dma32: bool,
) -> Result<String, ActionError> {
    if identity.trim().is_empty() {
        return Err(ActionError::bad_request("请选择控制器"));
    }
    let controllers = hardware::enumerate(&env.sysfs);
    let controller = controllers
        .iter()
        .find(|controller| controller.identity == identity)
        .ok_or_else(|| ActionError::conflict(format!("未知控制器：{identity}")))?;
    if !controller.policy_supported() {
        return Err(ActionError::conflict("该控制器不支持独立策略"));
    }

    let (mut config, _warnings) = load_config(env);
    config.controllers.insert(
        identity.to_string(),
        super::data::ControllerPolicy {
            disable_ncq,
            dma32,
        },
    );
    save_config(env, &config)?;

    let mut entry = env
        .journal_log()
        .begin("policy", identity, "更新控制器策略")
        .map_err(|error| ActionError::internal(format!("写入 journal 失败：{error}")))?;

    let mut message = format!(
        "控制器 {} 策略已保存（NCQ {}，DMA32 {}）",
        controller.address,
        if disable_ncq { "关闭" } else { "开启" },
        if dma32 { "开启" } else { "关闭" }
    );

    match write_controllers_file(env, &config) {
        Ok(()) => message.push_str("，重启后生效"),
        Err(error) => {
            message.push_str(&format!(
                "；但写入 {} 失败：{}，initramfs 策略未更新",
                env.controllers_file().display(),
                error.message
            ));
        }
    }

    if let Err(error) = entry.done(1, &message) {
        return Err(ActionError::internal(format!("写入 journal 失败：{error}")));
    }
    Ok(message)
}

/// 生成 <var>/native.conf：**原生盘登记表**，每行 5 个空白分隔字段
///
/// ```text
/// <序列号> <dm设备名> <vg名> <uuid> <by-id路径>
/// ```
///
/// 读取方是 `app/bin/repair_mapping.py` 与 `compat/smr-parser.so`
/// （解析器据此把 SMR 空间与成员盘补进飞牛的 JSON 回复）。只在盘登记发生变化
/// （识别到 dm-zoned 盘 / 初始化完成 / 释放）时重写，避免把人为清空的登记表
/// 又填回去。
pub fn write_native_registry(env: &Env, config: &ConfigFile) -> Result<(), ActionError> {
    let mut text = String::new();
    for record in &config.disks {
        if record.mode != "native" {
            continue;
        }
        text.push_str(&format!(
            "{} {} {} {} {}\n",
            record.serial, record.dm, record.vg, record.uuid, record.id
        ));
    }
    smr_sys::journal::write_atomic(&env.native_conf(), &text).map_err(|error| {
        ActionError::internal(format!(
            "写入 {} 失败：{error}",
            env.native_conf().display()
        ))
    })
}

/// 生成 /etc/smr-manager/controllers，每行 "<controller-key> <ncq> <dma32>"。
pub fn write_controllers_file(env: &Env, config: &ConfigFile) -> Result<(), ActionError> {
    let path = env.controllers_file();
    write_controllers_file_at(&path, config)
}

fn write_controllers_file_at(path: &Path, config: &ConfigFile) -> Result<(), ActionError> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|error| {
            ActionError::internal(format!("无法创建目录 {}：{error}", parent.display()))
        })?;
    }
    let mut text = String::new();
    for (identity, policy) in &config.controllers {
        text.push_str(&format!(
            "{} {} {}\n",
            identity,
            if policy.disable_ncq { 0 } else { 1 },
            if policy.dma32 { 1 } else { 0 }
        ));
    }
    smr_sys::journal::write_atomic(path, &text)
        .map_err(|error| ActionError::internal(format!("写入 {} 失败：{error}", path.display())))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicU32, Ordering};

    static COUNTER: AtomicU32 = AtomicU32::new(0);

    fn temp_root(tag: &str) -> PathBuf {
        let unique = COUNTER.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!(
            "smr-services-{}-{}-{}",
            std::process::id(),
            tag,
            unique
        ));
        let _ = fs::remove_dir_all(&path);
        fs::create_dir_all(&path).expect("建目录");
        path
    }

    #[test]
    fn feature_whitelist() {
        assert!(feature_supported("association"));
        assert!(feature_supported("identify"));
        assert!(feature_supported("mapping"));
        assert!(!feature_supported("unknown"));
        assert_eq!(feature_title("mapping"), "自动映射与挂载");
    }

    #[test]
    fn controllers_file_format_matches_spec() {
        let root = temp_root("controllers");
        let path = root.join("etc/smr-manager/controllers");
        let mut config = ConfigFile::default();
        config.controllers.insert(
            "8086|a352|8086|a352|0000:00:17.0".into(),
            super::super::data::ControllerPolicy {
                disable_ncq: true,
                dma32: false,
            },
        );
        config.controllers.insert(
            "8086|a354|8086|a354|0000:00:1b.0".into(),
            super::super::data::ControllerPolicy {
                disable_ncq: false,
                dma32: true,
            },
        );
        write_controllers_file_at(&path, &config).expect("写入");
        let text = fs::read_to_string(&path).expect("读取");
        assert!(
            text.contains("8086|a352|8086|a352|0000:00:17.0 0 0\n"),
            "实际 {text}"
        );
        assert!(
            text.contains("8086|a354|8086|a354|0000:00:1b.0 1 1\n"),
            "实际 {text}"
        );
        let _ = fs::remove_dir_all(&root);
    }

    /// 测试用 Env：把 /etc 与 /usr/trim 也指到临时目录，避免写真实系统。
    fn isolated_env(root: &Path) -> Env {
        Env::new(root, root.join("var"), root).with_system_dirs(
            root.join("systemd"),
            root.join("usr/trim/bin/handlers/storage.hdl"),
            root.join("etc/smr-manager"),
        )
    }

    #[test]
    fn association_requires_fnos_support() {
        let root = temp_root("association-support");
        let env = isolated_env(&root);
        let error = set_service(&env, "association", true, false).expect_err("应拒绝");
        assert_eq!(error.status, 409);
        assert!(error.message.contains("不支持硬盘归属"));
    }

    #[test]
    fn native_registry_format_matches_five_fields() {
        let root = temp_root("native-registry");
        fs::create_dir_all(root.join("var")).expect("建 var");
        let env = isolated_env(&root);
        let mut config = ConfigFile::default();
        config.disks.push(super::super::data::Record::new(
            "VEGDW3MY",
            "/dev/disk/by-id/ata-HGST_x_VEGDW3MY",
            "SMR_VEGDW3MY",
            "trim_03312fde",
            "aedb1ab8-941e-4b30-95af",
            "native",
        ));
        // 外置盘不进 native.conf
        config.disks.push(super::super::data::Record::new(
            "USBEXT1",
            "/dev/disk/by-id/usb-x",
            "SMR_USBEXT1",
            "",
            "",
            "external",
        ));
        write_native_registry(&env, &config).expect("写入");
        let text = fs::read_to_string(env.native_conf()).expect("读取");
        assert_eq!(
            text,
            "VEGDW3MY SMR_VEGDW3MY trim_03312fde aedb1ab8-941e-4b30-95af /dev/disk/by-id/ata-HGST_x_VEGDW3MY\n"
        );
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn unknown_feature_is_rejected() {
        let root = temp_root("unknown");
        let env = isolated_env(&root);
        let error = set_service(&env, "bogus", true, true).expect_err("应拒绝");
        assert_eq!(error.status, 400);
        assert!(error.message.contains("未知服务"));
    }

    #[test]
    fn mapping_service_toggles_marker_and_config() {
        let root = temp_root("mapping");
        let var = root.join("var");
        fs::create_dir_all(&var).expect("建目录");
        let env = isolated_env(&root);

        let message = set_service(&env, "mapping", false, false).expect("关闭应允许");
        assert!(message.contains("关闭"));
        assert!(!env.service_marker("mapping").exists());

        let message = set_service(&env, "identify", true, false).expect("开启应允许");
        assert!(message.contains("开启"));
        assert!(env.service_marker("identify").is_file());

        let (config, _warnings) = load_config(&env);
        assert!(config.services.identify);
        assert!(!config.services.mapping);
        // journal 应写入 service-identify
        let files = env.journal_log().list().expect("列出 journal");
        assert!(
            files.iter().any(|path| path
                .file_name()
                .map(|name| name.to_string_lossy().starts_with("service-identify-"))
                .unwrap_or(false)),
            "实际 {files:?}"
        );
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn policy_rejects_unknown_controller() {
        let root = temp_root("policy");
        fs::create_dir_all(root.join("sys")).expect("建目录");
        let env = isolated_env(&root);
        let error = apply_policy(&env, "nope", true, false).expect_err("应拒绝");
        assert_eq!(error.status, 409);
        assert!(error.message.contains("未知控制器"));
    }
}
