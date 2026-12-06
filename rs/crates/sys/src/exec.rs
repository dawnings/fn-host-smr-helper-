//! 子进程调用：命令查找、带超时执行、错误归一化。
//!
//! 目标机是 Debian 12，所有外部工具都通过固定搜索路径查找，
//! 避免受 PATH 劫持影响。

use std::fmt;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

/// 与原二进制一致的命令搜索目录（顺序即优先级）。
pub const SEARCH_DIRS: &[&str] = &[
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
    "/usr/local/bin",
    "/usr/local/sbin",
];

/// 默认超时。大部分探测/查询命令都应在此时间内返回。
pub const DEFAULT_TIMEOUT: Duration = Duration::from_secs(30);

#[derive(Debug)]
pub enum ExecError {
    NotFound { program: String },
    Io { program: String, error: std::io::Error },
    Timeout { program: String, timeout: Duration },
    Failed { program: String, code: Option<i32>, stderr: String },
}

impl fmt::Display for ExecError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            ExecError::NotFound { program } => {
                write!(f, "缺少外部命令 {program}，请先安装对应依赖")
            }
            ExecError::Io { program, error } => write!(f, "无法执行 {program}: {error}"),
            ExecError::Timeout { program, timeout } => write!(
                f,
                "{program} 执行超过 {} 秒仍未结束",
                timeout.as_secs()
            ),
            ExecError::Failed {
                program,
                code,
                stderr,
            } => {
                let detail = stderr.trim();
                if detail.is_empty() {
                    write!(f, "{program} 执行失败（退出码 {}）", code.unwrap_or(-1))
                } else {
                    write!(f, "{program} 执行失败（退出码 {}）：{detail}", code.unwrap_or(-1))
                }
            }
        }
    }
}

impl std::error::Error for ExecError {}

impl ExecError {
    pub fn message(&self) -> String {
        self.to_string()
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Output {
    pub program: String,
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}

impl Output {
    /// 第一行非空输出，用于取单值（如 blkid -o value）。
    pub fn first_line(&self) -> String {
        self.stdout
            .lines()
            .map(str::trim)
            .find(|line| !line.is_empty())
            .unwrap_or("")
            .to_string()
    }

    pub fn trimmed(&self) -> &str {
        self.stdout.trim()
    }
}

/// 在固定目录中查找可执行文件；绝对路径直接判断。
pub fn which(program: &str) -> Option<PathBuf> {
    let direct = Path::new(program);
    if direct.is_absolute() {
        return if direct.is_file() {
            Some(direct.to_path_buf())
        } else {
            None
        };
    }
    for dir in SEARCH_DIRS {
        let candidate = Path::new(dir).join(program);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

/// 依赖自检用：命令是否存在。
pub fn has(program: &str) -> bool {
    which(program).is_some()
}

/// 执行命令；非零退出视为错误。
pub fn run(program: &str, args: &[&str]) -> Result<Output, ExecError> {
    run_timeout(program, args, DEFAULT_TIMEOUT)
}

/// 执行命令并指定超时；非零退出视为错误。
pub fn run_timeout(
    program: &str,
    args: &[&str],
    timeout: Duration,
) -> Result<Output, ExecError> {
    run_inner(program, args, timeout, true)
}

/// 执行命令，无论退出码都返回 Output（用于 dmsetup status 这类查询）。
pub fn output_any(program: &str, args: &[&str]) -> Result<Output, ExecError> {
    run_inner(program, args, DEFAULT_TIMEOUT, false)
}

fn run_inner(
    program: &str,
    args: &[&str],
    timeout: Duration,
    fail_on_nonzero: bool,
) -> Result<Output, ExecError> {
    let path = which(program).ok_or_else(|| ExecError::NotFound {
        program: program.to_string(),
    })?;

    let mut command = Command::new(&path);
    command
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    let mut child: Child = command.spawn().map_err(|error| ExecError::Io {
        program: program.to_string(),
        error,
    })?;

    let stdout_handle = child.stdout.take().map(spawn_reader);
    let stderr_handle = child.stderr.take().map(spawn_reader);

    let deadline = Instant::now() + timeout;
    let wait_result = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Ok(status),
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    break Err(ExecError::Timeout {
                        program: program.to_string(),
                        timeout,
                    });
                }
                thread::sleep(Duration::from_millis(20));
            }
            Err(error) => {
                let _ = child.kill();
                break Err(ExecError::Io {
                    program: program.to_string(),
                    error,
                });
            }
        }
    };

    let stdout = join_reader(stdout_handle);
    let stderr = join_reader(stderr_handle);
    let status = wait_result?;
    let code = status.code().unwrap_or(-1);
    let output = Output {
        program: program.to_string(),
        code,
        stdout,
        stderr,
    };

    if fail_on_nonzero && code != 0 {
        return Err(ExecError::Failed {
            program: program.to_string(),
            code: status.code(),
            stderr: output.stderr.clone(),
        });
    }
    Ok(output)
}

fn spawn_reader<R: Read + Send + 'static>(mut reader: R) -> thread::JoinHandle<Vec<u8>> {
    thread::spawn(move || {
        let mut buffer = Vec::new();
        let _ = reader.read_to_end(&mut buffer);
        buffer
    })
}

fn join_reader(handle: Option<thread::JoinHandle<Vec<u8>>>) -> String {
    match handle {
        Some(handle) => match handle.join() {
            Ok(bytes) => String::from_utf8_lossy(&bytes).into_owned(),
            Err(_) => String::new(),
        },
        None => String::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn which_finds_sh() {
        assert!(which("sh").is_some(), "必须能在标准目录找到 sh");
        assert!(which("/definitely/not/here/smr-test").is_none());
        assert!(which("smr-manager-command-that-does-not-exist").is_none());
    }

    #[test]
    fn run_captures_stdout() {
        let output = run("sh", &["-c", "echo hello"]).expect("sh 应可执行");
        assert_eq!(output.code, 0);
        assert_eq!(output.trimmed(), "hello");
    }

    #[test]
    fn run_reports_missing_program() {
        let error = run("smr-manager-command-that-does-not-exist", &[]).unwrap_err();
        match error {
            ExecError::NotFound { program } => {
                assert_eq!(program, "smr-manager-command-that-does-not-exist")
            }
            other => panic!("期望 NotFound，实际 {other:?}"),
        }
    }

    #[test]
    fn run_reports_nonzero_exit_with_stderr() {
        let error = run("sh", &["-c", "echo boom >&2; exit 3"]).unwrap_err();
        match error {
            ExecError::Failed { code, stderr, .. } => {
                assert_eq!(code, Some(3));
                assert!(stderr.contains("boom"));
            }
            other => panic!("期望 Failed，实际 {other:?}"),
        }
    }

    #[test]
    fn output_any_keeps_nonzero_output() {
        let output = output_any("sh", &["-c", "echo partial; exit 7"]).expect("output_any 不应报错");
        assert_eq!(output.code, 7);
        assert_eq!(output.trimmed(), "partial");
    }

    #[test]
    fn timeout_kills_child() {
        let error = run_timeout("sh", &["-c", "sleep 5"], Duration::from_millis(150))
            .expect_err("应超时");
        match error {
            ExecError::Timeout { .. } => {}
            other => panic!("期望 Timeout，实际 {other:?}"),
        }
    }

    #[test]
    fn output_first_line_skips_blank_lines() {
        let output = Output {
            program: "x".into(),
            code: 0,
            stdout: "
  value  
second
".into(),
            stderr: String::new(),
        };
        assert_eq!(output.first_line(), "value");
    }
}
