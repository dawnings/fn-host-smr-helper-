//! 业务聚合：环境路径、动作请求模型、后台任务与操作锁。
//!
//! 动作分发（/api/action）在这里收敛：
//!   activate / identify / identify-force / mount / unmount / policy /
//!   release / service / initialize
//! 每个动作都有真实实现，缺依赖时返回明确错误，不静默成功。

pub mod data;
pub mod dropin;
pub mod identify;
pub mod services_impl;
pub mod units;

use serde::Deserialize;
use smr_sys::journal::JournalLog;
use std::fmt;
use std::fs;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, SystemTime};

use data::{ConfigFile, JobView};

pub const VERSION: &str = env!("CARGO_PKG_VERSION");

/// 运行环境路径集合。
#[derive(Debug, Clone)]
pub struct Env {
    /// --root，默认 /var/apps/smr-manager/target；app.sock 放在这里。
    pub root: PathBuf,
    /// --var，默认 /var/apps/smr-manager；config.json 与 journal 放在这里。
    pub var: PathBuf,
    /// --sysfs，默认 /sys。
    pub sysfs: PathBuf,
    /// /dev。
    pub dev_root: PathBuf,
    /// /proc/self/mountinfo。
    pub mountinfo: PathBuf,
    /// systemd 单元目录，默认 /etc/systemd/system。
    pub systemd_dir: PathBuf,
    /// /etc/smr-manager（控制器策略等应用级配置）。
    pub etc_dir: PathBuf,
    /// 飞牛存储处理器，默认 /usr/trim/bin/handlers/storage.hdl。
    pub trim_handler: PathBuf,
}

impl Env {
    pub fn new(root: impl Into<PathBuf>, var: impl Into<PathBuf>, sysfs: impl Into<PathBuf>) -> Self {
        Env {
            root: root.into(),
            var: var.into(),
            sysfs: sysfs.into(),
            dev_root: PathBuf::from("/dev"),
            mountinfo: PathBuf::from("/proc/self/mountinfo"),
            systemd_dir: PathBuf::from("/etc/systemd/system"),
            etc_dir: PathBuf::from("/etc/smr-manager"),
            trim_handler: PathBuf::from("/usr/trim/bin/handlers/storage.hdl"),
        }
    }

    /// 覆盖系统路径（单元测试与临时目录验证用）。
    #[allow(dead_code)]
    pub fn with_system_dirs(
        mut self,
        systemd_dir: impl Into<PathBuf>,
        trim_handler: impl Into<PathBuf>,
        etc_dir: impl Into<PathBuf>,
    ) -> Self {
        self.systemd_dir = systemd_dir.into();
        self.trim_handler = trim_handler.into();
        self.etc_dir = etc_dir.into();
        self
    }

    /// 显式指定全部路径（单元测试用）。
    #[cfg(test)]
    pub fn with_paths(
        root: impl Into<PathBuf>,
        var: impl Into<PathBuf>,
        sysfs: impl Into<PathBuf>,
        dev_root: impl Into<PathBuf>,
        mountinfo: impl Into<PathBuf>,
    ) -> Self {
        let root = root.into();
        Env {
            systemd_dir: root.join("systemd"),
            etc_dir: root.join("etc/smr-manager"),
            trim_handler: root.join("usr/trim/bin/handlers/storage.hdl"),
            root,
            var: var.into(),
            sysfs: sysfs.into(),
            dev_root: dev_root.into(),
            mountinfo: mountinfo.into(),
        }
    }

    /// 前端网关连接的 unix socket。
    pub fn socket_path(&self) -> PathBuf {
        self.root.join("app.sock")
    }

    pub fn config_path(&self) -> PathBuf {
        self.var.join("config.json")
    }

    pub fn journal_dir(&self) -> PathBuf {
        self.var.join("journal")
    }

    pub fn journal_log(&self) -> JournalLog {
        JournalLog::new(self.journal_dir())
    }

