//! state 数据组装：把 sysfs 事实 + config.json 记录合并成 /api/state 响应。
//!
//! 字段契约同时满足两处来源：
//!   * RECOVERY-SPEC.md 第 3 节（serial/id/dm/vg/uuid/mode/state/
//!     block-device-present/storage-driver-without-block-device/host-managed/busy/error/selected）
//!   * app/www/app.js 实际消费的键（name/model/size/format/mounts/managed/
//!     mapping_active/vg_active、controllers[].identity/ports/policy、
//!     services、config.disks、job.status/output）

use serde::{Deserialize, Serialize};
use smr_core::disks::{self, BlockDevice, LvmVolume};
use smr_core::hardware;
use smr_core::presence;
use smr_sys::exec;
use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};

pub const SCHEMA_VERSION: u32 = 1;
/// 外置空间挂载点（与 fnOS 约定一致），可用环境变量覆盖以便测试。
pub const DEFAULT_MOUNT_ROOT: &str = "/vol00";

// ---------------------------------------------------------------------------
// config.json —— 4 个字段，与二进制里的 "struct ConfigFile with 4 elements" 一致
// ---------------------------------------------------------------------------

fn default_schema_version() -> u32 {
    SCHEMA_VERSION
}

fn default_identify() -> bool {
    true
}

fn default_mapping() -> bool {
    true
}

/// services{association,identify,mapping}。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Services {
    #[serde(default)]
    pub association: bool,
    #[serde(default = "default_identify")]
    pub identify: bool,
    #[serde(default = "default_mapping")]
    pub mapping: bool,
}

impl Default for Services {
    fn default() -> Self {
        Services {
            association: false,
            identify: default_identify(),
            mapping: default_mapping(),
        }
    }
}

impl Services {
    pub fn set(&mut self, feature: &str, enabled: bool) -> bool {
        match feature {
            "association" => self.association = enabled,
            "identify" => self.identify = enabled,
            "mapping" => self.mapping = enabled,
            _ => return false,
        }
        true
    }
}

/// 已登记硬盘记录："struct Record with 6 elements"。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Record {
    pub serial: String,
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub dm: String,
    #[serde(default)]
    pub vg: String,
    #[serde(default)]
    pub uuid: String,
    /// native（飞牛原生）或 external（外置挂载）。
    #[serde(default)]
    pub mode: String,
}

impl Record {
    pub fn new(serial: &str, id: &str, dm: &str, vg: &str, uuid: &str, mode: &str) -> Self {
        Record {
            serial: serial.to_string(),
            id: id.to_string(),
            dm: dm.to_string(),
            vg: vg.to_string(),
            uuid: uuid.to_string(),
            mode: mode.to_string(),
        }
    }
}

/// 控制器策略。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
pub struct ControllerPolicy {
    #[serde(default)]
    pub disable_ncq: bool,
    #[serde(default)]
    pub dma32: bool,
}

/// config.json 主体。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ConfigFile {
    #[serde(default = "default_schema_version")]
    pub schema_version: u32,
    #[serde(default)]
    pub services: Services,
    #[serde(default)]
    pub disks: Vec<Record>,
    #[serde(default)]
    pub controllers: BTreeMap<String, ControllerPolicy>,
}

impl Default for ConfigFile {
    fn default() -> Self {
        ConfigFile {
            schema_version: SCHEMA_VERSION,
            services: Services::default(),
            disks: Vec::new(),
            controllers: BTreeMap::new(),
        }
    }
}

impl ConfigFile {
    /// 读取 config.json；文件缺失或损坏时返回默认配置并附带告警。
    pub fn load(path: &Path) -> (ConfigFile, Vec<String>) {
        let mut warnings = Vec::new();
        match fs::read_to_string(path) {
            Ok(text) => match serde_json::from_str::<ConfigFile>(&text) {
                Ok(config) => (config, warnings),
                Err(error) => {
                    warnings.push(format!(
                        "config.json 解析失败（{}），已使用默认配置",
                        error
                    ));
                    (ConfigFile::default(), warnings)
                }
            },
            Err(error) => {
                if error.kind() != std::io::ErrorKind::NotFound {
                    warnings.push(format!("config.json 读取失败：{error}"));
                }
                (ConfigFile::default(), warnings)
            }
        }
    }

