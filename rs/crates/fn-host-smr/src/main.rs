//! smr-manager 入口。
//!
//! 用法（与生产版 0.1.21 一致）：
//!   smr-manager [--root DIR] [--var DIR] [--sysfs DIR]          （守护进程，app.sock）
//!   smr-manager --root … --var … --task identify               同步识别控制器端口
//!   smr-manager --root … --var … --task mapping                同步映射登记过的原生卷
//!   smr-manager --root … --var … --task reconcile-services     同步 systemd 单元与 drop-in
//!   smr-manager --root … --var … --task unregister             撤销单元、drop-in 与策略
//!   smr-manager --root … --var … --action <ACTION> [--serial S] 同步执行一个动作
//!   smr-manager --check-deps [--deps-human]                    依赖自检（安装钩子用）
//!
//! 生产版没有 `--help`/`--version`（会直接进入守护进程）；本实现保留它们作为
//! 便利开关，不影响任何既有调用。

mod backend;
mod daemon;

use backend::data;
use backend::{Env, VERSION};
use serde_json::{json, Value};
use smr_core::btf;
use smr_sys::probe;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;

const DEFAULT_ROOT: &str = "/var/apps/smr-manager/target";
const DEFAULT_VAR: &str = "/var/apps/smr-manager";
const DEFAULT_SYSFS: &str = "/sys";

#[derive(Debug, Default)]
struct Options {
    root: Option<PathBuf>,
    var: Option<PathBuf>,
    sysfs: Option<PathBuf>,
    task: Option<String>,
    action: Option<String>,
    serial: Option<String>,
    device: Option<String>,
    mode: Option<String>,
    confirm: Option<String>,
    feature: Option<String>,
    enabled: Option<bool>,
    controller: Option<String>,
    disable_ncq: Option<bool>,
    dma32: Option<bool>,
    port: Option<String>,
    check_deps: bool,
    deps_human: bool,
    check_kprobe_abi: bool,
    fis_offset: bool,
    deps: bool,
    version: bool,
    help: bool,
}

fn parse_bool(value: &str) -> Result<bool, String> {
    match value.trim().to_ascii_lowercase().as_str() {
        "1" | "true" | "yes" | "on" => Ok(true),
        "0" | "false" | "no" | "off" => Ok(false),
        other => Err(format!("期望布尔值，实际 {other}")),
    }
}

fn parse_args(args: &[String]) -> Result<Options, String> {
    let mut options = Options::default();
    let mut index = 0;
    while index < args.len() {
        let argument = args[index].as_str();
        let (name, inline) = match argument.split_once('=') {
            Some((name, value)) => (name, Some(value.to_string())),
            None => (argument, None),
        };
        let mut take_value = |label: &str| -> Result<String, String> {
            if let Some(value) = inline.clone() {
                return Ok(value);
            }
            index += 1;
            args.get(index)
                .cloned()
                .ok_or_else(|| format!("{label} 缺少参数值"))
        };
        match name {
            "--root" => options.root = Some(PathBuf::from(take_value("--root")?)),
            "--var" => options.var = Some(PathBuf::from(take_value("--var")?)),
            "--sysfs" => options.sysfs = Some(PathBuf::from(take_value("--sysfs")?)),
            "--task" => options.task = Some(take_value("--task")?),
            "--action" => options.action = Some(take_value("--action")?),
            "--serial" => options.serial = Some(take_value("--serial")?),
            "--device" => options.device = Some(take_value("--device")?),
            "--mode" => options.mode = Some(take_value("--mode")?),
            "--confirm" => options.confirm = Some(take_value("--confirm")?),
            "--feature" => options.feature = Some(take_value("--feature")?),
            "--port" => options.port = Some(take_value("--port")?),
            "--controller" => options.controller = Some(take_value("--controller")?),
            "--enabled" => options.enabled = Some(parse_bool(&take_value("--enabled")?)?),
            "--disable-ncq" => {
                let raw = take_value("--disable-ncq")?;
                options.disable_ncq = Some(parse_bool(&raw).unwrap_or(true));
            }
            "--dma32" => {
                let raw = take_value("--dma32")?;
                options.dma32 = Some(parse_bool(&raw).unwrap_or(true));
            }
            "--check-deps" => options.check_deps = true,
            "--deps-human" => options.deps_human = true,
            "--check-kprobe-abi" => options.check_kprobe_abi = true,
            "--fis-offset" => options.fis_offset = true,
            "--deps" => options.deps = true,
            "--json" => {}
            "--version" | "-V" => options.version = true,
            "--help" | "-h" => options.help = true,
            other => return Err(format!("未知参数：{other}")),
        }
        index += 1;
    }
    Ok(options)
}

