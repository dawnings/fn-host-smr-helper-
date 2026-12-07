//! 识别与磁盘生命周期动作：identify / identify-force / activate / mount /
//! unmount / release / initialize。
//!
//! 约定：
//!   * 每个动作都写 journal（operation 见规格第 5 节）；
//!   * 缺少外部工具或权限时返回明确错误，绝不静默成功；
//!   * dm-zoned 的启停统一走 compat/dmzadm（与原工程一致）。

use super::data::Record;
use super::{block_devices, load_config, save_config, ActionError, ActionRequest, Env};
use smr_core::btf;
use smr_core::disks::BlockDevice;
use smr_core::hardware;
use smr_sys::journal::{self, JournalLog};
use smr_sys::{exec, probe};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

const DMZ_START_TIMEOUT: Duration = Duration::from_secs(300);
const DMZ_FORMAT_TIMEOUT: Duration = Duration::from_secs(1800);
const MKFS_TIMEOUT: Duration = Duration::from_secs(1800);

fn journal_begin(env: &Env, operation: &str, subject: &str, detail: &str) -> Result<journal::Entry, ActionError> {
    let log: JournalLog = env.journal_log();
    log.begin(operation, subject, detail)
        .map_err(|error| ActionError::internal(format!("写入 journal 失败：{error}")))
}

fn journal_error(error: impl std::fmt::Display) -> ActionError {
    ActionError::internal(format!("写入 journal 失败：{error}"))
}

/// dm name 只保留安全字符：SMR_<serial>。
pub fn dm_name(serial: &str, fallback: &str) -> String {
    let source = if serial.is_empty() { fallback } else { serial };
    if source.trim().is_empty() {
        return "SMR_UNKNOWN".to_string();
    }
    let subject = journal::sanitize_subject(source);
    let cleaned: String = subject
        .chars()
        .filter(|ch| ch.is_ascii_alphanumeric() || *ch == '_' || *ch == '-' || *ch == '.')
        .collect();
    format!("SMR_{}", if cleaned.is_empty() { "UNKNOWN".to_string() } else { cleaned })
}

/// 校验并返回 config 里登记的硬盘。
fn require_record(env: &Env, serial: &str) -> Result<(super::data::ConfigFile, Record), ActionError> {
    let (config, _warnings) = load_config(env);
    let record = config
        .record(serial)
        .cloned()
        .ok_or_else(|| ActionError::conflict(format!("硬盘 {serial} 尚未登记，请先执行识别")))?;
    Ok((config, record))
}

fn find_device<'a>(devices: &'a [BlockDevice], record: &Record) -> Option<&'a BlockDevice> {
    devices
        .iter()
        .find(|device| !record.serial.is_empty() && device.serial == record.serial)
        .or_else(|| {
            devices
                .iter()
                .find(|device| !record.id.is_empty() && device.id == record.id)
        })
        .or_else(|| {
            devices.iter().find(|device| {
                !record.dm.is_empty() && device.dm_name.as_deref() == Some(record.dm.as_str())
            })
        })
}

fn device_node(env: &Env, device: &BlockDevice) -> PathBuf {
    env.dev_root.join(&device.name)
}

/// dmzadm 位置：<root>/compat/dmzadm，其次 PATH。
fn dmzadm(env: &Env) -> Result<PathBuf, ActionError> {
    let companion = env.companion("dmzadm");
    if companion.is_file() {
        return Ok(companion);
    }
    exec::which("dmzadm").ok_or_else(|| {
        ActionError::conflict(format!(
            "缺少 dmzadm（{} 与 PATH 中都没有），无法管理 dm-zoned 映射",
            companion.display()
        ))
    })
}

fn run_dmzadm(env: &Env, args: &[&str], timeout: Duration) -> Result<exec::Output, ActionError> {
    let program = dmzadm(env)?;
    let program = program.to_string_lossy().into_owned();
    exec::run_timeout(&program, args, timeout).map_err(ActionError::from)
}

