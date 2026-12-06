//! 操作日志（journal）落盘。
//!
//! 规格（RECOVERY-SPEC.md 第 5 节）：
//!   目录  <var>/journal/
//!   文件名 <op>-<serial|id>-<epoch>-<seq>.json
//!   字段  id, operation, state(done|failed|running), step(int),
//!         detail(string), error(null|string), updated(RFC3339 UTC)
//! 另有 identify-attempts.json：{ boot_id, counts: { "<controller>|ataN": n } }

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

/// journal 状态。序列化后与规格完全一致：running / done / failed。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum JournalState {
    Running,
    Done,
    Failed,
}

impl JournalState {
    pub fn as_str(self) -> &'static str {
        match self {
            JournalState::Running => "running",
            JournalState::Done => "done",
            JournalState::Failed => "failed",
        }
    }
}

/// 单条 journal 记录。二进制里是 "struct Journal with 7 elements"，
/// 与下面的 7 个字段一一对应。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Journal {
    pub id: String,
    pub operation: String,
    pub state: JournalState,
    pub step: u32,
    pub detail: String,
    pub error: Option<String>,
    pub updated: String,
}

/// 当前 epoch 秒。
pub fn now_epoch() -> i64 {
    epoch_seconds(SystemTime::now())
}

pub fn epoch_seconds(time: SystemTime) -> i64 {
    match time.duration_since(UNIX_EPOCH) {
        Ok(duration) => duration.as_secs() as i64,
        Err(_) => 0,
    }
}

/// 把 SystemTime 格式化成 RFC3339 UTC（如 2026-12-04T03:04:05Z），不引第三方库。
pub fn rfc3339(time: SystemTime) -> String {
    let seconds = epoch_seconds(time);
    let days = seconds.div_euclid(86_400);
    let rest = seconds.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}Z",
        year,
        month,
        day,
        rest / 3600,
        (rest % 3600) / 60,
        rest % 60
    )
}

pub fn now_rfc3339() -> String {
    rfc3339(SystemTime::now())
}

/// Howard Hinnant 的 civil_from_days 算法（公历，1970-01-01 起算）。
fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let year = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    let year = if month <= 2 { year + 1 } else { year };
    (year, month, day)
}

/// 文件名中的 subject 只能包含安全字符，其余替换为下划线并截断到 64 字符。
pub fn sanitize_subject(subject: &str) -> String {
    let mut out = String::with_capacity(subject.len());
    for ch in subject.chars() {
        let safe = ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '+' | '-');
        out.push(if safe { ch } else { '_' });
        if out.len() >= 64 {
            break;
        }
    }
    if out.is_empty() {
        out.push_str("unknown");
    }
    out
}

/// 生成 journal 文件名：<op>-<subject>-<epoch>-<seq>.json
pub fn file_name(operation: &str, subject: &str, epoch: i64, seq: u32) -> String {
    format!(
        "{}-{}-{}-{}.json",
        sanitize_subject(operation),
        sanitize_subject(subject),
        epoch,
        seq
    )
}

/// 从文件名解析 (epoch, seq)。无法解析时返回 None。
pub fn parse_suffix(file_name: &str) -> Option<(i64, u32)> {
    let stem = file_name.strip_suffix(".json")?;
    let mut parts = stem.rsplitn(3, '-');
    let seq = parts.next()?.parse::<u32>().ok()?;
    let epoch = parts.next()?.parse::<i64>().ok()?;
    parts.next()?;
    Some((epoch, seq))
}

/// 原子写文件：先写 .tmp，chmod 0600，再 rename。
pub fn write_atomic(path: &Path, contents: &str) -> io::Result<()> {
    let temporary = path.with_extension("tmp");
    fs::write(&temporary, contents)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = fs::Permissions::from_mode(0o600);
        let _ = fs::set_permissions(&temporary, mode);
    }
    fs::rename(&temporary, path)
}

/// 一个 journal 目录。
#[derive(Debug, Clone)]
pub struct JournalLog {
    dir: PathBuf,
}

impl JournalLog {
    pub fn new(dir: impl Into<PathBuf>) -> Self {
        JournalLog { dir: dir.into() }
    }

    pub fn dir(&self) -> &Path {
        &self.dir
    }