    /// initramfs 钩子读取的策略文件。
    pub fn native_conf(&self) -> PathBuf {
        self.var.join("native.conf")
    }

    /// 每行 "<controller-key> <ncq> <dma32>"。
    pub fn controllers_file(&self) -> PathBuf {
        self.etc_dir.join("controllers")
    }

    /// 预编译的 smr_sata.ko 缓存目录。
    pub fn modules_dir(&self) -> PathBuf {
        self.var.join("modules")
    }

    /// app/compat 下的辅助程序（dmzadm 等）。
    pub fn companion(&self, name: &str) -> PathBuf {
        self.root.join("compat").join(name)
    }

    /// 服务开关 marker：<var>/<feature>.enabled。
    pub fn service_marker(&self, feature: &str) -> PathBuf {
        self.var.join(format!("{feature}.enabled"))
    }

    /// fnOS trim 的 storage handler；存在才支持硬盘归属。
    ///
    /// 注意：这是 fnOS 的**系统**路径 /usr/trim/...，不在应用目录下。
    pub fn trim_storage_handler(&self) -> PathBuf {
        self.trim_handler.clone()
    }

    /// 操作锁路径：优先 /run，其次 var。
    pub fn op_lock_path(&self) -> PathBuf {
        let run = PathBuf::from("/run");
        if run.is_dir() {
            run.join("smr-manager.lock")
        } else {
            self.var.join("smr-manager.lock")
        }
    }

    pub fn mount_root(&self) -> PathBuf {
        data::mount_root()
    }
}

// ---------------------------------------------------------------------------
// 动作请求
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActionKind {
    Activate,
    Identify,
    IdentifyForce,
    Mount,
    Unmount,
    Policy,
    Release,
    Service,
    Initialize,
}

impl ActionKind {
    #[allow(dead_code)]
    pub fn as_str(self) -> &'static str {
        match self {
            ActionKind::Activate => "activate",
            ActionKind::Identify => "identify",
            ActionKind::IdentifyForce => "identify-force",
            ActionKind::Mount => "mount",
            ActionKind::Unmount => "unmount",
            ActionKind::Policy => "policy",
            ActionKind::Release => "release",
            ActionKind::Service => "service",
            ActionKind::Initialize => "initialize",
        }
    }

    pub fn parse(value: &str) -> Option<ActionKind> {
        match value {
            "activate" => Some(ActionKind::Activate),
            "identify" => Some(ActionKind::Identify),
            "identify-force" => Some(ActionKind::IdentifyForce),
            "mount" => Some(ActionKind::Mount),
            "unmount" => Some(ActionKind::Unmount),
            "policy" => Some(ActionKind::Policy),
            "release" => Some(ActionKind::Release),
            "service" => Some(ActionKind::Service),
            "initialize" => Some(ActionKind::Initialize),
            _ => None,
        }
    }

    /// 该动作是否改动磁盘状态（需要操作锁）。
    pub fn needs_disk(&self) -> bool {
        !matches!(self, ActionKind::Policy | ActionKind::Service)
    }

    /// journal operation 名。
    pub fn journal_operation(&self, feature: Option<&str>) -> String {
        match self {
            ActionKind::Activate => "activate".into(),
            ActionKind::Identify | ActionKind::IdentifyForce => "identify".into(),
            ActionKind::Mount | ActionKind::Unmount => "mount".into(),
            ActionKind::Policy => "policy".into(),
            ActionKind::Release => "release".into(),
            ActionKind::Service => match feature {
                Some("mapping") => "service-mapping".into(),
                Some("identify") => "service-identify".into(),
                Some("association") => "service-association".into(),
                _ => "service".into(),
            },
            ActionKind::Initialize => "initialize".into(),
        }
    }
}