/// 启动 dm-zoned 映射（幂等：已活动时 dmzadm 会失败，由调用方判断）。
fn start_mapping(env: &Env, node: &Path) -> Result<(), ActionError> {
    let node = node.to_string_lossy().into_owned();
    run_dmzadm(env, &["--start", &node], DMZ_START_TIMEOUT)?;
    Ok(())
}

fn stop_mapping(env: &Env, node: &Path) -> Result<(), ActionError> {
    let node = node.to_string_lossy().into_owned();
    run_dmzadm(env, &["--stop", &node], DMZ_START_TIMEOUT)?;
    Ok(())
}

fn mapping_active(devices: &[BlockDevice], record: &Record) -> bool {
    !record.dm.is_empty()
        && devices
            .iter()
            .any(|device| device.dm_name.as_deref() == Some(record.dm.as_str()))
}

/// 设备上是否已经有别的存储在用。
///
/// dmzadm --start 只能作用在「裸的、带 dm-zoned 元数据」的 zoned 盘上。盘上
/// 已经有文件系统（飞牛原生空间是 XFS）、已经挂载、或者已经被 dm/LVM 这些
/// 上层设备持有的时候，强行启动只会得到 invalid magic 或 is in use。
fn already_taken(device: &BlockDevice) -> Option<String> {
    if let Some(fstype) = device.fstype.as_deref() {
        if !fstype.is_empty() {
            return Some(format!("已有 {} 文件系统", fstype));
        }
    }
    if !device.mounts.is_empty() {
        return Some(format!("已挂载到 {}", device.mounts.join("、")));
    }
    if let Some(holder) = device.holders.first() {
        return Some(format!("已被 {} 占用", holder));
    }
    None
}

/// dmzadm 报错里「盘不是我们的 / 盘正忙」这两种情况。
fn is_foreign_or_busy(message: &str) -> bool {
    let text = message.to_lowercase();
    text.contains("invalid magic") || text.contains("is in use")
}

/// 自动识别：登记所有未登记的 host-managed 盘并启动其映射。
pub fn identify(env: &Env) -> Result<String, ActionError> {
    let devices = block_devices(env)?;
    let (mut config, warnings) = load_config(env);
    let journal_dir = env.journal_dir();
    let boot_id = journal::read_boot_id();
    let mut attempts = journal::Attempts::load(&journal_dir, &boot_id);

    let mut added = 0usize;
    let mut skipped = 0usize;
    let mut ignored = 0usize;
    let mut failures: Vec<String> = Vec::new();
    // 逐盘明细：验收时要能直接看到「识别出哪几块 host-managed 盘」。
    let mut details: Vec<String> = Vec::new();

    for device in devices.iter().filter(|device| device.is_host_managed()) {
        let serial = if device.serial.is_empty() {
            device.name.clone()
        } else {
            device.serial.clone()
        };
        // 已经在提供存储的设备不应该再被 dmzadm --start：飞牛原生空间上是
        // XFS（dmzadm 报 invalid magic），已活动映射的底层盘则是被占用的
        // （is in use）。这两类都不是「识别失败」，跳过并说明原因。
        if let Some(reason) = already_taken(device) {
            ignored += 1;
            details.push(format!("{} {} 跳过：{}", device.name, serial, reason));
            continue;
        }
        if config.record(&serial).is_some() {
            skipped += 1;
            details.push(format!(
                "{} {} {} {} 已登记",
                device.name,
                serial,
                if device.model.is_empty() { "-" } else { &device.model },
                device.zoned.as_deref().unwrap_or("host-managed")
            ));
            continue;
        }
        let attempt = attempts.record(&device.name);
        let mut entry = journal_begin(
            env,
            "identify",
            &serial,
            &format!("第 {} 次自动识别 {}", attempt, device.name),
        )?;
        let dm = dm_name(&serial, &device.name);
        let node = device_node(env, device);
        match start_mapping(env, &node) {
            Ok(()) => {
                config.upsert(Record::new(&serial, &device.id, &dm, "", "", ""));
                if let Err(error) = save_config(env, &config) {
                    entry.failed(1, "启动映射后保存登记失败", error.message.clone())?;
                    return Err(error);
                }
                let _ = super::services_impl::write_native_registry(env, &config);
                entry
                    .done(1, &format!("{} 已启动 dm-zoned 映射 {}", device.name, dm))
                    .map_err(journal_error)?;
                added += 1;
            }
            Err(error) => {
                // dmzadm 明确说设备不属于 dm-zoned 或正在被占用时，这不是
                // 故障：盘上有别的文件系统，或者映射已经由别处维护。
                let message = error.message.clone();
                if is_foreign_or_busy(&message) {
                    entry
                        .done(1, &format!("{} 跳过：{}", device.name, message))
                        .map_err(journal_error)?;
                    ignored += 1;
                    details.push(format!("{} {} 跳过：{}", device.name, serial, message));
                    continue;
                }
                entry
                    .done(1, &format!("{} 启动映射未成功：{}", device.name, message))
                    .map_err(journal_error)?;
                failures.push(format!("{}：{}", device.name, message));
            }
        }
    }

    attempts
        .save(&journal_dir)
        .map_err(|error| ActionError::internal(format!("保存识别计数失败：{error}")))?;

    // 识别是扫描动作：某块盘没能起映射只是这台设备的结果，不该让整个操作
    // 变成失败。逐条写进明细，由用户自己判断要不要处理。
    let mut summary = format!(
        "识别完成：新增 {} 块，已登记 {} 块，跳过 {} 块",
        added, skipped, ignored
    );
    if !failures.is_empty() {
        summary.push_str(&format!("，{} 块未能启动映射", failures.len()));
        for failure in &failures {
            details.push(format!("未能启动映射 {}", failure));
        }
    }
    if !warnings.is_empty() {
        summary.push_str(&format!("（{}）", warnings.join("；")));
    }
    for line in details {
        summary.push('\n');
        summary.push_str(&line);
    }
    Ok(summary)
}

