//! 飞牛上架版，保留只读枚举、依赖诊断和端口探针 ABI 检查。
mod backend;
mod daemon;

use backend::data;
use backend::{Env, VERSION};
use serde_json::json;
use smr_core::btf;
use smr_sys::probe;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;

const DEFAULT_ROOT: &str = "/var/apps/smr-manager/target";
const DEFAULT_VAR: &str = "/var/apps/smr-manager";
const DEFAULT_SYSFS: &str = "/sys";

fn main() -> ExitCode {
    let mut args = std::env::args().skip(1);
    let mut root = PathBuf::from(DEFAULT_ROOT);
    let mut var = PathBuf::from(DEFAULT_VAR);
    let mut sysfs = PathBuf::from(DEFAULT_SYSFS);
    let mut op = String::new();
    let mut human = false;
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--root" | "--var" | "--sysfs" => {
                let Some(path) = args.next() else {
                    return ExitCode::from(2);
                };
                match arg.as_str() {
                    "--root" => root = path.into(),
                    "--var" => var = path.into(),
                    _ => sysfs = path.into(),
                }
            }
            "--deps-human" => human = true,
            "--version" | "--help" | "--deps" | "--check-deps" | "--check-kprobe-abi"
            | "--fis-offset" => op = arg,
            _ => {
                eprintln!("未知选项 {arg}");
                return ExitCode::from(2);
            }
        }
    }
    let env = Env::new(root, var, sysfs);
    match op.as_str() {
        "--version" => {
            println!("{VERSION}");
            return ExitCode::SUCCESS;
        }
        "--help" => {
            println!("smr-manager [--root DIR] [--var DIR] [--sysfs DIR] [--check-deps | --deps | --check-kprobe-abi | --fis-offset]");
            return ExitCode::SUCCESS;
        }
        "--deps" => {
            println!("{}", json!(data::dependencies(&env)));
            return ExitCode::SUCCESS;
        }
        "--check-deps" => return check_deps(&env, human),
        "--check-kprobe-abi" => return check_kprobe_abi(&env),
        "--fis-offset" => return fis_offset(&env),
        _ => {}
    }
    if let Err(e) = std::fs::create_dir_all(&env.var) {
        eprintln!("{e}");
        return ExitCode::FAILURE;
    }
    let backend = Arc::new(backend::Backend::new(env, daemon::generate_token()));
    match daemon::run(backend) {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("{e}");
            ExitCode::FAILURE
        }
    }
}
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