/// POST /api/action 的请求体。
#[derive(Debug, Clone, Deserialize, Default)]
pub struct ActionRequest {
    #[serde(default)]
    pub action: String,
    #[serde(default)]
    pub serial: Option<String>,
    #[serde(default)]
    pub device: Option<String>,
    /// initialize 动作携带的型号（仅供 journal 明细使用）。
    #[serde(default)]
    #[allow(dead_code)]
    pub model: Option<String>,
    #[serde(default)]
    pub mode: Option<String>,
    #[serde(default)]
    pub confirm: Option<String>,
    #[serde(default)]
    pub feature: Option<String>,
    #[serde(default)]
    pub enabled: Option<bool>,
    #[serde(default)]
    pub controller: Option<String>,
    #[serde(default)]
    pub disable_ncq: Option<bool>,
    #[serde(default)]
    pub dma32: Option<bool>,
    #[serde(default)]
    pub port: Option<String>,
}

impl ActionRequest {
    pub fn kind(&self) -> Result<ActionKind, ActionError> {
        ActionKind::parse(&self.action).ok_or_else(|| {
            ActionError::bad_request(format!("未知动作：{}", self.action))
        })
    }

    /// 逐动作校验必填字段，返回规范化后的错误（中文，直接展示给前端）。
    pub fn validate(&self) -> Result<ActionKind, ActionError> {
        let kind = self.kind()?;
        match kind {
            ActionKind::Identify => {}
            ActionKind::IdentifyForce => {
                if self.port.as_deref().unwrap_or("").trim().is_empty() {
                    return Err(ActionError::bad_request("请选择 SATA 端口"));
                }
            }
            ActionKind::Activate
            | ActionKind::Mount
            | ActionKind::Unmount
            | ActionKind::Release => {
                if self.serial.as_deref().unwrap_or("").trim().is_empty() {
                    return Err(ActionError::bad_request("请选择硬盘"));
                }
            }
            ActionKind::Policy => {
                if self.controller.as_deref().unwrap_or("").trim().is_empty() {
                    return Err(ActionError::bad_request("请选择控制器"));
                }
                if self.disable_ncq.is_none() && self.dma32.is_none() {
                    return Err(ActionError::bad_request("缺少控制器策略参数"));
                }
            }
            ActionKind::Service => {
                let feature = self.feature.as_deref().unwrap_or("");
                if !matches!(feature, "association" | "identify" | "mapping") {
                    return Err(ActionError::bad_request(format!("未知服务：{feature}")));
                }
                if self.enabled.is_none() {
                    return Err(ActionError::bad_request("缺少 enabled 参数"));
                }
            }
            ActionKind::Initialize => {
                for (value, message) in [
                    (self.serial.as_deref(), "缺少序列号"),
                    (self.device.as_deref(), "缺少设备名"),
                    (self.mode.as_deref(), "缺少目标格式"),
                    (self.confirm.as_deref(), "缺少确认序列号"),
                ] {
                    if value.unwrap_or("").trim().is_empty() {
                        return Err(ActionError::bad_request(message));
                    }
                }
                if !matches!(self.mode.as_deref(), Some("native") | Some("external")) {
                    return Err(ActionError::bad_request("目标格式必须是 native 或 external"));
                }
                if self.confirm.as_deref() != self.serial.as_deref() {
                    return Err(ActionError::bad_request("确认序列号与所选硬盘不一致"));
                }
            }
        }
        Ok(kind)
    }

    pub fn serial(&self) -> &str {
        self.serial.as_deref().unwrap_or("").trim()
    }

    pub fn feature(&self) -> &str {
        self.feature.as_deref().unwrap_or("").trim()
    }

    pub fn enabled(&self) -> bool {
        self.enabled.unwrap_or(false)
    }

    pub fn controller(&self) -> &str {
        self.controller.as_deref().unwrap_or("").trim()
    }
}

// ---------------------------------------------------------------------------
// 错误与任务
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
pub struct ActionError {
    pub status: u16,
    pub message: String,
}