/// 强制识别一个指定端口（kprobe + smr_sata 兼容模块）。
pub fn identify_force(env: &Env, port_id: &str) -> Result<String, ActionError> {
    let ports = hardware::ports(&env.sysfs);
    let port = ports
        .iter()
        .find(|port| port.id == port_id)
        .ok_or_else(|| ActionError::conflict(format!("未知端口：{port_id}")))?;
    if port.occupied {
        return Err(ActionError::conflict("端口已枚举设备，无需强制识别"));
    }
    if probe::module_loaded(&env.sysfs, "smr_sata") {
        return Err(ActionError::conflict("兼容模块 smr_sata 正被占用，请稍后重试"));
    }

    let release = probe::kernel_release();
    let btf_path = probe::btf_path(&env.sysfs);
    let offset = match btf::rx_fis_offset(&btf_path) {
        Ok(Some(offset)) => Some(offset.byte_offset),
        Ok(None) => None,
        Err(error) => {
            return Err(ActionError::conflict(format!(
                "无法从 BTF（{}）解析 rx_fis 偏移：{error}",
                btf_path.display()
            )))
        }
    };
    let source = if probe::libahci_available(&env.sysfs, &release) {
        "libahci"
    } else {
        "vmlinux"
    };
    let abi = probe::check_abi(&env.sysfs, &release, offset, source);
    if !abi.ok {
        return Err(ActionError::conflict(
            "当前内核的 AHCI 探针校验未通过（缺少 BTF 或 rx_fis 偏移）",
        ));
    }
    let offset = offset.expect("abi.ok 已保证 offset 存在");

    let module = find_smr_module(env).ok_or_else(|| {
        ActionError::conflict(format!(
            "未找到 smr_sata.ko（期望位于 {} 下），请先在目标机编译 compat 模块",
            env.modules_dir().display()
        ))
    })?;

    let mut entry = journal_begin(
        env,
        "identify",
        port_id,
        &format!("强制识别端口 {}（{}）", port.ata, port.controller),
    )?;

    let controller = port.controller.clone();
    let host_no = port.host.to_string();
    let target_port = port.index.to_string();
    let rx = offset.to_string();
    let params = vec![
        format!("controller={controller}"),
        format!("host_no={host_no}"),
        format!("target_port={target_port}"),
        format!("rx_fis_offset={rx}"),
        "expected_proto_ok=1".to_string(),
        "ahci_fis=1".to_string(),
        "observe_only=0".to_string(),
        "normal_retry=0".to_string(),
    ];

    let before = block_devices(env).unwrap_or_default();
    let loaded = probe::insmod(&module, &params).map_err(|error| {
        let _ = entry.failed(1, "加载兼容模块失败", error.to_string());
        ActionError::conflict(format!("加载兼容模块失败：{error}"))
    })?;
    let _ = loaded;

    let evidence = probe::param_truthy(&env.sysfs, "smr_sata", "evidence");
    let _ = exec::run_timeout("udevadm", &["settle", "--timeout=8"], Duration::from_secs(20));
    let after = block_devices(env).unwrap_or_default();
    let unloaded = probe::rmmod("smr_sata");
    if let Err(error) = unloaded {
        let message = format!("探测完成但卸载兼容模块失败：{error}");
        entry
            .failed(1, "卸载兼容模块失败", message.clone())
            .map_err(journal_error)?;
        return Err(ActionError::conflict(message));
    }

    let new_disks: Vec<String> = after
        .iter()
        .filter(|device| device.is_host_managed())
        .filter(|device| !before.iter().any(|old| old.name == device.name))
        .map(|device| device.name.clone())
        .collect();

    let detail = if new_disks.is_empty() {
        if evidence {
            "检测到 ZAC 签名，但硬盘仍未通过识别".to_string()
        } else {
            "未检测到本次复位产生的 ZAC 签名".to_string()
        }
    } else {
        format!("已识别 Host-SMR：{}", new_disks.join("、"))
    };
    entry.done(1, &detail).map_err(journal_error)?;
    Ok(detail)
}