    /// 创建目录（0700）。
    pub fn ensure(&self) -> io::Result<()> {
        fs::create_dir_all(&self.dir)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::Permissions::from_mode(0o700);
            let _ = fs::set_permissions(&self.dir, mode);
        }
        Ok(())
    }

    /// 同一 operation+subject+epoch 下的下一个序号。
    pub fn next_seq(&self, operation: &str, subject: &str, epoch: i64) -> io::Result<u32> {
        let prefix = format!(
            "{}-{}-{}-",
            sanitize_subject(operation),
            sanitize_subject(subject),
            epoch
        );
        let mut max: Option<u32> = None;
        if self.dir.is_dir() {
            for entry in fs::read_dir(&self.dir)? {
                let entry = entry?;
                let name = entry.file_name();
                let name = name.to_string_lossy();
                if !name.starts_with(&prefix) {
                    continue;
                }
                if let Some(rest) = name.strip_prefix(&prefix) {
                    if let Some(seq) = rest
                        .strip_suffix(".json")
                        .and_then(|value| value.parse::<u32>().ok())
                    {
                        max = Some(match max {
                            Some(current) if current > seq => current,
                            _ => seq,
                        });
                    }
                }
            }
        }
        Ok(max.map(|value| value + 1).unwrap_or(0))
    }

    /// 写入（或覆盖）一条 journal 记录，文件名取 record.id。
    pub fn write(&self, record: &Journal) -> io::Result<PathBuf> {
        self.ensure()?;
        let path = self.dir.join(format!("{}.json", record.id));
        let mut text = serde_json::to_string_pretty(record)
            .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
        text.push('\n');
        write_atomic(&path, &text)?;
        Ok(path)
    }

    /// 开始一条 running 记录。
    pub fn begin(&self, operation: &str, subject: &str, detail: &str) -> io::Result<Entry> {
        self.ensure()?;
        let epoch = now_epoch();
        let seq = self.next_seq(operation, subject, epoch)?;
        let subject = sanitize_subject(subject);
        let operation = sanitize_subject(operation);
        let record = Journal {
            id: format!("{}-{}-{}-{}", operation, subject, epoch, seq),
            operation,
            state: JournalState::Running,
            step: 0,
            detail: detail.to_string(),
            error: None,
            updated: now_rfc3339(),
        };
        let path = self.dir.join(format!("{}.json", record.id));
        let entry = Entry {
            log: self.clone(),
            path,
            record,
        };
        entry.flush()?;
        Ok(entry)
    }

    /// 列出全部 journal 文件。
    pub fn list(&self) -> io::Result<Vec<PathBuf>> {
        let mut files = Vec::new();
        if !self.dir.is_dir() {
            return Ok(files);
        }
        for entry in fs::read_dir(&self.dir)? {
            let entry = entry?;
            let path = entry.path();
            let name = entry.file_name();
            let name = name.to_string_lossy();
            // 这里要的是 journal 记录，不是目录里所有 json。目录里还放着
            // identify-attempts.json（boot_id + counts，没有 id 字段），按扩展名
            // 无脑收进来再当记录反序列化就会报 missing field id。
            // 只有 <op>-<subject>-<epoch>-<seq>.json 才算记录。
            if name.ends_with(".json") && parse_suffix(&name).is_some() {
                files.push(path);
            }
        }
        files.sort();
        Ok(files)
    }
}

/// 一条进行中的 journal；更新时覆盖同一文件。
#[derive(Debug)]
pub struct Entry {
    log: JournalLog,
    path: PathBuf,
    record: Journal,
}

impl Entry {
    pub fn record(&self) -> &Journal {
        &self.record
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    /// 更新状态/步骤/详情并立即落盘。
    pub fn update(
        &mut self,
        state: JournalState,
        step: u32,
        detail: &str,
        error: Option<String>,
    ) -> io::Result<PathBuf> {
        self.record.state = state;
        self.record.step = step;
        self.record.detail = detail.to_string();
        self.record.error = error;
        self.record.updated = now_rfc3339();
        self.flush()?;
        Ok(self.path.clone())
    }

    pub fn done(&mut self, step: u32, detail: &str) -> io::Result<PathBuf> {
        self.update(JournalState::Done, step, detail, None)
    }

    pub fn failed(&mut self, step: u32, detail: &str, error: String) -> io::Result<PathBuf> {
        self.update(JournalState::Failed, step, detail, Some(error))
    }

    fn flush(&self) -> io::Result<()> {
        self.log.write(&self.record).map(|_| ())
    }
}

/// identify-attempts.json：按 boot_id 记录每端口尝试次数。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Attempts {
    pub boot_id: String,
    pub counts: BTreeMap<String, u32>,
}