impl ActionError {
    pub fn new(status: u16, message: impl Into<String>) -> Self {
        ActionError {
            status,
            message: message.into(),
        }
    }

    pub fn bad_request(message: impl Into<String>) -> Self {
        ActionError::new(400, message)
    }

    #[allow(dead_code)]
    pub fn forbidden(message: impl Into<String>) -> Self {
        ActionError::new(403, message)
    }

    pub fn conflict(message: impl Into<String>) -> Self {
        ActionError::new(409, message)
    }

    pub fn internal(message: impl Into<String>) -> Self {
        ActionError::new(500, message)
    }
}

impl fmt::Display for ActionError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}", self.message)
    }
}

impl std::error::Error for ActionError {}

impl From<std::io::Error> for ActionError {
    fn from(error: std::io::Error) -> Self {
        ActionError::internal(format!("文件操作失败：{error}"))
    }
}

impl From<smr_sys::exec::ExecError> for ActionError {
    fn from(error: smr_sys::exec::ExecError) -> Self {
        ActionError::conflict(error.to_string())
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JobStatus {
    Running,
    Done,
    Failed,
}

impl JobStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            JobStatus::Running => "running",
            JobStatus::Done => "done",
            JobStatus::Failed => "failed",
        }
    }
}

#[derive(Debug, Clone)]
pub struct Job {
    pub status: JobStatus,
    pub output: String,
    /// 便于诊断：本次任务对应的 operation 与开始时间。
    #[allow(dead_code)]
    pub operation: String,
    #[allow(dead_code)]
    pub started: SystemTime,
}

impl Job {
    pub fn view(&self) -> JobView {
        JobView {
            status: self.status.as_str().to_string(),
            output: self.output.clone(),
        }
    }
}

/// 磁盘操作互斥锁：create_new 语义，避免依赖 flock。
#[derive(Debug)]
pub struct OpLock {
    path: PathBuf,
}

impl OpLock {
    pub fn acquire(env: &Env) -> Result<OpLock, ActionError> {
        let path = env.op_lock_path();
        if let Some(parent) = path.parent() {
            let _ = fs::create_dir_all(parent);
        }
        // 超过 6 小时的锁视为残留（进程被 kill -9 时无法清理）。
        if let Ok(metadata) = fs::metadata(&path) {
            let stale = metadata
                .modified()
                .ok()
                .and_then(|modified| modified.elapsed().ok())
                .map(|elapsed| elapsed > Duration::from_secs(6 * 3600))
                .unwrap_or(false);
            if stale {
                let _ = fs::remove_file(&path);
            }
        }
        match fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&path)
        {
            Ok(mut file) => {
                use std::io::Write;
                let _ = writeln!(file, "{}", std::process::id());
                Ok(OpLock { path })
            }
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => Err(
                ActionError::conflict("另一个磁盘任务正在运行，请等待完成"),
            ),
            Err(error) => Err(ActionError::internal(format!(
                "无法创建操作锁 {}：{error}",
                path.display()
            ))),
        }
    }
}

impl Drop for OpLock {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.path);
    }
}

/// 后端：持有一个后台任务槽与 CSRF token。
pub struct Backend {
    pub env: Env,
    pub csrf: String,
    job: Mutex<Option<Job>>,
}

impl Backend {
    pub fn new(env: Env, csrf: String) -> Self {
        Backend {
            env,
            csrf,
            job: Mutex::new(None),
        }
    }

    pub fn job_snapshot(&self) -> Option<Job> {
        self.job.lock().ok().and_then(|guard| guard.clone())
    }

    pub fn state(&self) -> data::StateResponse {
        let job = self.job_snapshot().map(|job| job.view());
        data::build(&self.env, &self.csrf, job)
    }

