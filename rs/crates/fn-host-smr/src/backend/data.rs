//! 外置版只枚举系统已经识别的整盘。卷记录、映射和挂载由 Python 网关管理。
use super::Env;
use serde::Serialize;
use serde_json::{json, Value};
use smr_core::disks;
use smr_sys::exec;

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

const DEP_CHECKS: &[(&str, &str, &str)] = &[
    ("lsblk", "hard", "需要 util-linux"),
    ("blkid", "hard", "需要 util-linux"),
    ("mount", "hard", "需要 mount"),
    ("umount", "hard", "需要 umount"),
    ("udevadm", "hard", "需要 udev"),
    ("dmsetup", "compat", "dm-zoned 区带统计与回收需要 dmsetup"),
    ("modinfo", "compat", "检查内核模块需要 kmod"),
    ("insmod", "compat", "按端口识别需要 kmod"),
    ("rmmod", "compat", "按端口识别需要 kmod"),
    ("gcc", "compat", "按端口识别需要 C 编译器"),
    ("make", "compat", "按端口识别需要 make 和当前内核的构建目录"),
];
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

pub fn scan(env: &Env) -> std::io::Result<Vec<Value>> {
    let devices = disks::enumerate_with(&env.sysfs, &env.mountinfo, &env.dev_root)?;
    let mut result = Vec::new();
    // A dm-linear target may inherit queue/zoned from its backing disk.
    for d in devices.iter().filter(|d| {
        d.is_host_managed() && !d.is_dm() && !d.name.starts_with("dm-") && d.slaves.is_empty()
    }) {
        let mut mounts = d.mounts.clone();
        let mut fstype = d.fstype.clone();
        let mut upper = Vec::new();
        let mut todo = vec![d];
        while let Some(base) = todo.pop() {
            for child in devices
                .iter()
                .filter(|m| base.holders.contains(&m.name) || m.slaves.contains(&base.name))
            {
                if upper.contains(&child.name) || child.name == d.name {
                    continue;
                }
                upper.push(child.name.clone());
                mounts.extend(child.mounts.iter().cloned());
                if fstype.is_none() {
                    fstype = child.fstype.clone();
                }
                todo.push(child);
            }
        }
        mounts.sort();
        mounts.dedup();
        let busy = !mounts.is_empty() || !d.holders.is_empty() || !upper.is_empty();
        result.push(json!({
            "serial":d.serial, "name":d.name, "id":d.id, "model":d.model,
            "size":d.size_bytes, "mounts":mounts, "fstype":fstype, "upper":upper,
            "busy":busy, "state":"host-managed", "format": if busy {"other"} else {"unmapped"}
        }));
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn three_drives_with_inherited_zoned_dm_target() {
        let root = std::env::temp_dir().join(format!("smr-physical-{}", std::process::id()));
        let env = Env::with_paths(
            &root,
            &root,
            &root,
            root.join("dev"),
            root.join("mountinfo"),
        );
        let blocks = root.join("class/block");
        for (name, id) in [
            ("sda", "8:0"),
            ("sdb", "8:16"),
            ("sdc", "8:32"),
            ("dm-4", "253:4"),
        ] {
            let dir = blocks.join(name);
            fs::create_dir_all(dir.join("queue")).unwrap();
            fs::write(dir.join("dev"), id).unwrap();
            fs::write(dir.join("queue/zoned"), "host-managed").unwrap();
        }
        fs::create_dir_all(blocks.join("dm-4/slaves/sda")).unwrap();
        fs::create_dir_all(blocks.join("dm-4/dm")).unwrap();
        fs::write(blocks.join("dm-4/dm/name"), "trim_test-0").unwrap();
        fs::write(&env.mountinfo, "1 0 253:4 / /vol5 rw - xfs /dev/dm-4 rw\n2 0 8:16 / /vol00/media1 rw - xfs /dev/sdb rw\n3 0 0:41 / /vol00/media2 rw - btrfs /dev/sdc rw\n").unwrap();
        let rows = scan(&env).unwrap();
        fs::remove_dir_all(root).unwrap();
        assert_eq!(rows.len(), 3);
        assert_eq!(rows[0]["name"], "sda");
        assert_eq!(rows[0]["upper"], json!(["dm-4"]));
        assert_eq!(rows[0]["mounts"], json!(["/vol5"]));
        assert_eq!(rows[1]["fstype"], "xfs");
        assert_eq!(rows[2]["fstype"], "btrfs");
    }
}
