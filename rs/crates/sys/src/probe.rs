//! kprobe / BTF / 内核模块环境探测。
//!
//! 原二进制通过 `--check-kprobe-abi` 输出 { ok, fis: { ok, source, offset } }，
//! 其中 offset 来自 BTF 里 ahci_port_priv.rx_fis 的成员偏移（解析在 crates/core::btf），
//! 这里负责内核版本、BTF 可用性、模块装载状态与 vermagic 校验。

use crate::exec::{self, ExecError};
use std::fs;
use std::path::{Path, PathBuf};

/// 与 app/compat/smr_sata.c 的 kprobe 集合一致（规格第 1 节）。
pub const KPROBE_SYMBOLS: &[&str] = &[
    "ahci_do_hardreset",
    "ahci_softreset",
    "ata_port_classify",
    "ata_taskfile",
    "sata_scr_read",
    "ata_dev_configure",
    "ata_device",
    "dma_set_mask",
    "dma_set_coherent_mask",
];

/// BTF 中承载 rx_fis 的结构体与成员名。
pub const RX_FIS_STRUCT: &str = "ahci_port_priv";
pub const RX_FIS_MEMBER: &str = "rx_fis";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FisAbi {
    pub ok: bool,
    pub source: String,
    pub symbol: String,
    pub offset: Option<u32>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AbiReport {
    pub ok: bool,
    pub kernel: String,
    pub arch: String,
    pub btf: bool,
    pub fis: FisAbi,
}

/// 运行中内核的 release（/proc/sys/kernel/osrelease）。
pub fn kernel_release() -> String {
    kernel_release_from(Path::new("/proc/sys/kernel/osrelease"))
        .unwrap_or_else(|| "unknown".to_string())
}

pub fn kernel_release_from(path: &Path) -> Option<String> {
    let text = fs::read_to_string(path).ok()?;
    let trimmed = text.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed.to_string())
    }
}

pub fn btf_path(sysfs: &Path) -> PathBuf {
    sysfs.join("kernel/btf/vmlinux")
}

pub fn btf_available(sysfs: &Path) -> bool {
    btf_path(sysfs).is_file()
}

/// 模块是否已加载（sysfs/module/<name> 是否存在）。
pub fn module_loaded(sysfs: &Path, name: &str) -> bool {
    sysfs.join("module").join(name).is_dir()
}

/// 模块是否编译进内核（/lib/modules/<release>/modules.builtin）。
pub fn module_builtin(release: &str, name: &str) -> bool {
    let path = Path::new("/lib/modules")
        .join(release)
        .join("modules.builtin");
    module_builtin_from(&path, name)
}

pub fn module_builtin_from(path: &Path, name: &str) -> bool {
    match fs::read_to_string(path) {
        Ok(text) => text.lines().any(|line| {
            let line = line.trim();
            line == name
                || line.ends_with(&format!("/{name}.ko"))
                || line.ends_with(&format!("/{name}.ko.gz"))
                || line.ends_with(&format!("/{name}.ko.xz"))
        }),
        Err(_) => false,
    }
}

/// 模块文件路径（/lib/modules/<release>/kernel/.../<name>.ko[.gz|.xz]）。
pub fn module_path(release: &str, name: &str) -> Option<PathBuf> {
    let root = Path::new("/lib/modules").join(release);
    let candidates = ["kernel", "extra", "updates"];
    for sub in candidates {
        for suffix in ["ko", "ko.gz", "ko.xz", "ko.zst"] {
            let path = root
                .join(sub)
                .join(format!("{name}.{suffix}"));
            if path.is_file() {
                return Some(path);
            }
        }
    }
    None
}

/// 模块的 vermagic；需要 modinfo（缺失时返回 None，不视为致命错误）。
pub fn vermagic(module: &Path) -> Option<String> {
    if !exec::has("modinfo") {
        return None;
    }
    let module = module.to_string_lossy().into_owned();
    match exec::run("modinfo", &["-F", "vermagic", &module]) {
        Ok(output) => {
            let value = output.first_line();
            if value.is_empty() {
                None
            } else {
                Some(value)
            }
        }
        Err(_) => None,
    }
}

/// vermagic 的首个字段是否等于当前内核 release。
pub fn vermagic_matches(module: &Path, release: &str) -> bool {
    match vermagic(module) {
        Some(value) => value.split_whitespace().next() == Some(release),
        None => false,
    }
}

/// 读取已加载模块的 sysfs 参数（如 smr_sata 的 evidence）。
pub fn read_param(sysfs: &Path, module: &str, param: &str) -> Option<String> {
    let path = sysfs.join("module").join(module).join("parameters").join(param);
    let text = fs::read_to_string(path).ok()?;
    let trimmed = text.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed.to_string())
    }
}

/// 模块参数是否被内核识别为真值（Y/1/true）。
pub fn param_truthy(sysfs: &Path, module: &str, param: &str) -> bool {
    matches!(
        read_param(sysfs, module, param).as_deref(),
        Some("Y") | Some("1") | Some("true")
    )
}

pub fn insmod(path: &Path, params: &[String]) -> Result<exec::Output, ExecError> {
    let module = path.to_string_lossy().into_owned();
    let mut args: Vec<&str> = Vec::with_capacity(params.len() + 1);
    args.push(&module);
    for param in params {
        args.push(param);
    }
    exec::run("insmod", &args)
}

pub fn rmmod(name: &str) -> Result<exec::Output, ExecError> {
    exec::run("rmmod", &[name])
}