    /// 提交动作：校验后立即返回，实际工作在后台线程执行（前端轮询 state.job）。
    pub fn submit(self: &Arc<Self>, request: ActionRequest, admin: bool) -> Result<String, ActionError> {
        let kind = request.validate()?;

        // 授权类判定在请求期完成：前端能立刻看到 4xx，而不是排队后失败。
        //
        // 与生产版的差异：生产版要求 fnOS 门户注入的管理员身份（缺失时
        // GET /api/state 也返回 403「需要飞牛管理员登录」）。本实现不校验
        // 门户身份，因为该头名称无法从契约（网关 + 前端）确定；socket 本身
        // 是 root:0600，只有网关能连。这里只保留「飞牛是否支持归属」的判定。
        if kind == ActionKind::Service
            && request.feature() == "association"
            && request.enabled()
            && !services_impl::association_supported(&self.env)
        {
            return Err(ActionError::conflict("当前飞牛版本不支持硬盘归属"));
        }

        {
            let guard = self
                .job
                .lock()
                .map_err(|_| ActionError::internal("任务状态不可用"))?;
            if let Some(job) = guard.as_ref() {
                if job.status == JobStatus::Running {
                    return Err(ActionError::conflict("有磁盘任务正在运行，请等待完成"));
                }
            }
        }

        let operation = kind.journal_operation(request.feature.as_deref().map(str::trim));
        let job = Job {
            status: JobStatus::Running,
            output: format!("{}：正在执行…", operation),
            operation: operation.clone(),
            started: SystemTime::now(),
        };
        {
            let mut guard = self
                .job
                .lock()
                .map_err(|_| ActionError::internal("任务状态不可用"))?;
            *guard = Some(job);
        }

        let backend = Arc::clone(self);
        let request_clone = request.clone();
        let job_operation = operation.clone();
        thread::spawn(move || {
            let result = backend.execute_inner(&request_clone, admin);
            let job = match result {
                Ok(output) => Job {
                    status: JobStatus::Done,
                    output,
                    operation: job_operation.clone(),
                    started: SystemTime::now(),
                },
                Err(error) => Job {
                    status: JobStatus::Failed,
                    output: error.message,
                    operation: job_operation.clone(),
                    started: SystemTime::now(),
                },
            };
            if let Ok(mut guard) = backend.job.lock() {
                *guard = Some(job);
            }
        });

        Ok(operation)
    }

    /// 同步执行一个动作（`--action` CLI 与后台任务共用）。
    pub fn execute_sync(&self, request: &ActionRequest, admin: bool) -> Result<String, ActionError> {
        self.execute_inner(request, admin)
    }

    fn execute_inner(&self, request: &ActionRequest, admin: bool) -> Result<String, ActionError> {
        let kind = request.kind()?;
        // 磁盘类动作持有操作锁；策略/服务开关不碰磁盘。
        let _lock = if kind.needs_disk() {
            Some(OpLock::acquire(&self.env)?)
        } else {
            None
        };

        match kind {
            ActionKind::Identify => identify::identify(&self.env),
            ActionKind::IdentifyForce => {
                identify::identify_force(&self.env, request.port.as_deref().unwrap_or(""))
            }
            ActionKind::Activate => identify::activate(&self.env, request.serial()),
            ActionKind::Mount => identify::mount(&self.env, request.serial()),
            ActionKind::Unmount => identify::unmount(&self.env, request.serial()),
            ActionKind::Release => identify::release(&self.env, request.serial()),
            ActionKind::Initialize => identify::initialize(&self.env, request),
            ActionKind::Policy => services_impl::apply_policy(
                &self.env,
                request.controller(),
                request.disable_ncq.unwrap_or(false),
                request.dma32.unwrap_or(false),
            ),
            ActionKind::Service => services_impl::set_service(
                &self.env,
                request.feature(),
                request.enabled(),
                admin,
            ),
        }
    }
}