impl Default for Attempts {
    fn default() -> Self {
        Attempts {
            boot_id: String::new(),
            counts: BTreeMap::new(),
        }
    }
}

impl Attempts {
    pub const FILE_NAME: &'static str = "identify-attempts.json";

    /// 读取 <dir>/identify-attempts.json；boot_id 变化或文件损坏时重建。
    pub fn load(dir: &Path, boot_id: &str) -> Attempts {
        let path = dir.join(Self::FILE_NAME);
        let parsed = fs::read_to_string(&path)
            .ok()
            .and_then(|text| serde_json::from_str::<Attempts>(&text).ok());
        match parsed {
            Some(attempts) if attempts.boot_id == boot_id => attempts,
            _ => Attempts {
                boot_id: boot_id.to_string(),
                counts: BTreeMap::new(),
            },
        }
    }

    pub fn save(&self, dir: &Path) -> io::Result<()> {
        fs::create_dir_all(dir)?;
        let path = dir.join(Self::FILE_NAME);
        let mut text = serde_json::to_string_pretty(self)
            .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
        text.push('\n');
        write_atomic(&path, &text)
    }

    /// 计数 +1 并返回新值。
    pub fn record(&mut self, key: &str) -> u32 {
        let counter = self.counts.entry(key.to_string()).or_insert(0);
        *counter += 1;
        *counter
    }
}

/// 读取本次启动的 boot_id。
pub fn read_boot_id() -> String {
    read_boot_id_from(Path::new("/proc/sys/kernel/random/boot_id"))
        .unwrap_or_else(|| "unknown".to_string())
}