/// 在 <var>/modules 下查找 smr_sata.ko。
fn find_smr_module(env: &Env) -> Option<PathBuf> {
    let mut stack = vec![env.modules_dir()];
    while let Some(dir) = stack.pop() {
        let entries = fs::read_dir(&dir).ok()?;
        for entry in entries.flatten() {
            let path = entry.path();
            if path.is_dir() {
                stack.push(path);
            } else if path.file_name().map(|name| name == "smr_sata.ko").unwrap_or(false) {
                return Some(path);
            }
        }
    }
    None
}

/// 恢复映射（activate）。
pub fn activate(env: &Env, serial: &str) -> Result<String, ActionError> {
    let (_config, record) = require_record(env, serial)?;
    let devices = block_devices(env)?;
    let device = find_device(&devices, &record).ok_or_else(|| {
        ActionError::conflict(format!("硬盘 {serial} 当前不在位"))
    })?;

    let mut entry = journal_begin(env, "activate", serial, "恢复 dm-zoned 映射")?;
    if mapping_active(&devices, &record) {
        if !record.vg.is_empty() {
            let _ = exec::run("vgchange", &["-ay", &record.vg]);
        }
        entry.done(0, "映射已处于活动状态").map_err(journal_error)?;
        return Ok("映射已处于活动状态".to_string());
    }

    let node = device_node(env, device);
    start_mapping(env, &node).map_err(|error| {
        let _ = entry.failed(1, "启动 dm-zoned 映射失败", error.message.clone());
        ActionError::conflict(format!("启动 dm-zoned 映射失败：{}", error.message))
    })?;

    if !record.vg.is_empty() {
        exec::run("vgchange", &["-ay", &record.vg]).map_err(|error| {
            let _ = entry.failed(1, "激活卷组失败", error.to_string());
            ActionError::conflict(format!("激活卷组 {} 失败：{error}", record.vg))
        })?;
    }

    entry
        .done(1, &format!("已恢复 {} 的映射", device.name))
        .map_err(journal_error)?;
    Ok(format!("已恢复 {} 的映射", device.name))
}

fn mounted_paths(devices: &[BlockDevice], record: &Record) -> Vec<String> {
    devices
        .iter()
        .filter(|device| device.mounts.iter().any(|mount| !mount.is_empty()))
        .filter(|device| {
            device.serial == record.serial
                || (!record.dm.is_empty() && device.dm_name.as_deref() == Some(record.dm.as_str()))
        })
        .flat_map(|device| device.mounts.clone())
        .collect()
}