fn print_usage() {
    println!(
        "SMR Manager daemon {VERSION}

用法：
  smr-manager [--root DIR] [--var DIR] [--sysfs DIR]
  smr-manager --root DIR --var DIR --task <TASK>
  smr-manager --root DIR --var DIR --action <ACTION> [--serial SERIAL]

选项：
  --root DIR           应用目录，默认 {DEFAULT_ROOT}（app.sock 在此）
  --var DIR            数据目录，默认 {DEFAULT_VAR}（config.json、native.conf、journal）
  --sysfs DIR          sysfs 挂载点，默认 {DEFAULT_SYSFS}
  --task TASK          identify | mapping | reconcile-services | unregister
  --action ACTION      同步执行一个动作（identify / mount / release / service …）
  --serial SERIAL      动作针对的硬盘序列号
  --feature NAME       服务名（association / identify / mapping）
  --enabled BOOL       服务开关
  --controller ID      控制器身份
  --disable-ncq BOOL   强制关闭 NCQ
  --dma32 BOOL         强制 32 位 DMA
  --check-deps         依赖自检（安装钩子使用；--deps-human 输出一行摘要）
  --deps               以 JSON 输出依赖自检结果
  --fis-offset         打印 ahci_port_priv.rx_fis 偏移（JSON）
  --check-kprobe-abi   打印 AHCI 探针 ABI 校验结果（JSON）
  --version            打印版本
  --help               打印本帮助"
    );
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let options = match parse_args(&args) {
        Ok(options) => options,
        Err(message) => {
            eprintln!("参数错误：{message}");
            print_usage();
            return ExitCode::from(2);
        }
    };

    if options.help {
        print_usage();
        return ExitCode::SUCCESS;
    }
    if options.version {
        println!("SMR Manager daemon {VERSION}");
        return ExitCode::SUCCESS;
    }

    let env = Env::new(
        options
            .root
            .clone()
            .unwrap_or_else(|| PathBuf::from(DEFAULT_ROOT)),
        options
            .var
            .clone()
            .unwrap_or_else(|| PathBuf::from(DEFAULT_VAR)),
        options
            .sysfs
            .clone()
            .unwrap_or_else(|| PathBuf::from(DEFAULT_SYSFS)),
    );

    if options.check_deps {
        return check_deps(&env, options.deps_human);
    }
    if options.check_kprobe_abi {
        return check_kprobe_abi(&env);
    }
    if options.fis_offset {
        return fis_offset(&env);
    }
    if options.deps {
        let report = data::dependencies(&env);
        match serde_json::to_string_pretty(&report) {
            Ok(text) => {
                println!("{text}");
                return ExitCode::SUCCESS;
            }
            Err(error) => {
                eprintln!("依赖报告序列化失败：{error}");
                return ExitCode::FAILURE;
            }
        }
    }
    if let Some(task) = options.task.as_deref() {
        return run_task(&env, task);
    }
    if let Some(action) = options.action.as_deref() {
        return run_action(&env, &options, action);
    }

    let token = daemon::generate_token();
    let socket = env.socket_path();
    let backend = Arc::new(backend::Backend::new(env, token));
    if !backend.env.companion("dmzadm").is_file() {
        eprintln!(
            "警告：缺少 dmzadm：{} 不存在或不可执行",
            backend.env.companion("dmzadm").display()
        );
    }
    println!("SMR Manager daemon {VERSION} 启动：{}", socket.display());
    match daemon::run(backend) {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("服务退出：{error}");
            ExitCode::FAILURE
        }
    }
}

fn print_lines(lines: &[String]) {
    for line in lines {
        println!("{line}");
    }
}

/// `--task`：同步任务，跑完即退出。
fn run_task(env: &Env, task: &str) -> ExitCode {
    match task {
        "identify" => match backend::identify::task_identify(env) {
            Ok(message) => {
                print_lines(&message.lines().map(str::to_string).collect::<Vec<_>>());
                ExitCode::SUCCESS
            }
            Err(error) => {
                eprintln!("识别失败：{}", error.message);
                ExitCode::FAILURE
            }
        },
        "mapping" => match backend::task_mapping(env) {
            Ok(message) => {
                print_lines(&message.lines().map(str::to_string).collect::<Vec<_>>());
                ExitCode::SUCCESS
            }
            Err(error) => {
                eprintln!("映射失败：{}", error.message);
                ExitCode::FAILURE
            }
        },
        "reconcile-services" => {
            let lines = backend::task_reconcile_services(env);
            print_lines(&lines);
            ExitCode::SUCCESS
        }
        "unregister" => {
            let lines = backend::task_unregister(env);
            print_lines(&lines);
            ExitCode::SUCCESS
        }
        other => {
            eprintln!("未知任务：{other}");
            ExitCode::FAILURE
        }
    }
}