pub fn modprobe(name: &str, params: &[String]) -> Result<exec::Output, ExecError> {
    let mut args: Vec<&str> = Vec::with_capacity(params.len() + 1);
    args.push(name);
    for param in params {
        args.push(param);
    }
    exec::run("modprobe", &args)
}

/// 组装 ABI 报告。offset 由调用方用 BTF 解析得到。
pub fn check_abi(
    sysfs: &Path,
    release: &str,
    offset: Option<u32>,
    source: &str,
) -> AbiReport {
    let btf = btf_available(sysfs);
    let fis_ok = offset.is_some();
    AbiReport {
        ok: btf && fis_ok,
        kernel: release.to_string(),
        arch: std::env::consts::ARCH.to_string(),
        btf,
        fis: FisAbi {
            ok: fis_ok,
            source: source.to_string(),
            symbol: format!("{RX_FIS_STRUCT}.{RX_FIS_MEMBER}"),
            offset,
        },
    }
}

/// libahci 是否可用（模块已加载或编译进内核）。
pub fn libahci_available(sysfs: &Path, release: &str) -> bool {
    module_loaded(sysfs, "libahci")
        || module_builtin(release, "libahci")
        || module_loaded(sysfs, "ahci")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU32, Ordering};

    static COUNTER: AtomicU32 = AtomicU32::new(0);

    fn temp_dir(tag: &str) -> PathBuf {
        let unique = COUNTER.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!(
            "smr-probe-{}-{}-{}",
            std::process::id(),
            tag,
            unique
        ));
        let _ = fs::remove_dir_all(&path);
        fs::create_dir_all(&path).expect("创建临时目录");
        path
    }

    #[test]
    fn kprobe_symbol_set_matches_compat_module() {
        assert_eq!(KPROBE_SYMBOLS.len(), 9);
        assert!(KPROBE_SYMBOLS.contains(&"ahci_do_hardreset"));
        assert!(KPROBE_SYMBOLS.contains(&"sata_scr_read"));
        assert!(KPROBE_SYMBOLS.contains(&"dma_set_coherent_mask"));
    }

    #[test]
    fn kernel_release_reads_first_line() {
        let dir = temp_dir("release");
        let path = dir.join("osrelease");
        fs::write(&path, "6.18.18.c1274-trim\n").expect("写");
        assert_eq!(
            kernel_release_from(&path).as_deref(),
            Some("6.18.18.c1274-trim")
        );
        fs::write(&path, "   \n").expect("写");
        assert!(kernel_release_from(&path).is_none());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn btf_availability_follows_file() {
        let dir = temp_dir("btf");
        let sysfs = dir.join("sys");
        assert!(!btf_available(&sysfs));
        fs::create_dir_all(sysfs.join("kernel/btf")).expect("建目录");
        fs::write(btf_path(&sysfs), b"\x9f\xeb").expect("写");
        assert!(btf_available(&sysfs));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn module_loaded_and_param_reads() {
        let dir = temp_dir("module");
        let sysfs = dir.join("sys");
        assert!(!module_loaded(&sysfs, "smr_sata"));
        fs::create_dir_all(sysfs.join("module/smr_sata/parameters")).expect("建目录");
        assert!(module_loaded(&sysfs, "smr_sata"));
        fs::write(sysfs.join("module/smr_sata/parameters/evidence"), "Y\n").expect("写");
        assert_eq!(
            read_param(&sysfs, "smr_sata", "evidence").as_deref(),
            Some("Y")
        );
        assert!(param_truthy(&sysfs, "smr_sata", "evidence"));
        assert!(!param_truthy(&sysfs, "smr_sata", "missing"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn builtin_detection_parses_modules_builtin() {
        let dir = temp_dir("builtin");
        let path = dir.join("modules.builtin");
        fs::write(
            &path,
            "kernel/drivers/ata/libahci.ko\nkernel/fs/btrfs/btrfs.ko\n",
        )
        .expect("写");
        assert!(module_builtin_from(&path, "libahci"));
        assert!(!module_builtin_from(&path, "smr_sata"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn abi_report_requires_btf_and_offset() {
        let dir = temp_dir("abi");
        let sysfs = dir.join("sys");
        fs::create_dir_all(sysfs.join("kernel/btf")).expect("建目录");
        fs::write(btf_path(&sysfs), b"\x9f\xeb").expect("写");

        let missing_offset = check_abi(&sysfs, "6.18.18.c1274-trim", None, "libahci");
        assert!(!missing_offset.ok);
        assert!(missing_offset.btf);
        assert_eq!(missing_offset.fis.symbol, "ahci_port_priv.rx_fis");

        let with_offset = check_abi(&sysfs, "6.18.18.c1274-trim", Some(1024), "libahci");
        assert!(with_offset.ok);
        assert!(with_offset.fis.ok);
        assert_eq!(with_offset.fis.offset, Some(1024));
        assert_eq!(with_offset.fis.source, "libahci");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn vermagic_match_is_checked_when_modinfo_exists() {
        if !exec::has("modinfo") {
            return;
        }
        let dir = temp_dir("vermagic");
        let module = dir.join("fake.ko");
        fs::write(&module, b"").expect("写");
        // 空文件没有 vermagic；只要求不 panic、不误判为匹配。
        assert!(!vermagic_matches(&module, "6.18.18.c1274-trim"));
        let _ = fs::remove_dir_all(&dir);
    }
}