/// 挂载外置空间。
pub fn mount(env: &Env, serial: &str) -> Result<String, ActionError> {
    let (_config, record) = require_record(env, serial)?;
    if record.dm.is_empty() {
        return Err(ActionError::conflict("该硬盘没有登记 dm 映射名，无法挂载"));
    }
    let devices = block_devices(env)?;
    let mounts = mounted_paths(&devices, &record);
    if !mounts.is_empty() {
        return Err(ActionError::conflict(format!(
            "已挂载在 {}，无需重复挂载",
            mounts.join("、")
        )));
    }
    if !mapping_active(&devices, &record) {
        return Err(ActionError::conflict("映射未激活，请先恢复映射"));
    }

    let mapper = PathBuf::from("/dev/mapper").join(&record.dm);
    if !mapper.exists() {
        return Err(ActionError::conflict(format!(
            "映射设备 {} 不存在，请先恢复映射",
            mapper.display()
        )));
    }
    let target = env.mount_root();
    let mut entry = journal_begin(env, "mount", serial, "挂载外置空间")?;
    fs::create_dir_all(&target).map_err(|error| {
        let message = format!("无法创建挂载点 {}：{error}", target.display());
        let _ = entry.failed(1, "创建挂载点失败", message.clone());
        ActionError::internal(message)
    })?;

    let mapper_text = mapper.to_string_lossy().into_owned();
    let target_text = target.to_string_lossy().into_owned();
    exec::run_timeout("mount", &["-t", "btrfs", &mapper_text, &target_text], Duration::from_secs(120))
        .map_err(|error| {
            let _ = entry.failed(1, "挂载失败", error.to_string());
            ActionError::conflict(format!("挂载失败：{error}"))
        })?;

    entry
        .done(1, &format!("已挂载到 {}", target.display()))
        .map_err(journal_error)?;
    Ok(format!("已挂载到 {}", target.display()))
}

/// 卸载外置空间。
pub fn unmount(env: &Env, serial: &str) -> Result<String, ActionError> {
    let (_config, record) = require_record(env, serial)?;
    let devices = block_devices(env)?;
    let mounts = mounted_paths(&devices, &record);
    if mounts.is_empty() {
        return Ok("未挂载，无需卸载".to_string());
    }
    let mut entry = journal_begin(env, "mount", serial, "卸载外置空间")?;
    for mount_point in &mounts {
        exec::run_timeout("umount", &["--", mount_point], Duration::from_secs(120)).map_err(
            |error| {
                let _ = entry.failed(1, "卸载失败", error.to_string());
                ActionError::conflict(format!("卸载 {} 失败：{error}", mount_point))
            },
        )?;
    }
    entry
        .done(1, &format!("已卸载 {}", mounts.join("、")))
        .map_err(journal_error)?;
    Ok(format!("已卸载 {}", mounts.join("、")))
}

/// 解除映射（release），仅在未挂载时允许。
pub fn release(env: &Env, serial: &str) -> Result<String, ActionError> {
    let (mut config, record) = require_record(env, serial)?;
    let devices = block_devices(env)?;
    let mounts = mounted_paths(&devices, &record);
    if !mounts.is_empty() {
        return Err(ActionError::conflict(format!(
            "请先卸载 {} 后再解除映射",
            mounts.join("、")
        )));
    }

    let mut entry = journal_begin(env, "release", serial, "解除 dm-zoned 映射")?;
    if !record.vg.is_empty() {
        exec::run("vgchange", &["-an", &record.vg]).map_err(|error| {
            let _ = entry.failed(1, "停用卷组失败", error.to_string());
            ActionError::conflict(format!("停用卷组 {} 失败：{error}", record.vg))
        })?;
    }

    if let Some(device) = find_device(&devices, &record) {
        let node = device_node(env, device);
        stop_mapping(env, &node).map_err(|error| {
            let _ = entry.failed(1, "停止 dm-zoned 映射失败", error.message.clone());
            ActionError::conflict(format!("停止 dm-zoned 映射失败：{}", error.message))
        })?;
    }

    config.remove(serial);
    save_config(env, &config)?;
    let _ = super::services_impl::write_native_registry(env, &config);
    entry
        .done(1, &format!("已解除 {serial} 的映射并删除登记"))
        .map_err(journal_error)?;
    Ok(format!("已解除 {serial} 的映射"))
}