/// `--action`：把命令行参数组装成与 /api/action 相同的请求体，同步执行。
fn run_action(env: &Env, options: &Options, action: &str) -> ExitCode {
    let mut object = serde_json::Map::new();
    object.insert("action".to_string(), Value::String(action.to_string()));
    for (key, value) in [
        ("serial", options.serial.as_ref()),
        ("device", options.device.as_ref()),
        ("mode", options.mode.as_ref()),
        ("confirm", options.confirm.as_ref()),
        ("feature", options.feature.as_ref()),
        ("controller", options.controller.as_ref()),
        ("port", options.port.as_ref()),
    ] {
        if let Some(value) = value {
            object.insert(key.to_string(), Value::String(value.clone()));
        }
    }
    for (key, value) in [
        ("enabled", options.enabled),
        ("disable_ncq", options.disable_ncq),
        ("dma32", options.dma32),
    ] {
        if let Some(value) = value {
            object.insert(key.to_string(), Value::Bool(value));
        }
    }
    let request: backend::ActionRequest = match serde_json::from_value(Value::Object(object)) {
        Ok(request) => request,
        Err(error) => {
            eprintln!("参数错误：{error}");
            return ExitCode::from(2);
        }
    };
    let backend = backend::Backend::new(env.clone(), String::new());
    match backend.execute_sync(&request, true) {
        Ok(message) => {
            println!("{message}");
            ExitCode::SUCCESS
        }
        Err(error) => {
            eprintln!("{}", error.message);
            ExitCode::FAILURE
        }
    }
}

/// `--check-deps`：安装/升级钩子用。
///
/// 成功时 `--deps-human` 输出一行摘要，失败时按 `[hard]`/`[compat]` 前缀
/// 逐条列出（install_callback 用 `grep '^\[hard\]'` 提取）。
fn check_deps(env: &Env, human: bool) -> ExitCode {
    let report = data::dependencies(env);
    let mut missing_hard = Vec::new();
    let mut missing_compat = Vec::new();
    for item in &report.items {
        if item.ok {
            continue;
        }
        let line = format!(
            "[{}] {} 缺失{}",
            item.category,
            item.name,
            item.suggestion
                .as_deref()
                .map(|text| format!("：{text}"))
                .unwrap_or_default()
        );
        if item.category == "hard" {
            missing_hard.push(line);
        } else {
            missing_compat.push(line);
        }
    }
    for line in &missing_hard {
        println!("{line}");
    }
    for line in &missing_compat {
        println!("{line}");
    }
    let arch = std::env::consts::ARCH;
    let summary = format!(
        "依赖检查：hard_ok={} compat_ok={}（arch={} kernel={}）",
        report.hard_ok, report.compat_ok, arch, report.kernel
    );
    if human {
        println!("{summary}");
    } else {
        match serde_json::to_string_pretty(&report) {
            Ok(text) => println!("{text}"),
            Err(error) => {
                eprintln!("依赖报告序列化失败：{error}");
                return ExitCode::FAILURE;
            }
        }
    }
    if report.hard_ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}

fn check_kprobe_abi(env: &Env) -> ExitCode {
    let release = probe::kernel_release();
    let btf_path = probe::btf_path(&env.sysfs);
    let offset = match btf::rx_fis_offset(&btf_path) {
        Ok(value) => value,
        Err(error) => {
            eprintln!("读取 BTF 失败（{}）：{error}", btf_path.display());
            None
        }
    };
    let source = if probe::libahci_available(&env.sysfs, &release) {
        "libahci"
    } else {
        "vmlinux"
    };
    let report = probe::check_abi(
        &env.sysfs,
        &release,
        offset.map(|value| value.byte_offset),
        source,
    );
    let value = json!({
        "ok": report.ok,
        "kernel": report.kernel,
        "arch": report.arch,
        "btf": report.btf,
        "fis": {
            "ok": report.fis.ok,
            "source": report.fis.source,
            "symbol": report.fis.symbol,
            "offset": report.fis.offset,
        }
    });
    match serde_json::to_string_pretty(&value) {
        Ok(text) => {
            println!("{text}");
            ExitCode::SUCCESS
        }
        Err(error) => {
            eprintln!("序列化失败：{error}");
            ExitCode::FAILURE
        }
    }
}

fn fis_offset(env: &Env) -> ExitCode {
    let btf_path = probe::btf_path(&env.sysfs);
    match btf::rx_fis_offset(&btf_path) {
        Ok(offset) => {
            let value = match offset {
                Some(offset) => json!({
                    "ok": true,
                    "symbol": format!("{}.{}", smr_core::RX_FIS_STRUCT, smr_core::RX_FIS_MEMBER),
                    "byte_offset": offset.byte_offset,
                    "bit_offset": offset.bit_offset,
                }),
                None => json!({
                    "ok": false,
                    "symbol": format!("{}.{}", smr_core::RX_FIS_STRUCT, smr_core::RX_FIS_MEMBER),
                    "byte_offset": null,
                    "bit_offset": null,
                }),
            };
            println!(
                "{}",
                serde_json::to_string_pretty(&value).unwrap_or_else(|_| "{}".to_string())
            );
            ExitCode::SUCCESS
        }
        Err(error) => {
            println!(
                "{}",
                serde_json::to_string_pretty(&json!({
                    "ok": false,
                    "error": error.to_string(),
                    "btf": btf_path.display().to_string(),
                }))
                .unwrap_or_else(|_| "{}".to_string())
            );
            ExitCode::SUCCESS
        }
    }
}