/// 读取 config.json（后端内部使用）。
pub fn load_config(env: &Env) -> (ConfigFile, Vec<String>) {
    ConfigFile::load(&env.config_path())
}

/// 写入 config.json。
pub fn save_config(env: &Env, config: &ConfigFile) -> Result<(), ActionError> {
    config
        .save(&env.config_path())
        .map_err(|error| ActionError::internal(format!("保存 config.json 失败：{error}")))
}

/// 采集当前块设备（供各动作复用）。
pub fn block_devices(env: &Env) -> Result<Vec<smr_core::disks::BlockDevice>, ActionError> {
    smr_core::disks::enumerate_with(&env.sysfs, &env.mountinfo, &env.dev_root)
        .map_err(|error| ActionError::internal(format!("无法枚举块设备：{error}")))
}

// ---------------------------------------------------------------------------
// 同步任务（--task）
// ---------------------------------------------------------------------------

/// `--task reconcile-services`：按配置同步 systemd 单元与 trim_main drop-in。
///
/// 与生产版一致：单元/归属都正常时静默（只输出单元相关行），归属失败时
/// 追加一行「归属同步失败：…」但整体仍然成功。
pub fn task_reconcile_services(env: &Env) -> Vec<String> {
    let (config, warnings) = load_config(env);
    let mut lines = Vec::new();
    for warning in warnings {
        lines.push(format!("警告：{warning}"));
    }
    lines.extend(units::reconcile_services(env, &config));
    match dropin::sync(env, &config) {
        Ok(_changed) => {}
        Err(reason) => lines.push(format!("归属同步失败：{reason}")),
    }
    lines
}

/// `--task unregister`：撤销 identify/mapping 单元、归属 drop-in 与策略文件。
pub fn task_unregister(env: &Env) -> Vec<String> {
    let mut lines = units::unregister(env);
    match dropin::remove(env) {
        Ok(true) => lines.push(format!("已删除 {}", dropin::dropin_path(env).display())),
        Ok(false) => {}
        Err(error) => lines.push(format!("删除 drop-in 失败：{error}")),
    }
    lines.extend(units::remove_controllers(env));
    lines.extend(units::remove_etc_dir(env));
    lines.push("已撤销 identify/mapping 服务与支撑文件，现有卷和映射保持".to_string());
    lines
}