fn run_step<F>(
    entry: &mut journal::Entry,
    step: u32,
    detail: &str,
    action: F,
) -> Result<(), ActionError>
where
    F: FnOnce() -> Result<(), ActionError>,
{
    action().map_err(|error| {
        let _ = entry.failed(step, detail, error.message.clone());
        error
    })
}

/// 初始化/格式化（由前端 initialize-selected 触发，确认序列号后执行）。
pub fn initialize(env: &Env, request: &ActionRequest) -> Result<String, ActionError> {
    let serial = request.serial();
    let device_name = request.device.as_deref().unwrap_or("").trim();
    let mode = request.mode.as_deref().unwrap_or("external");

    let devices = block_devices(env)?;
    let device = devices
        .iter()
        .find(|device| device.name == device_name)
        .ok_or_else(|| ActionError::conflict(format!("设备 {device_name} 不在位")))?;
    if device.serial != serial {
        return Err(ActionError::conflict(format!(
            "设备 {} 的序列号 {} 与确认的 {} 不一致",
            device_name, device.serial, serial
        )));
    }
    if !device.is_host_managed() {
        return Err(ActionError::conflict("目标设备不是主机管理型 SMR 硬盘"));
    }

    let dm = dm_name(serial, device_name);
    let node = device_node(env, device);
    let node_text = node.to_string_lossy().into_owned();
    let mapper = PathBuf::from("/dev/mapper").join(&dm);
    let mapper_text = mapper.to_string_lossy().into_owned();
    let label = format!("--label={dm}");

    let mut entry = journal_begin(env, "initialize", serial, "按页面选中的设备重建存储")?;

    run_step(&mut entry, 1, "停止旧映射", || {
        let _ = run_dmzadm(env, &["--stop", &node_text], DMZ_START_TIMEOUT);
        Ok(())
    })?;

    run_step(&mut entry, 2, "格式化 dm-zoned", || {
        run_dmzadm(
            env,
            &["--format", &node_text, "--force", &label],
            DMZ_FORMAT_TIMEOUT,
        )?;
        run_dmzadm(env, &["--start", &node_text], DMZ_START_TIMEOUT)?;
        Ok(())
    })?;

    run_step(&mut entry, 3, "清除旧卷组与文件系统签名", || {
        exec::run("wipefs", &["--all", "--force", &mapper_text])
            .map_err(|error| ActionError::conflict(format!("清理旧签名失败：{error}")))?;
        Ok(())
    })?;

    let mut vg = String::new();
    let target = if mode == "native" {
        vg = format!("trim_{}", journal::now_epoch());
        run_step(&mut entry, 4, "创建 LVM 卷组", || {
            exec::run("pvcreate", &["--force", "--force", "--yes", &mapper_text])
                .map_err(|error| ActionError::conflict(format!("pvcreate 失败：{error}")))?;
            exec::run("vgcreate", &[&vg, &mapper_text])
                .map_err(|error| ActionError::conflict(format!("vgcreate 失败：{error}")))?;
            exec::run("lvcreate", &["--yes", "-l", "100%FREE", "-n", "0", &vg])
                .map_err(|error| ActionError::conflict(format!("lvcreate 失败：{error}")))?;
            Ok(())
        })?;
        PathBuf::from("/dev").join(&vg).join("0")
    } else {
        mapper.clone()
    };

    let target_text = target.to_string_lossy().into_owned();
    let fs_label = format!("-L{}", dm);
    run_step(&mut entry, 5, "创建 btrfs 文件系统", || {
        exec::run_timeout(
            "mkfs.btrfs",
            &["-f", &fs_label, &target_text],
            MKFS_TIMEOUT,
        )
        .map_err(|error| ActionError::conflict(format!("mkfs.btrfs 失败：{error}")))?;
        Ok(())
    })?;

    let fs_uuid = exec::output_any("blkid", &["-s", "UUID", "-o", "value", &target_text])
        .map(|output| output.first_line())
        .unwrap_or_default();

    let (mut config, _warnings) = load_config(env);
    config.upsert(Record::new(serial, &device.id, &dm, &vg, &fs_uuid, mode));
    save_config(env, &config)?;
    // 原生空间登记后刷新 <var>/native.conf，供 repair_mapping.py 与
    // compat/smr-parser.so 读取。
    super::services_impl::write_native_registry(env, &config)?;

    let message = format!(
        "{} 已重建为{}空间{}",
        device.name,
        if mode == "native" { "飞牛原生" } else { "外置" },
        if fs_uuid.is_empty() {
            "（未能读取文件系统 UUID）".to_string()
        } else {
            String::new()
        }
    );
    entry.done(5, &message).map_err(journal_error)?;
    Ok(message)
}