    /// 原子写入 config.json（0600）。
    pub fn save(&self, path: &Path) -> std::io::Result<()> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let mut text = serde_json::to_string_pretty(self)
            .map_err(|error| std::io::Error::new(std::io::ErrorKind::InvalidData, error))?;
        text.push('\n');
        smr_sys::journal::write_atomic(path, &text)
    }

    pub fn record(&self, serial: &str) -> Option<&Record> {
        self.disks.iter().find(|record| record.serial == serial)
    }

    pub fn upsert(&mut self, record: Record) {
        self.disks.retain(|item| item.serial != record.serial);
        self.disks.push(record);
        self.disks.sort_by(|left, right| left.serial.cmp(&right.serial));
    }

    pub fn remove(&mut self, serial: &str) -> bool {
        let before = self.disks.len();
        self.disks.retain(|item| item.serial != serial);
        before != self.disks.len()
    }

    pub fn policy(&self, identity: &str) -> ControllerPolicy {
        self.controllers.get(identity).copied().unwrap_or_default()
    }
}

fn error_text(error: impl std::fmt::Display) -> String {
    error.to_string()
}

// ---------------------------------------------------------------------------
// /api/state 响应
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize)]
pub struct DependencyItem {
    pub name: String,
    /// hard | compat
    pub category: String,
    pub ok: bool,
    pub suggestion: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct Dependencies {
    pub kernel: String,
    pub items: Vec<DependencyItem>,
    pub hard_ok: bool,
    pub compat_ok: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct PortView {
    pub name: String,
    pub ata: String,
    pub index: i32,
    pub occupied: bool,
    pub disks: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct ControllerView {
    pub identity: String,
    pub driver: String,
    pub address: String,
    pub note: Option<String>,
    pub ports: Vec<PortView>,
    pub policy: ControllerPolicy,
    pub policy_supported: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct DiskView {
    // --- 规格第 3 节的键 ---
    pub serial: String,
    pub id: String,
    #[serde(rename = "dm")]
    pub dm: Option<String>,
    #[serde(rename = "vg")]
    pub vg: Option<String>,
    pub uuid: Option<String>,
    pub mode: Option<String>,
    pub state: String,
    #[serde(rename = "block-device-present")]
    pub block_device_present: bool,
    #[serde(rename = "storage-driver-without-block-device")]
    pub storage_driver_without_block_device: bool,
    #[serde(rename = "host-managed")]
    pub host_managed: bool,
    pub busy: bool,
    pub error: Option<String>,
    pub selected: bool,
    // --- 前端 app.js 消费的键 ---
    pub name: String,
    pub model: String,
    pub size: u64,
    pub format: String,
    pub mounts: Vec<String>,
    pub managed: Option<ManagedView>,
    pub mapping_active: bool,
    pub vg_active: bool,
    // --- volumes.json 里的卷记录（外置卷 / 飞牛原生空间）---
    #[serde(skip_serializing_if = "Option::is_none")]
    pub volume: Option<VolumeView>,
}

/// volumes.json 的一个卷记录。
///
/// 编译后端只认识 dm-zoned + LVM，看不到裸盘 zoned 卷和 fnos-xfs 卷；前端
/// app.js 的 volumeRecordOf(disk) 依赖这个字段渲染「管理方式/文件系统/挂载点」。
/// 少了它，已挂载的卷只会显示「未确定 / 未登记」。
#[derive(Debug, Clone, Serialize)]
pub struct VolumeView {
    pub mode: String,
    pub mountpoint: String,
    #[serde(rename = "mount_id")]
    pub mount_id: Option<u64>,
    #[serde(skip_serializing_if = "String::is_empty")]
    pub dm: String,
    #[serde(skip_serializing_if = "String::is_empty")]
    pub uuid: String,
    /// mounted | missing
    pub state: String,
    pub device_exists: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub message: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct ManagedView {
    pub mode: String,
    pub dm: String,
    pub vg: String,
    pub uuid: String,
    pub id: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct JobView {
    pub status: String,
    pub output: String,
}

/// 从 sysfs 真实读到的 LVM 逻辑卷。
#[derive(Debug, Clone, Serialize)]
pub struct LvmView {
    pub vg: String,
    pub lv: String,
    pub dm: String,
}

impl From<&LvmVolume> for LvmView {
    fn from(volume: &LvmVolume) -> Self {
        LvmView {
            vg: volume.vg.clone(),
            lv: volume.lv.clone(),
            dm: volume.dm_name.clone(),
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct ConfigView {
    pub schema_version: u32,
    pub services: Services,
    pub disks: Vec<Record>,
    pub controllers: BTreeMap<String, ControllerPolicy>,
}

#[derive(Debug, Clone, Serialize)]
pub struct StateResponse {
    pub csrf: String,
    pub version: String,
    pub services: Services,
    pub association_supported: bool,
    pub dependencies: Dependencies,
    pub controllers: Vec<ControllerView>,
    /// 规格第 3 节里的旧键，与 controllers 内容相同（兼容两种读法）。
    #[serde(rename = "controller-options")]
    pub controller_options: Vec<ControllerView>,
    pub disks: Vec<DiskView>,
    /// 当前活动逻辑卷（来自 sysfs dm/uuid + dm/name，不依赖 lvs）。
    pub lvm: Vec<LvmView>,
    pub config: ConfigView,
    pub job: Option<JobView>,
    pub warnings: Vec<String>,
    pub error: Option<String>,
}

/// 依赖自检的工具表：(命令, 分级, 补齐建议)。
///
/// 分级只有两种，`--check-deps` 的退出码只看 `hard`：
///
/// * hard：缺任一项就拒绝安装/升级（appcenter 会回滚）；
/// * compat：缺了只是兼容能力降级，警告级别的 `[compat]` 提示，rc 仍为 0。
///
/// gcc / make / ld 必须在 compat 这一档：兼容层的三个 .so 是目标机现场编译的，
/// 缺工具链只会让归属、成员盘与 trimacl 失效；磁盘格式化与管理照常可用，
/// 因此它们绝不能进 hard，否则一台没装编译器的机器就装不上包了。
/// 这张表放在函数外，单元测试才能钉住"编译器不在 hard 档"。
pub const DEP_CHECKS: &[(&str, &str, &str)] = &[
    ("dmsetup", "hard", "安装 dmsetup（device-mapper）"),
    ("pvs", "hard", "安装 lvm2"),
    ("lsblk", "hard", "安装 util-linux"),
    ("blkid", "compat", "安装 util-linux（blkid）"),
    ("vgchange", "compat", "安装 lvm2"),
    ("mount", "compat", "安装 util-linux"),
    ("umount", "compat", "安装 util-linux"),
    ("mkfs.btrfs", "compat", "安装 btrfs-progs"),
    ("modprobe", "compat", "安装 kmod"),
    ("insmod", "compat", "安装 kmod"),
    ("rmmod", "compat", "安装 kmod"),
    ("udevadm", "compat", "安装 systemd/udev"),
    (
        "gcc",
        "compat",
        "安装 gcc，用于编译兼容层 .so（归属/成员盘/trimacl）；可在设置页「一键补齐依赖」",
    ),
    (
        "make",
        "compat",
        "安装 make，用于编译兼容层 .so 与源码兜底；可在设置页「一键补齐依赖」",
    ),
    (
        "ld",
        "compat",
        "安装 binutils（ld），gcc 链接兼容层 .so 需要它；可在设置页「一键补齐依赖」",
    ),
];

/// 兼容层编译工具链的命令名。集中在这里，测试与 `--check-deps` 用同一份。
pub const COMPAT_TOOLCHAIN: &[&str] = &["gcc", "make", "ld"];

/// 依赖自检：与二进制里的 --deps-* 参数对应。
pub fn dependencies(env: &crate::backend::Env) -> Dependencies {
    let kernel = smr_sys::probe::kernel_release();
    let checks = DEP_CHECKS;

    let mut items: Vec<DependencyItem> = checks
        .iter()
        .map(|(name, category, suggestion)| DependencyItem {
            name: (*name).to_string(),
            category: (*category).to_string(),
            ok: exec::has(name),
            suggestion: Some((*suggestion).to_string()),
        })
        .collect();

    let btf = smr_sys::probe::btf_available(&env.sysfs);
    items.push(DependencyItem {
        name: "btf:vmlinux".to_string(),
        category: "compat".to_string(),
        ok: btf,
        suggestion: Some("内核需开启 CONFIG_DEBUG_INFO_BTF=y".to_string()),
    });

    let mut hard_ok = true;
    let mut compat_ok = true;
    for item in &items {
        if !item.ok {
            if item.category == "hard" {
                hard_ok = false;
            } else {
                compat_ok = false;
            }
        }
    }

    Dependencies {
        kernel,
        items,
        hard_ok,
        compat_ok,
    }
}

/// 硬盘归属功能是否受支持：需要 fnOS trim 的 storage handler。
pub fn association_supported(env: &crate::backend::Env) -> bool {
    env.trim_storage_handler().is_file() || env.var.join("association.enabled").is_file()
}

/// 组装 /api/state。
pub fn build(
    env: &crate::backend::Env,
    csrf: &str,
    job: Option<JobView>,
) -> StateResponse {
    let mut warnings = Vec::new();
    let (config, config_warnings) = ConfigFile::load(&env.config_path());
    warnings.extend(config_warnings);

    let block_devices = match disks::enumerate_with(&env.sysfs, &env.mountinfo, &env.dev_root) {
        Ok(devices) => devices,
        Err(error) => {
            warnings.push(format!(
                "无法枚举块设备（{}）：{}",
                env.sysfs.display(),
                error_text(error)
            ));
            Vec::new()
        }
    };

    let controllers = hardware::enumerate(&env.sysfs);
    let services = effective_services(env, &config);
    let dependencies = dependencies(env);

    let mut disks = build_disks(&config, &block_devices);
    attach_volumes(&mut disks, env);
    let lvm: Vec<LvmView> = disks::lvm_volumes(&block_devices)
        .iter()
        .map(LvmView::from)
        .collect();
    let controller_views = controllers
        .iter()
        .map(|controller| ControllerView {
            identity: controller.identity.clone(),
            driver: controller.driver.clone(),
            address: controller.address.clone(),
            note: controller.note.clone(),
            ports: controller
                .ports
                .iter()
                .map(|port| PortView {
                    name: port.id.clone(),
                    ata: port.ata.clone(),
                    index: port.index,
                    occupied: port.occupied,
                    disks: port.devices.clone(),
                })
                .collect(),
            policy: config.policy(&controller.identity),
            policy_supported: controller.policy_supported(),
        })
        .collect::<Vec<_>>();

    if !association_supported(env) {
        warnings.push(
            "当前飞牛版本不支持硬盘归属（未找到 trim storage handler）".to_string(),
        );
    }

    StateResponse {
        csrf: csrf.to_string(),
        version: crate::backend::VERSION.to_string(),
        services,
        association_supported: association_supported(env),
        dependencies,
        controllers: controller_views.clone(),
        controller_options: controller_views,
        disks,
        lvm,
        config: ConfigView {
            schema_version: config.schema_version,
            services: config.services.clone(),
            disks: config.disks.clone(),
            controllers: config.controllers.clone(),
        },
        job,
        warnings,
        error: None,
    }
}

/// 服务开关：marker 文件优先，其次 config.json。
fn effective_services(env: &crate::backend::Env, config: &ConfigFile) -> Services {
    let mut services = config.services.clone();
    for feature in ["association", "identify", "mapping"] {
        if env.service_marker(feature).is_file() {
            services.set(feature, true);
        }
    }
    services
}


/// 读 <var>/volumes.json。文件不存在或格式不对时返回空表：一台没格式化过任何
/// 卷的机器本来就没有这个文件，这不是错误。
fn load_volumes(env: &crate::backend::Env) -> Vec<(String, serde_json::Value)> {
    let path = env.var.join("volumes.json");
    let Ok(text) = fs::read_to_string(&path) else {
        return Vec::new();
    };
    match serde_json::from_str::<serde_json::Value>(&text) {
        // volumes.json 以序列号为键：fnos-xfs 的记录里没有 id/serial 字段，
        // 键是唯一可靠的归属依据。
        Ok(serde_json::Value::Object(map)) => map.into_iter().collect(),
        _ => Vec::new(),
    }
}

/// 一条卷记录是否就是这块盘。
///
/// volumes.json 的记录由 Python 侧写入，字段并不总是齐全：adopt 出来的记录只有
/// id/mode/mountpoint/uuid，没有 serial 也没有 dm。所以按三个口径依次比对，命中
/// 任意一个即可；都比不上就不认，绝不按顺序或 id 号猜。
fn volume_matches(key: &str, record: &serde_json::Value, view: &DiskView) -> bool {
    if !key.is_empty() && !view.serial.is_empty() && key == view.serial {
        return true;
    }
    let field = |key: &str| record.get(key).and_then(|value| value.as_str()).unwrap_or("");
    let id = field("id");
    if !id.is_empty() && !view.id.is_empty() && id == view.id {
        return true;
    }
    let serial = field("serial");
    if !serial.is_empty() && !view.serial.is_empty() && serial == view.serial {
        return true;
    }
    let dm = field("dm");
    if !dm.is_empty() {
        if let Some(view_dm) = view.dm.as_deref() {
            if dm == view_dm {
                return true;
            }
        }
    }
    // 兜底：by-id 路径以 _<serial> 结尾。
    let view_serial = view.serial.as_str();
    !view_serial.is_empty() && id.ends_with(&format!("_{view_serial}"))
}


/// 挂载点当前是否真的挂着。
///
/// fnos-xfs 的 XFS 在 dm-linear 上，裸盘的 mounts 是空的，只有 dm 那条
/// /proc/self/mounts 记录。所以不能只看某个 BlockDevice 的 mounts。
fn mount_point_active(mountpoint: &str) -> bool {
    if mountpoint.is_empty() {
        return false;
    }
    let Ok(text) = fs::read_to_string("/proc/self/mounts") else {
        return false;
    };
    text.lines().any(|line| {
        line.split_whitespace()
            .nth(1)
            .map(|target| unescape_mount_field(target) == mountpoint)
            .unwrap_or(false)
    })
}

/// /proc/self/mounts 会把空格等字符按八进制转义（空格是 \040）。
/// 挂载点里带空格的卷（例如 "HGST HSH721414ALE6M0"）不还原就永远比不中。
fn unescape_mount_field(field: &str) -> String {
    let bytes = field.as_bytes();
    let mut out = String::with_capacity(field.len());
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] == 0x5c && index + 3 < bytes.len() {
            let digits = &field[index + 1..index + 4];
            if digits.bytes().all(|byte| (b'0'..=b'7').contains(&byte)) {
                if let Ok(value) = u8::from_str_radix(digits, 8) {
                    out.push(value as char);
                    index += 4;
                    continue;
                }
            }
        }
        let ch = field[index..].chars().next().unwrap_or(' ');
        out.push(ch);
        index += ch.len_utf8();
    }
    out
}

fn attach_volumes(views: &mut [DiskView], env: &crate::backend::Env) {
    let records = load_volumes(env);
    if records.is_empty() {
        return;
    }
    for view in views.iter_mut() {
        let Some((_, record)) = records
            .iter()
            .find(|(key, record)| volume_matches(key, record, view))
        else {
            continue;
        };
        let field = |key: &str| {
            record
                .get(key)
                .and_then(|value| value.as_str())
                .unwrap_or("")
                .to_string()
        };
        let mode = field("mode");
        let mountpoint = field("mountpoint");
        let mounted = mount_point_active(&mountpoint);
        let state = if mounted { "mounted" } else { "missing" };
        let message = if mounted {
            None
        } else {
            Some(format!("卷记录里记的挂载点 {} 当前没有挂上", mountpoint))
        };
        // 让 modeOf() 也有值：后端不认识这两类卷，模式只能从卷记录来。
        if !mode.is_empty() && view.mode.is_none() {
            view.mode = Some(mode.clone());
        }
        view.volume = Some(VolumeView {
            mode,
            mountpoint,
            mount_id: record.get("mount_id").and_then(|value| value.as_u64()),
            dm: field("dm"),
            uuid: field("uuid"),
            state: state.to_string(),
            device_exists: view.block_device_present,
            message,
        });
    }
}

fn build_disks(config: &ConfigFile, block_devices: &[BlockDevice]) -> Vec<DiskView> {
    let mut views = Vec::new();
    let mut used: Vec<&str> = Vec::new();

    for record in &config.disks {
        let device = block_devices
            .iter()
            .find(|device| !device.serial.is_empty() && device.serial == record.serial)
            .or_else(|| {
                block_devices
                    .iter()
                    .find(|device| device.id == record.id && !record.id.is_empty())
            })
            .or_else(|| {
                block_devices.iter().find(|device| {
                    !record.dm.is_empty() && device.dm_name.as_deref() == Some(record.dm.as_str())
                })
            });
        if let Some(device) = device {
            used.push(device.name.as_str());
        }
        views.push(disk_view(Some(record), device, block_devices));
    }

    for device in block_devices {
        if used.contains(&device.name.as_str()) {
            continue;
        }
        // 只把 host-managed 盘和 dm-zoned 映射暴露给前端，避免把系统盘列出来。
        let is_mapping = device.dm_name.as_deref().map(|name| name.starts_with("SMR_")).unwrap_or(false);
        // 本应用给 fnos-xfs 建的 dm-linear 叫 trim_<uuid>-0，它继承了下层 SMR 盘的
        // host-managed，会被误当成一块独立的物理盘（序列号为空）。这块盘已经由
        // 它下面那张真实盘 + volumes.json 记录表示，这里跳过。
        let is_app_linear = device
            .dm_name
            .as_deref()
            .map(|name| name.starts_with("trim_"))
            .unwrap_or(false);
        if is_app_linear {
            continue;
        }
        if !device.is_host_managed() && !is_mapping {
            continue;
        }
        views.push(disk_view(None, Some(device), block_devices));
    }

    views.sort_by(|left, right| left.serial.cmp(&right.serial));
    views
}

fn disk_view(
    record: Option<&Record>,
    device: Option<&BlockDevice>,
    block_devices: &[BlockDevice],
) -> DiskView {
    let serial = record
        .map(|record| record.serial.clone())
        .or_else(|| device.map(|device| device.serial.clone()))
        .unwrap_or_default();
    let id = record
        .map(|record| record.id.clone())
        .filter(|value| !value.is_empty())
        .or_else(|| device.map(|device| device.id.clone()))
        .unwrap_or_default();
    let name = device.map(|device| device.name.clone()).unwrap_or_default();
    let model = device.map(|device| device.model.clone()).unwrap_or_default();
    let size = device.map(|device| device.size_bytes).unwrap_or(0);
    let mounts = device.map(|device| device.mounts.clone()).unwrap_or_default();
    let zoned = device.and_then(|device| device.zoned.clone());
    let host_managed = presence::host_managed(zoned.as_deref());
    let present = device.is_some();

    let state = if present {
        presence::evaluate(true, zoned.as_deref(), false, false).state
    } else {
        "missing".to_string()
    };

    let mapping_active = match record {
        Some(record) if !record.dm.is_empty() => device
            .map(|device| device.dm_name.as_deref() == Some(record.dm.as_str()))
            .unwrap_or(false),
        _ => false,
    };
    // 卷组是否真的处于活动状态：看 sysfs 里有没有该 VG 的逻辑卷。
    let vg_active = record
        .map(|record| !record.vg.is_empty() && disks::vg_active(block_devices, &record.vg))
        .unwrap_or(false);

    let format = match record {
        Some(record) if !record.mode.is_empty() => record.mode.clone(),
        _ => {
            let mounted = device.map(|device| device.is_mounted()).unwrap_or(false);
            let has_fs = device.map(|device| device.fstype.is_some()).unwrap_or(false);
            if mounted || has_fs {
                "other".to_string()
            } else {
                "unmapped".to_string()
            }
        }
    };

    let busy = device
        .map(|device| device.is_mounted() || !device.holders.is_empty())
        .unwrap_or(false);

    DiskView {
        serial,
        id,
        dm: record.map(|record| record.dm.clone()).filter(|value| !value.is_empty()),
        vg: record.map(|record| record.vg.clone()).filter(|value| !value.is_empty()),
        uuid: record.map(|record| record.uuid.clone()).filter(|value| !value.is_empty()),
        mode: record.map(|record| record.mode.clone()).filter(|value| !value.is_empty()),
        state,
        volume: None,
        block_device_present: present,
        storage_driver_without_block_device: !present,
        host_managed,
        busy,
        error: None,
        selected: false,
        name,
        model,
        size,
        format,
        mounts,
        managed: record.map(|record| ManagedView {
            mode: record.mode.clone(),
            dm: record.dm.clone(),
            vg: record.vg.clone(),
            uuid: record.uuid.clone(),
            id: record.id.clone(),
        }),
        mapping_active,
        vg_active,
    }
}

/// 外置空间挂载点。
pub fn mount_root() -> PathBuf {
    match std::env::var("SMR_MOUNT_ROOT") {
        Ok(value) if !value.trim().is_empty() => PathBuf::from(value.trim()),
        _ => PathBuf::from(DEFAULT_MOUNT_ROOT),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    fn sample_controller() -> ControllerView {
        ControllerView {
            identity: "8086|a352|8086|a352|0000:00:17.0".into(),
            driver: "ahci".into(),
            address: "0000:00:17.0".into(),
            note: None,
            ports: vec![PortView {
                name: "0000:00:17.0/ata1".into(),
                ata: "ata1".into(),
                index: 0,
                occupied: true,
                disks: vec!["sda".into()],
            }],
            policy: ControllerPolicy {
                disable_ncq: true,
                dma32: false,
            },
            policy_supported: true,
        }
    }

    fn sample_disk() -> DiskView {
        DiskView {
            serial: "W501ABCD".into(),
            id: "/dev/disk/by-id/ata-ST4000NM000A_W501ABCD".into(),
            dm: Some("SMR_W501ABCD".into()),
            vg: Some("trim_1".into()),
            uuid: Some("8b0c0a5a".into()),
            mode: Some("native".into()),
            state: "host-managed".into(),
            block_device_present: true,
            storage_driver_without_block_device: false,
            host_managed: true,
            busy: false,
            error: None,
            selected: false,
            name: "sda".into(),
            model: "ST4000NM000A".into(),
            size: 4_000_787_030_016,
            format: "native".into(),
            mounts: vec!["/vol1".into()],
            managed: Some(ManagedView {
                mode: "native".into(),
                dm: "SMR_W501ABCD".into(),
                vg: "trim_1".into(),
                uuid: "8b0c0a5a".into(),
                id: "/dev/disk/by-id/ata-ST4000NM000A_W501ABCD".into(),
            }),
            mapping_active: true,
            vg_active: true,
            volume: None,
        }
    }

    fn sample_state() -> StateResponse {
        StateResponse {
            csrf: "0123456789abcdef0123456789abcdef".into(),
            version: "0.1.19".into(),
            services: Services::default(),
            association_supported: true,
            dependencies: Dependencies {
                kernel: "6.18.18.c1274-trim".into(),
                items: vec![DependencyItem {
                    name: "dmsetup".into(),
                    category: "hard".into(),
                    ok: true,
                    suggestion: None,
                }],
                hard_ok: true,
                compat_ok: true,
            },
            controllers: vec![sample_controller()],
            controller_options: vec![sample_controller()],
            disks: vec![sample_disk()],
            lvm: vec![LvmView {
                vg: "trim_1".into(),
                lv: "0".into(),
                dm: "trim_1-0".into(),
            }],
            config: ConfigView {
                schema_version: SCHEMA_VERSION,
                services: Services::default(),
                disks: vec![Record::new(
                    "W501ABCD",
                    "/dev/disk/by-id/ata-ST4000NM000A_W501ABCD",
                    "SMR_W501ABCD",
                    "trim_1",
                    "8b0c0a5a",
                    "native",
                )],
                controllers: BTreeMap::new(),
            },
            job: None,
            warnings: Vec::new(),
            error: None,
        }
    }

    #[test]
    fn state_json_has_frontend_and_spec_keys() {
        let value = serde_json::to_value(sample_state()).expect("可序列化");
        let object = value.as_object().expect("应为对象");

        for key in [
            "csrf",
            "version",
            "services",
            "association_supported",
            "dependencies",
            "controllers",
            "controller-options",
            "disks",
            "lvm",
            "config",
            "warnings",
        ] {
            assert!(object.contains_key(key), "state 缺少顶层键 {key}");
        }
        assert_eq!(object["services"]["identify"], Value::Bool(true));
        assert_eq!(object["services"]["mapping"], Value::Bool(true));
        assert_eq!(object["services"]["association"], Value::Bool(false));
        assert_eq!(
            object["controllers"].as_array().unwrap().len(),
            object["controller-options"].as_array().unwrap().len()
        );

        let disk = &object["disks"][0];
        for key in [
            "serial",
            "id",
            "dm",
            "vg",
            "uuid",
            "mode",
            "state",
            "block-device-present",
            "storage-driver-without-block-device",
            "host-managed",
            "busy",
            "error",
            "selected",
            "name",
            "model",
            "size",
            "format",
            "mounts",
            "managed",
            "mapping_active",
            "vg_active",
        ] {
            assert!(disk.get(key).is_some(), "disk 缺少键 {key}");
        }
        assert_eq!(disk["block-device-present"], Value::Bool(true));
        assert_eq!(disk["host-managed"], Value::Bool(true));
        assert_eq!(disk["managed"]["mode"], Value::String("native".into()));

        let controller = &object["controllers"][0];
        for key in [
            "identity",
            "driver",
            "address",
            "ports",
            "policy",
            "policy_supported",
        ] {
            assert!(controller.get(key).is_some(), "controller 缺少键 {key}");
        }
        assert_eq!(controller["policy"]["disable_ncq"], Value::Bool(true));
        assert_eq!(controller["ports"][0]["disks"][0], Value::String("sda".into()));

        assert!(object["config"]["disks"].is_array());
        assert_eq!(object["lvm"][0]["vg"], Value::String("trim_1".into()));
        assert_eq!(object["lvm"][0]["dm"], Value::String("trim_1-0".into()));
    }

    #[test]
    fn config_roundtrip_and_defaults() {
        let mut config = ConfigFile::default();
        assert_eq!(config.schema_version, SCHEMA_VERSION);
        assert!(config.services.identify && config.services.mapping);
        assert!(!config.services.association);

        config.upsert(Record::new("S1", "id1", "SMR_S1", "", "", "external"));
        config.upsert(Record::new("S1", "id1", "SMR_S1", "trim_x", "", "native"));
        assert_eq!(config.disks.len(), 1, "同一序列号应被覆盖");
        assert_eq!(config.disks[0].mode, "native");

        config
            .controllers
            .insert("k".into(), ControllerPolicy { disable_ncq: true, dma32: true });
        config.services.set("association", true);

        let text = serde_json::to_string(&config).expect("序列化");
        let mut parsed: ConfigFile = serde_json::from_str(&text).expect("反序列化");
        assert_eq!(parsed, config);
        assert_eq!(parsed.policy("k").dma32, true);
        assert!(parsed.remove("S1"));
        assert!(!parsed.remove("S1"));
    }

    #[test]
    fn config_tolerates_missing_sections() {
        let parsed: ConfigFile = serde_json::from_str("{}").expect("空对象");
        assert_eq!(parsed.schema_version, SCHEMA_VERSION);
        assert!(parsed.disks.is_empty());
        assert!(parsed.controllers.is_empty());

        let parsed: ConfigFile =
            serde_json::from_str(r#"{"disks":[{"serial":"X"}]}"#).expect("缺字段");
        assert_eq!(parsed.disks.len(), 1);
        assert_eq!(parsed.disks[0].dm, "");
    }

    #[test]
    fn config_load_reports_corruption() {
        let root = std::env::temp_dir().join(format!("smr-config-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(&root).expect("建目录");
        let path = root.join("config.json");
        let (config, warnings) = ConfigFile::load(&path);
        assert!(warnings.is_empty(), "文件缺失不应告警");
        assert!(config.disks.is_empty());

        fs::write(&path, "{ not json").expect("写");
        let (config, warnings) = ConfigFile::load(&path);
        assert_eq!(warnings.len(), 1);
        assert!(config.disks.is_empty());

        fs::write(&path, r#"{"schema_version":1,"disks":[{"serial":"A"}]}"#).expect("写");
        let (config, warnings) = ConfigFile::load(&path);
        assert!(warnings.is_empty());
        assert_eq!(config.disks[0].serial, "A");
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn missing_device_is_marked_missing() {
        let record = Record::new("NOPE", "", "SMR_NOPE", "", "", "external");
        let config = ConfigFile {
            disks: vec![record],
            ..ConfigFile::default()
        };
        let views = build_disks(&config, &[]);
        assert_eq!(views.len(), 1);
        let view = &views[0];
        assert!(!view.block_device_present);
        assert_eq!(view.state, "missing");
        assert_eq!(view.serial, "NOPE");
        assert!(view.managed.is_some());
        assert!(!view.mapping_active);
    }

    #[test]
    fn mount_root_can_be_overridden() {
        std::env::set_var("SMR_MOUNT_ROOT", "/tmp/smr-mount-test");
        assert_eq!(mount_root(), PathBuf::from("/tmp/smr-mount-test"));
        std::env::remove_var("SMR_MOUNT_ROOT");
        assert_eq!(mount_root(), PathBuf::from(DEFAULT_MOUNT_ROOT));
    }

    /// 编译兼容层的工具链必须留在 compat 档。
    ///
    /// 一台没装 gcc 的机器上，归到 hard 就意味着 FPK 装不上（appcenter 回滚），
    /// 而这几个工具只影响兼容层：归属、成员盘与 trimacl 失效，格式化照常可用。
    /// 这条测试把"不会有人顺手把它们挪进 hard"钉住。
    #[test]
    fn compiler_toolchain_is_compat_not_hard() {
        for name in COMPAT_TOOLCHAIN {
            let row = DEP_CHECKS
                .iter()
                .find(|(tool, _, _)| tool == name)
                .unwrap_or_else(|| panic!("依赖表里缺少 {name}"));
            assert_eq!(
                row.1, "compat",
                "{name} 只能是 compat：缺编译器不能让 FPK 安装失败"
            );
            assert!(
                !row.2.is_empty(),
                "{name} 需要一句人能看懂的补齐建议"
            );
            assert!(
                row.2.contains("一键补齐依赖"),
                "{name} 的建议要指向设置页的一键补齐：{}",
                row.2
            );
        }
    }

    /// hard 档就是运维必须修好的那几项；rc 只看它。
    #[test]
    fn hard_tier_is_only_the_mandatory_tools() {
        let hard: Vec<&str> = DEP_CHECKS
            .iter()
            .filter(|(_, category, _)| *category == "hard")
            .map(|(name, _, _)| *name)
            .collect();
        assert_eq!(hard, vec!["dmsetup", "pvs", "lsblk"], "hard 档被改动了：{hard:?}");
        for name in COMPAT_TOOLCHAIN {
            assert!(!hard.contains(name), "{name} 不能进 hard 档");
        }
    }
}
