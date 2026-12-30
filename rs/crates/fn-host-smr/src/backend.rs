//! 只读硬盘枚举和应用自身的运行状态。
pub mod data;
use serde::Deserialize;
use serde_json::{json, Value};
use std::path::PathBuf;
use std::sync::Mutex;
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

/// 运行环境路径集合。
#[derive(Debug, Clone)]
pub struct Env {
    /// --root，默认 /var/apps/smr-manager/target；app.sock 放在这里。
    pub root: PathBuf,
    /// --var，默认 /var/apps/smr-manager；volumes.json 与 journal 放在这里。
    pub var: PathBuf,
    /// --sysfs，默认 /sys。
    pub sysfs: PathBuf,
    /// /dev。
    pub dev_root: PathBuf,
    /// /proc/self/mountinfo。
    pub mountinfo: PathBuf,
}

impl Env {
    pub fn new(
        root: impl Into<PathBuf>,
        var: impl Into<PathBuf>,
        sysfs: impl Into<PathBuf>,
    ) -> Self {
        Env {
            root: root.into(),
            var: var.into(),
            sysfs: sysfs.into(),
            dev_root: PathBuf::from("/dev"),
            mountinfo: PathBuf::from("/proc/self/mountinfo"),
        }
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
}
#[derive(Deserialize)]
pub struct ActionRequest {
    action: String,
}
pub struct ActionError {
    pub status: u16,
    pub message: String,
}
pub struct Backend {
    pub env: Env,
    pub csrf: String,
    job: Mutex<Option<Value>>,
}
impl Backend {
    pub fn new(env: Env, csrf: String) -> Self {
        Self {
            env,
            csrf,
            job: Mutex::new(None),
        }
    }
    pub fn state(&self) -> Value {
        let (disks, error) = match data::scan(&self.env) {
            Ok(disks) => (disks, None),
            Err(e) => (vec![], Some(e.to_string())),
        };
        json!({"version":VERSION,"csrf":self.csrf,"dependencies":data::dependencies(&self.env),
   "disks":disks,"job":*self.job.lock().unwrap(),"error":error})
    }
    pub fn submit(&self, req: ActionRequest, _admin: bool) -> Result<&'static str, ActionError> {
        if req.action != "identify" {
            return Err(ActionError {
                status: 400,
                message: "不支持该操作".into(),
            });
        }
        let disks = data::scan(&self.env).map_err(|e| ActionError {
            status: 500,
            message: e.to_string(),
        })?;
        *self.job.lock().unwrap() = Some(
            json!({"status":"done","output":format!("系统已识别 {} 块 HM-SMR 硬盘",disks.len())}),
        );
        Ok("identify")
    }
}