/// 供 main 的 --task identify 使用：同步执行并返回文本。
pub fn task_identify(env: &Env) -> Result<String, ActionError> {
    identify(env)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dm_name_is_sanitized() {
        assert_eq!(dm_name("W501ABCD", "sda"), "SMR_W501ABCD");
        assert_eq!(dm_name("S/N 123", "sda"), "SMR_S_N_123");
        assert_eq!(dm_name("", "sda"), "SMR_sda");
        assert_eq!(dm_name("", ""), "SMR_UNKNOWN");
        // dm 名字不能超过 128 字符
        let long = "a".repeat(200);
        assert!(dm_name(&long, "sda").len() <= 128);
    }

    #[test]
    fn find_device_prefers_serial() {
        let disk = BlockDevice {
            name: "sda".into(),
            size_bytes: 1,
            model: "M".into(),
            serial: "S1".into(),
            id: "id1".into(),
            zoned: Some("host-managed".into()),
            dm_name: None,
            dm_uuid: None,
            holders: vec![],
            slaves: vec![],
            mounts: vec![],
            fstype: None,
            major_minor: Some("8:0".into()),
        };
        let record = Record::new("S1", "id1", "SMR_S1", "", "", "");
        assert_eq!(find_device(&[disk.clone()], &record).map(|d| d.name.clone()), Some("sda".to_string()));

        let record_by_dm = Record::new("OTHER", "", "SMR_S1", "", "", "");
        assert!(find_device(&[disk], &record_by_dm).is_none());
    }

    #[test]
    fn mapping_active_requires_dm_match() {
        let device = BlockDevice {
            name: "dm-0".into(),
            size_bytes: 1,
            model: String::new(),
            serial: String::new(),
            id: String::new(),
            zoned: Some("host-managed".into()),
            dm_name: Some("SMR_S1".into()),
            dm_uuid: Some("CRYPT-zoned".into()),
            holders: vec![],
            slaves: vec!["sda".into()],
            mounts: vec![],
            fstype: None,
            major_minor: Some("254:0".into()),
        };
        let active = Record::new("S1", "", "SMR_S1", "", "", "");
        assert!(mapping_active(&[device.clone()], &active));
        let inactive = Record::new("S1", "", "SMR_OTHER", "", "", "");
        assert!(!mapping_active(&[device], &inactive));
    }

    #[test]
    fn mounted_paths_ignores_other_disks() {
        let disk = BlockDevice {
            name: "dm-0".into(),
            size_bytes: 1,
            model: String::new(),
            serial: "S1".into(),
            id: String::new(),
            zoned: Some("host-managed".into()),
            dm_name: Some("SMR_S1".into()),
            dm_uuid: Some("CRYPT-zoned".into()),
            holders: vec![],
            slaves: vec![],
            mounts: vec!["/vol00".into()],
            fstype: Some("btrfs".into()),
            major_minor: None,
        };
        let other = Record::new("S2", "", "SMR_S2", "", "", "");
        assert!(mounted_paths(&[disk.clone()], &other).is_empty());
        let record = Record::new("S1", "", "SMR_S1", "", "", "");
        assert_eq!(mounted_paths(&[disk], &record), vec!["/vol00".to_string()]);
    }
}