pub fn read_boot_id_from(path: &Path) -> Option<String> {
    let text = fs::read_to_string(path).ok()?;
    let trimmed = text.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed.to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU32, Ordering};
    use std::time::Duration;

    static COUNTER: AtomicU32 = AtomicU32::new(0);

    fn temp_dir(tag: &str) -> PathBuf {
        let unique = COUNTER.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!(
            "smr-journal-{}-{}-{}",
            std::process::id(),
            tag,
            unique
        ));
        let _ = fs::remove_dir_all(&path);
        fs::create_dir_all(&path).expect("创建临时目录");
        path
    }

    #[test]
    fn journal_file_name_matches_spec() {
        let name = file_name("activate", "S/N 12345", 1_769_000_000, 0);
        assert_eq!(name, "activate-S_N_12345-1769000000-0.json");
    }

    #[test]
    fn journal_file_name_sanitizes_and_limits_subject() {
        assert_eq!(sanitize_subject("a b/c:d"), "a_b_c_d");
        assert_eq!(sanitize_subject(""), "unknown");
        let long = "x".repeat(200);
        assert_eq!(sanitize_subject(&long).len(), 64);
        let name = file_name("service-mapping", "..", 1, 2);
        assert_eq!(name, "service-mapping-..-1-2.json");
    }

    #[test]
    fn parse_suffix_roundtrip() {
        let name = file_name("identify", "SERIAL-A", 1_769_000_123, 7);
        let parsed = parse_suffix(&name).expect("应能解析");
        assert_eq!(parsed, (1_769_000_123, 7));
        assert!(parse_suffix("garbage.json").is_none());
        assert!(parse_suffix("activate-SER-notanumber-0.json").is_none());
    }

    #[test]
    fn rfc3339_formats_known_instant() {
        let time = UNIX_EPOCH + Duration::from_secs(1_700_000_000);
        assert_eq!(rfc3339(time), "2023-11-14T22:13:20Z");
        assert_eq!(rfc3339(UNIX_EPOCH), "1970-01-01T00:00:00Z");
    }

    #[test]
    fn journal_has_exactly_seven_fields() {
        let record = Journal {
            id: "activate-SERIAL-1-0".into(),
            operation: "activate".into(),
            state: JournalState::Running,
            step: 0,
            detail: "开始".into(),
            error: None,
            updated: "2026-12-04T00:00:00Z".into(),
        };
        let value: serde_json::Value = serde_json::to_value(&record).expect("可序列化");
        let object = value.as_object().expect("应为对象");
        assert_eq!(object.len(), 7);
        for key in [
            "id", "operation", "state", "step", "detail", "error", "updated",
        ] {
            assert!(object.contains_key(key), "缺少字段 {key}");
        }
        assert_eq!(object["state"], serde_json::json!("running"));
        assert!(object["error"].is_null(), "error 为 None 时应是 null");
    }

    #[test]
    fn log_begin_and_update_roundtrip() {
        let dir = temp_dir("roundtrip");
        let log = JournalLog::new(dir.join("journal"));

        let mut entry = log.begin("activate", "SERIAL-1", "开始恢复映射").expect("创建");
        assert!(entry.path().exists(), "begin 之后文件应存在");
        let name = entry.path().file_name().unwrap().to_string_lossy().into_owned();
        assert!(name.starts_with("activate-SERIAL-1-"), "实际 {name}");
        assert!(name.ends_with("-0.json"), "实际 {name}");

        entry.done(1, "恢复完成").expect("更新");
        let text = fs::read_to_string(entry.path()).expect("读取");
        let parsed: Journal = serde_json::from_str(&text).expect("解析");
        assert_eq!(parsed.state, JournalState::Done);
        assert_eq!(parsed.step, 1);
        assert_eq!(parsed.detail, "恢复完成");
        assert!(parsed.error.is_none());
        assert!(parsed.updated.contains('T') && parsed.updated.ends_with('Z'));

        let files = log.list().expect("列出");
        assert_eq!(files.len(), 1);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn log_allocates_incrementing_sequence() {
        let dir = temp_dir("seq");
        let log = JournalLog::new(dir.join("journal"));
        log.ensure().expect("创建目录");

        let epoch = 1_769_000_000_i64;
        for seq in 0..3 {
            let record = Journal {
                id: format!("activate-SERIAL-2-{}-{}", epoch, seq),
                operation: "activate".into(),
                state: JournalState::Done,
                step: 1,
                detail: "x".into(),
                error: None,
                updated: now_rfc3339(),
            };
            let path = log.write(&record).expect("写入");
            assert!(path.exists());
        }
        assert_eq!(
            log.next_seq("activate", "SERIAL-2", epoch).expect("seq"),
            3
        );
        // 其它 operation 不受影响。
        assert_eq!(log.next_seq("release", "SERIAL-2", epoch).expect("seq"), 0);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn failed_entry_records_error() {
        let dir = temp_dir("failed");
        let log = JournalLog::new(dir.join("journal"));
        let mut entry = log.begin("release", "SERIAL-3", "解除映射").expect("创建");
        entry
            .failed(1, "解除映射失败", "设备忙".to_string())
            .expect("更新");
        let text = fs::read_to_string(entry.path()).expect("读取");
        let parsed: Journal = serde_json::from_str(&text).expect("解析");
        assert_eq!(parsed.state, JournalState::Failed);
        assert_eq!(parsed.error.as_deref(), Some("设备忙"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn attempts_are_reset_when_boot_id_changes() {
        let dir = temp_dir("attempts");
        let mut attempts = Attempts::load(&dir, "boot-a");
        assert_eq!(attempts.record("0000:00:17.0|ata1"), 1);
        assert_eq!(attempts.record("0000:00:17.0|ata1"), 2);
        attempts.save(&dir).expect("保存");

        let reloaded = Attempts::load(&dir, "boot-a");
        assert_eq!(reloaded.counts.get("0000:00:17.0|ata1"), Some(&2));

        let reset = Attempts::load(&dir, "boot-b");
        assert!(reset.counts.is_empty(), "boot_id 变化后计数应清零");
        assert_eq!(reset.boot_id, "boot-b");
        let _ = fs::remove_dir_all(&dir);
    }
}