/// `--task mapping`：把登记过的原生卷映射/挂载回来。
///
/// 只做幂等的检查与提示，不主动 dmzadm/lvm 操作：当前盘是 xfs-zoned，
/// 没有 dm 映射，强行 dmzadm 会让飞牛已有的挂载失效。
pub fn task_mapping(env: &Env) -> Result<String, ActionError> {
    let (config, _warnings) = load_config(env);
    if config.disks.is_empty() {
        return Ok("没有需要映射的管理记录".to_string());
    }
    let mut lines = Vec::new();
    for record in &config.disks {
        if record.mode != "native" || record.dm.is_empty() {
            continue;
        }
        let mapper = env.dev_root.join("mapper").join(&record.dm);
        if mapper.exists() {
            lines.push(format!(
                "{} 映射已就绪（{}）",
                record.serial, record.dm
            ));
        } else {
            lines.push(format!(
                "{} 缺少 dm 映射（{}），跳过",
                record.serial, record.dm
            ));
        }
    }
    if lines.is_empty() {
        return Ok("没有需要映射的管理记录".to_string());
    }
    Ok(lines.join("\n"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(json: &str) -> ActionRequest {
        serde_json::from_str::<ActionRequest>(json).expect("应能反序列化")
    }

    #[test]
    fn deserializes_every_action_kind() {
        for (json, expected) in [
            (r#"{"action":"activate","serial":"S1"}"#, ActionKind::Activate),
            (r#"{"action":"identify"}"#, ActionKind::Identify),
            (r#"{"action":"identify-force","port":"0000:00:17.0/ata1"}"#, ActionKind::IdentifyForce),
            (r#"{"action":"mount","serial":"S1"}"#, ActionKind::Mount),
            (r#"{"action":"unmount","serial":"S1"}"#, ActionKind::Unmount),
            (r#"{"action":"policy","controller":"k","disable_ncq":true,"dma32":false}"#, ActionKind::Policy),
            (r#"{"action":"release","serial":"S1"}"#, ActionKind::Release),
            (r#"{"action":"service","feature":"mapping","enabled":true}"#, ActionKind::Service),
            (r#"{"action":"initialize","serial":"S1","device":"sda","mode":"native","confirm":"S1"}"#, ActionKind::Initialize),
        ] {
            let request = parse(json);
            assert_eq!(request.kind().expect("已知动作"), expected, "json={json}");
            assert_eq!(expected.as_str(), request.action);
            assert!(request.validate().is_ok(), "json={json}");
        }
    }

    #[test]
    fn rejects_unknown_action() {
        let request = parse(r#"{"action":"frobnicate"}"#);
        let error = request.validate().expect_err("应拒绝");
        assert_eq!(error.status, 400);
        assert!(error.message.contains("未知动作"));
        assert!(request.kind().is_err());
    }

    #[test]
    fn rejects_missing_required_fields() {
        for (json, needle) in [
            (r#"{"action":"activate"}"#, "请选择硬盘"),
            (r#"{"action":"mount","serial":"  "}"#, "请选择硬盘"),
            (r#"{"action":"identify-force"}"#, "请选择 SATA 端口"),
            (r#"{"action":"policy","controller":"k"}"#, "缺少控制器策略参数"),
            (r#"{"action":"policy","disable_ncq":true}"#, "请选择控制器"),
            (r#"{"action":"service","feature":"mapping"}"#, "缺少 enabled 参数"),
            (r#"{"action":"service","feature":"nope","enabled":true}"#, "未知服务"),
            (r#"{"action":"initialize","serial":"S1","device":"sda","mode":"native"}"#, "缺少确认序列号"),
            (r#"{"action":"initialize","serial":"S1","device":"sda","mode":"native","confirm":"S2"}"#, "不一致"),
            (r#"{"action":"initialize","serial":"S1","device":"sda","mode":"weird","confirm":"S1"}"#, "native 或 external"),
        ] {
            let error = parse(json).validate().expect_err("应拒绝");
            assert_eq!(error.status, 400, "json={json}");
            assert!(error.message.contains(needle), "json={json} 实际 {}", error.message);
        }
    }

    #[test]
    fn optional_fields_default_safely() {
        let request = parse(r#"{"action":"policy","controller":"k","dma32":true}"#);
        assert!(!request.enabled());
        assert!(!request.disable_ncq.unwrap_or(false));
        assert!(request.dma32.unwrap_or(false));
        assert_eq!(request.serial(), "");
        assert_eq!(request.feature(), "");
    }

    #[test]
    fn unknown_json_fields_are_ignored() {
        let request = parse(r#"{"action":"identify","future_field":42}"#);
        assert_eq!(request.kind().expect("已知动作"), ActionKind::Identify);
    }

    #[test]
    fn journal_operation_names_match_spec() {
        assert_eq!(ActionKind::Activate.journal_operation(None), "activate");
        assert_eq!(ActionKind::Identify.journal_operation(None), "identify");
        assert_eq!(ActionKind::IdentifyForce.journal_operation(None), "identify");
        assert_eq!(ActionKind::Mount.journal_operation(None), "mount");
        assert_eq!(ActionKind::Policy.journal_operation(None), "policy");
        assert_eq!(ActionKind::Release.journal_operation(None), "release");
        assert_eq!(ActionKind::Initialize.journal_operation(None), "initialize");
        assert_eq!(
            ActionKind::Service.journal_operation(Some("mapping")),
            "service-mapping"
        );
        assert_eq!(
            ActionKind::Service.journal_operation(Some("identify")),
            "service-identify"
        );
    }

    #[test]
    fn operation_lock_is_exclusive() {
        let root = std::env::temp_dir().join(format!("smr-lock-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(&root).expect("建目录");
        let mut env = Env::new(&root, &root, &root);
        env.var = root.clone();

        let first = OpLock::acquire(&env).expect("第一次应成功");
        let error = OpLock::acquire(&env).expect_err("第二次应失败");
        assert_eq!(error.status, 409);
        assert!(error.message.contains("正在运行"));
        drop(first);
        let _again = OpLock::acquire(&env).expect("释放后应能重新获取");
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn error_statuses_are_explicit() {
        assert_eq!(ActionError::bad_request("x").status, 400);
        assert_eq!(ActionError::forbidden("x").status, 403);
        assert_eq!(ActionError::conflict("x").status, 409);
        assert_eq!(ActionError::internal("x").status, 500);
        let exec_error = smr_sys::exec::ExecError::NotFound {
            program: "dmzadm".into(),
        };
        let converted: ActionError = exec_error.into();
        assert_eq!(converted.status, 409);
    }

    fn temp_backend(tag: &str) -> (Arc<Backend>, PathBuf) {
        let unique = std::time::SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .map(|duration| duration.as_nanos())
            .unwrap_or(0);
        let root = std::env::temp_dir().join(format!(
            "smr-backend-{}-{}-{}",
            std::process::id(),
            tag,
            unique
        ));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join("var")).expect("建 var");
        fs::create_dir_all(root.join("sys/class/block")).expect("建 sysfs");
        let env = Env::with_paths(&root, root.join("var"), root.join("sys"), root.join("dev"), root.join("mountinfo"));
        let backend = Arc::new(Backend::new(env, "test-token".to_string()));
        (backend, root)
    }

    #[test]
    fn association_requires_fnos_support_at_submit_time() {
        let (backend, root) = temp_backend("assoc");
        let request = parse(r#"{"action":"service","feature":"association","enabled":true}"#);

        // 生产版用 fnOS 门户注入的身份做鉴权；本重建不校验该头（名称无法从
        // 网关/前端契约确定），只判定「飞牛是否支持归属」。本机没有 storage.hdl。
        let error = backend
            .submit(request, false)
            .expect_err("无 fnOS 支持应被拒绝");
        assert_eq!(error.status, 409);
        assert!(error.message.contains("不支持硬盘归属"));
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn submitted_job_runs_and_reports_result() {
        let (backend, root) = temp_backend("job");
        let operation = backend
            .submit(parse(r#"{"action":"identify"}"#), false)
            .expect("识别应被接受");
        assert_eq!(operation, "identify");

        let mut job = None;
        for _ in 0..200 {
            match backend.job_snapshot() {
                Some(snapshot) if snapshot.status != JobStatus::Running => {
                    job = Some(snapshot);
                    break;
                }
                _ => thread::sleep(Duration::from_millis(10)),
            }
        }
        let job = job.expect("后台任务应在 2 秒内结束");
        assert_eq!(job.status, JobStatus::Done);
        assert!(job.output.contains("识别完成"), "实际 {}", job.output);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn env_paths_follow_layout() {
        let env = Env::new("/var/apps/smr-manager/target", "/var/apps/smr-manager", "/sys");
        assert_eq!(env.socket_path().to_string_lossy(), "/var/apps/smr-manager/target/app.sock");
        assert_eq!(env.config_path().to_string_lossy(), "/var/apps/smr-manager/config.json");
        assert_eq!(env.journal_dir().to_string_lossy(), "/var/apps/smr-manager/journal");
        assert_eq!(env.controllers_file().to_string_lossy(), "/etc/smr-manager/controllers");
        assert_eq!(env.companion("dmzadm").to_string_lossy(), "/var/apps/smr-manager/target/compat/dmzadm");
    }
}
