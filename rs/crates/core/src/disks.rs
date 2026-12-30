//! 块设备枚举：只读 sysfs/class/block、/proc/self/mountinfo、/dev/disk/by-id。
//!
//! 与原二进制一致地使用 lsblk 会依赖外部命令；这里改为直接读 sysfs，
//! 这样在没有 lsblk 的最小系统上也能给出状态，行为更容易测试。

use serde::{Deserialize, Serialize};
use std::fs;
use std::io;
use std::path::{Component, Path, PathBuf};

/// 一块块设备（整盘，不含分区）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BlockDevice {
    /// 内核名，如 sda / dm-0。
    pub name: String,
    /// 容量（字节）。
    pub size_bytes: u64,
    /// 型号，可能为空。
    pub model: String,
    /// 序列号；ATA 盘从 vpd_pg80/wwid 兜底解析。
    pub serial: String,
    /// /dev/disk/by-id 中的稳定名字（无则 /dev/<name>）。
    pub id: String,
    /// queue/zoned，如 host-managed；非分区盘才有意义。
    pub zoned: Option<String>,
    /// dm 设备名（dm/name）。
    pub dm_name: Option<String>,
    /// dm 设备 UUID（dm/uuid）；LVM 设备以 "LVM-" 开头。
    pub dm_uuid: Option<String>,
    /// holders 里的设备名（如 dm-0 的上层）。
    pub holders: Vec<String>,
    /// slaves 里的设备名（如 dm-0 的底层）。
    pub slaves: Vec<String>,
    /// 挂载点列表。
    pub mounts: Vec<String>,
    /// 文件系统类型（来自 mountinfo）。
    pub fstype: Option<String>,
    /// major:minor。
    pub major_minor: Option<String>,
}

/// 从 sysfs 识别出的 LVM 逻辑卷（不依赖 pvs/lvs）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LvmVolume {
    pub vg: String,
    pub lv: String,
    pub dm_name: String,
}

impl BlockDevice {
    pub fn is_lvm(&self) -> bool {
        self.dm_uuid
            .as_deref()
            .map(|uuid| uuid.starts_with("LVM-"))
            .unwrap_or(false)
    }

    pub fn is_host_managed(&self) -> bool {
        matches!(self.zoned.as_deref(), Some("host-managed"))
    }

    pub fn is_dm(&self) -> bool {
        self.dm_name.is_some()
    }

    pub fn is_mounted(&self) -> bool {
        !self.mounts.is_empty()
    }
}

/// /proc/self/mountinfo 的一行。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MountEntry {
    pub major_minor: String,
    pub mount_point: String,
    pub fstype: String,
    pub source: String,
}

/// 读取 sysfs 属性并 trim；不存在或不可读时返回 None。
pub fn read_attr(dir: &Path, name: &str) -> Option<String> {
    let text = fs::read_to_string(dir.join(name)).ok()?;
    let trimmed = text.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed.to_string())
    }
}

pub fn read_u64_attr(dir: &Path, name: &str) -> Option<u64> {
    read_attr(dir, name)?.parse::<u64>().ok()
}

fn dir_names(path: &Path) -> Vec<String> {
    let mut names = Vec::new();
    if let Ok(entries) = fs::read_dir(path) {
        for entry in entries.flatten() {
            names.push(entry.file_name().to_string_lossy().into_owned());
        }
    }
    names.sort();
    names
}

/// 分区目录里存在 partition 文件。
pub fn is_partition(dir: &Path) -> bool {
    dir.join("partition").exists()
}

/// 序列号：device/serial → device/vpd_pg80 → device/wwid → 空串。
pub fn serial_of(dir: &Path) -> String {
    if let Some(serial) = read_attr(dir, "device/serial") {
        return serial;
    }
    if let Some(serial) = serial_from_vpd(&dir.join("device/vpd_pg80")) {
        return serial;
    }
    if let Some(wwid) = read_attr(dir, "device/wwid") {
        return normalize_wwid(&wwid);
    }
    String::new()
}

/// ATA VPD page 0x80 里第 4 字节起是 NUL 结尾的序列号。
pub fn serial_from_vpd(path: &Path) -> Option<String> {
    let bytes = fs::read(path).ok()?;
    if bytes.len() <= 4 {
        return None;
    }
    let mut serial = String::new();
    for byte in &bytes[4..] {
        if *byte == 0 {
            break;
        }
        if byte.is_ascii_graphic() || *byte == b' ' {
            serial.push(*byte as char);
        }
    }
    let trimmed = serial.trim().to_string();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed)
    }
}

/// ATA 盘的 wwid 形如 "t10.ATA     <model>            <serial>"，
/// 序列号是最后一个空白分隔字段；naa./eui. 等其它类型原样保留首字段。
pub fn normalize_wwid(wwid: &str) -> String {
    let trimmed = wwid.trim();
    let body = trimmed.strip_prefix("t10.").unwrap_or(trimmed);
    if let Some(rest) = body.strip_prefix("ATA") {
        let rest = rest.trim_start_matches(|ch: char| ch == ' ' || ch == '_');
        let rest = rest.trim();
        if rest.is_empty() {
            return String::new();
        }
        return rest
            .split_whitespace()
            .last()
            .unwrap_or(rest)
            .trim()
            .to_string();
    }
    body.split_whitespace().next().unwrap_or(body).trim().to_string()
}

/// 解析 mountinfo：返回所有挂载条目。
pub fn read_mountinfo(path: &Path) -> Vec<MountEntry> {
    let text = match fs::read_to_string(path) {
        Ok(text) => text,
        Err(_) => return Vec::new(),
    };
    let mut entries = Vec::new();
    for line in text.lines() {
        let fields: Vec<&str> = line.split(' ').collect();
        if fields.len() < 7 {
            continue;
        }
        let separator = match fields.iter().position(|field| *field == "-") {
            Some(index) => index,
            None => continue,
        };
        let fstype = match fields.get(separator + 1) {
            Some(value) => (*value).to_string(),
            None => continue,
        };
        let source = match fields.get(separator + 2) {
            Some(value) => unescape_mount_field(value),
            None => continue,
        };
        entries.push(MountEntry {
            major_minor: fields[2].to_string(),
            mount_point: unescape_mount_field(fields[4]),
            fstype,
            source,
        });
    }
    entries
}

fn unescape_mount_field(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    let bytes = value.as_bytes();
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] == b'\\' && index + 3 < bytes.len() {
            let digits = &value[index + 1..index + 4];
            if let Ok(code) = u32::from_str_radix(digits, 8) {
                if let Some(ch) = char::from_u32(code) {
                    out.push(ch);
                    index += 4;
                    continue;
                }
            }
        }
        out.push(bytes[index] as char);
        index += 1;
    }
    out
}

/// 词法规整路径：消掉 . 与 ..，不做符号链接解析，便于测试与假 sysfs。
pub fn normalize_lexical(path: &Path) -> PathBuf {
    let mut parts: Vec<Component> = Vec::new();
    for component in path.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir => {
                if matches!(parts.last(), Some(Component::Normal(_))) {
                    parts.pop();
                } else {
                    parts.push(component);
                }
            }
            other => parts.push(other),
        }
    }
    let mut out = PathBuf::new();
    for part in parts {
        out.push(part.as_os_str());
    }
    out
}

/// /dev/disk/by-id 下的 (链接名, 指向的绝对设备路径)。
pub fn by_id_links(dir: &Path) -> Vec<(String, PathBuf)> {
    let mut links = Vec::new();
    if let Ok(entries) = fs::read_dir(dir) {
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().into_owned();
            if let Ok(target) = fs::read_link(entry.path()) {
                let resolved = if target.is_absolute() {
                    target
                } else {
                    normalize_lexical(&dir.join(target))
                };
                links.push((name, normalize_lexical(&resolved)));
            }
        }
    }
    links.sort();
    links
}

fn stable_id(links: &[(String, PathBuf)], dev_root: &Path, name: &str) -> String {
    let target = normalize_lexical(&dev_root.join(name));
    for (link_name, link_target) in links {
        if *link_target == target {
            return format!("{}/{}", dev_root.join("disk/by-id").display(), link_name);
        }
    }
    dev_root.join(name).display().to_string()
}

/// 使用真实的 /sys、/proc/self/mountinfo、/dev 枚举块设备。
pub fn enumerate() -> io::Result<Vec<BlockDevice>> {
    enumerate_with(
        Path::new("/sys"),
        Path::new("/proc/self/mountinfo"),
        Path::new("/dev"),
    )
}

/// 可注入路径的枚举实现（测试用假 sysfs）。
pub fn enumerate_with(
    sysfs: &Path,
    mountinfo: &Path,
    dev_root: &Path,
) -> io::Result<Vec<BlockDevice>> {
    let class_block = sysfs.join("class/block");
    let entries = fs::read_dir(&class_block)?;
    let mounts = read_mountinfo(mountinfo);
    let links = by_id_links(&dev_root.join("disk/by-id"));

    let mut devices = Vec::new();
    for entry in entries {
        let entry = entry?;
        let dir = entry.path();
        if is_partition(&dir) {
            continue;
        }
        let name = entry.file_name().to_string_lossy().into_owned();
        let size_sectors = read_u64_attr(&dir, "size").unwrap_or(0);
        let major_minor = read_attr(&dir, "dev");

        let mut mount_points = Vec::new();
        let mut fstype = None;
        if let Some(dev) = major_minor.as_deref() {
            for mount in &mounts {
                // Btrfs mountinfo may report a synthetic 0:N device number.
                if mount.major_minor == dev || (mount.fstype == "btrfs" &&
                    (mount.source == format!("/dev/{name}") ||
                     mount.source.strip_prefix("/dev/mapper/").is_some_and(|alias|
                        read_attr(&dir, "dm/name").as_deref() == Some(alias)))) {
                    mount_points.push(mount.mount_point.clone());
                    if fstype.is_none() {
                        fstype = Some(mount.fstype.clone());
                    }
                }
            }
        }

        devices.push(BlockDevice {
            size_bytes: size_sectors.saturating_mul(512),
            model: read_attr(&dir, "device/model").unwrap_or_default(),
            serial: serial_of(&dir),
            id: stable_id(&links, dev_root, &name),
            zoned: read_attr(&dir, "queue/zoned"),
            dm_name: read_attr(&dir, "dm/name"),
            dm_uuid: read_attr(&dir, "dm/uuid"),
            holders: dir_names(&dir.join("holders")),
            slaves: dir_names(&dir.join("slaves")),
            mounts: mount_points,
            fstype,
            major_minor,
            name,
        });
    }
    devices.sort_by(|left, right| left.name.cmp(&right.name));
    Ok(devices)
}

/// 从 dm 设备名里拆出 (vg, lv)。LVM 会把名字里的 '-' 转义成 '--'。
pub fn split_lvm_name(name: &str) -> Option<(String, String)> {
    let bytes = name.as_bytes();
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] == b'-' {
            if index + 1 < bytes.len() && bytes[index + 1] == b'-' {
                index += 2;
                continue;
            }
            let vg = name[..index].replace("--", "-");
            let lv = name[index + 1..].replace("--", "-");
            if vg.is_empty() || lv.is_empty() {
                return None;
            }
            return Some((vg, lv));
        }
        index += 1;
    }
    None
}

/// 列出所有 LVM 逻辑卷（dm/uuid 以 LVM- 开头）。
pub fn lvm_volumes(devices: &[BlockDevice]) -> Vec<LvmVolume> {
    let mut volumes = Vec::new();
    for device in devices {
        if !device.is_lvm() {
            continue;
        }
        let name = match device.dm_name.as_deref() {
            Some(name) => name,
            None => continue,
        };
        if let Some((vg, lv)) = split_lvm_name(name) {
            volumes.push(LvmVolume {
                vg,
                lv,
                dm_name: name.to_string(),
            });
        }
    }
    volumes.sort_by(|left, right| left.vg.cmp(&right.vg).then(left.lv.cmp(&right.lv)));
    volumes
}

/// 某个卷组里是否有活动逻辑卷。
pub fn vg_active(devices: &[BlockDevice], vg: &str) -> bool {
    lvm_volumes(devices).iter().any(|volume| volume.vg == vg)
}

/// 只统计主机管理型（host-managed）SMR 盘。
pub fn host_managed(devices: &[BlockDevice]) -> Vec<&BlockDevice> {
    devices.iter().filter(|disk| disk.is_host_managed()).collect()
}

/// 按序列号查找。
pub fn by_serial<'a>(devices: &'a [BlockDevice], serial: &str) -> Option<&'a BlockDevice> {
    devices.iter().find(|disk| disk.serial == serial)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU32, Ordering};

    static COUNTER: AtomicU32 = AtomicU32::new(0);

    fn temp_root(tag: &str) -> PathBuf {
        let unique = COUNTER.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!(
            "smr-disks-{}-{}-{}",
            std::process::id(),
            tag,
            unique
        ));
        let _ = fs::remove_dir_all(&path);
        fs::create_dir_all(&path).expect("创建临时目录");
        path
    }

    fn write(dir: &Path, name: &str, value: &str) {
        let path = dir.join(name);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent).expect("建父目录");
        }
        fs::write(path, value).expect("写文件");
    }

    #[test]
    fn parses_mountinfo_with_escapes() {
        let root = temp_root("mountinfo");
        let path = root.join("mountinfo");
        fs::write(
            &path,
            "36 35 8:1 / / rw,relatime - ext4 /dev/sda1 rw\n\
             42 35 8:16 / /vol00 rw,relatime shared:1 - btrfs /dev/dm-0 rw,space_cache\n\
             43 35 0:22 / /run rw,nosuid - tmpfs tmpfs rw\n",
        )
        .expect("写 mountinfo");
        let entries = read_mountinfo(&path);
        assert_eq!(entries.len(), 3);
        assert_eq!(entries[1].major_minor, "8:16");
        assert_eq!(entries[1].mount_point, "/vol00");
        assert_eq!(entries[1].fstype, "btrfs");
        assert_eq!(entries[1].source, "/dev/dm-0");
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn enumerates_disks_dm_and_mounts() {
        let root = temp_root("enumerate");
        let sysfs = root.join("sys");
        let dev = root.join("dev");
        fs::create_dir_all(sysfs.join("class/block")).expect("建目录");
        fs::create_dir_all(dev.join("disk/by-id")).expect("建目录");

        // sda：host-managed SMR 盘，已通过 vpd_pg80 提供序列号。
        let sda = sysfs.join("class/block/sda");
        fs::create_dir_all(&sda).expect("建目录");
        write(&sda, "size", "7814037168\n");
        write(&sda, "dev", "8:0\n");
        write(&sda, "device/model", "ST4000NM000A\n");
        write(&sda, "queue/zoned", "host-managed\n");
        let mut vpd = vec![0x80u8, 0x00, 0x00, 0x1c];
        vpd.extend_from_slice(b"W501ABCD\0");
        fs::create_dir_all(sda.join("device")).expect("建目录");
        fs::write(sda.join("device/vpd_pg80"), &vpd).expect("写 vpd");

        // sda1：分区，必须被跳过。
        write(&sysfs.join("class/block/sda/sda1"), "partition", "1\n");

        // dm-0：dm-zoned 映射，底层是 sda。
        let dm = sysfs.join("class/block/dm-0");
        fs::create_dir_all(dm.join("slaves")).expect("建目录");
        write(&dm, "size", "7814000000\n");
        write(&dm, "dev", "254:0\n");
        write(&dm, "dm/name", "SMR_W501ABCD\n");
        write(&dm, "queue/zoned", "host-managed\n");
        fs::create_dir_all(dm.join("slaves/sda")).expect("建目录");

        fs::write(dev.join("sda"), b"").expect("写 dev 节点占位");

        let link = dev.join("disk/by-id/ata-ST4000NM000A_W501ABCD");
        std::os::unix::fs::symlink("../../sda", &link).expect("建符号链接");

        let mountinfo = root.join("mountinfo");
        fs::write(
            &mountinfo,
            "42 35 254:0 / /vol00 rw - btrfs /dev/dm-0 rw\n",
        )
        .expect("写 mountinfo");

        let disks = enumerate_with(&sysfs, &mountinfo, &dev).expect("枚举");
        assert_eq!(disks.len(), 2, "分区必须被跳过");

        let sda_disk = by_serial(&disks, "W501ABCD").expect("应能按序列号找到");
        assert_eq!(sda_disk.name, "sda");
        assert_eq!(sda_disk.size_bytes, 7_814_037_168 * 512);
        assert_eq!(sda_disk.model, "ST4000NM000A");
        assert!(sda_disk.is_host_managed());
        assert!(!sda_disk.is_mounted());
        assert!(sda_disk.id.ends_with("ata-ST4000NM000A_W501ABCD"));

        let mapping = disks
            .iter()
            .find(|disk| disk.name == "dm-0")
            .expect("应有 dm-0");
        assert_eq!(mapping.dm_name.as_deref(), Some("SMR_W501ABCD"));
        assert_eq!(mapping.slaves, vec!["sda".to_string()]);
        assert_eq!(mapping.mounts, vec!["/vol00".to_string()]);
        assert_eq!(mapping.fstype.as_deref(), Some("btrfs"));
        assert!(mapping.is_mounted());
        assert_eq!(host_managed(&disks).len(), 2);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn detects_lvm_volumes_from_sysfs() {
        let root = temp_root("lvm");
        let sysfs = root.join("sys");
        let dev = root.join("dev");
        fs::create_dir_all(sysfs.join("class/block")).expect("建目录");
        fs::create_dir_all(dev.join("disk/by-id")).expect("建目录");

        // LVM LV：dm 名为 vg-lv，uuid 以 LVM- 开头
        let lv = sysfs.join("class/block/dm-1");
        write(&lv, "size", "1000\n");
        write(&lv, "dev", "254:1\n");
        write(&lv, "dm/name", "trim_1-0\n");
        write(&lv, "dm/uuid", "LVM-abcdefghijklmnop\n");
        // 非 LVM 的 dm-zoned 映射
        let zoned = sysfs.join("class/block/dm-0");
        write(&zoned, "size", "2000\n");
        write(&zoned, "dev", "254:0\n");
        write(&zoned, "dm/name", "SMR_W501\n");
        write(&zoned, "dm/uuid", "CRYPT-zoned\n");

        let mountinfo = root.join("mountinfo");
        fs::write(&mountinfo, "").expect("写");

        let disks = enumerate_with(&sysfs, &mountinfo, &dev).expect("枚举");
        let volumes = lvm_volumes(&disks);
        assert_eq!(volumes.len(), 1, "只有 LVM- uuid 才算逻辑卷");
        assert_eq!(volumes[0].vg, "trim_1");
        assert_eq!(volumes[0].lv, "0");
        assert!(vg_active(&disks, "trim_1"));
        assert!(!vg_active(&disks, "trim_2"));
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn lvm_name_unescapes_double_dash() {
        assert_eq!(
            split_lvm_name("trim_1-0"),
            Some(("trim_1".to_string(), "0".to_string()))
        );
        // 名字里带 '-' 时 LVM 写成 '--'
        assert_eq!(
            split_lvm_name("my--vg-data--lv"),
            Some(("my-vg".to_string(), "data-lv".to_string()))
        );
        assert_eq!(split_lvm_name("nodash"), None);
        assert_eq!(split_lvm_name("-lv"), None);
    }

    #[test]
    fn missing_sysfs_is_an_error() {
        let root = temp_root("missing");
        let error = enumerate_with(&root.join("nope"), &root.join("mountinfo"), &root.join("dev"));
        assert!(error.is_err());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn wwid_is_normalized() {
        // ATA wwid 末尾是序列号
        assert_eq!(
            normalize_wwid("t10.ATA     ST4000NM000A              W501ABCD"),
            "W501ABCD"
        );
        assert_eq!(normalize_wwid("t10.ATA_____XYZ"), "XYZ");
        assert_eq!(normalize_wwid("naa.5000c500a"), "naa.5000c500a");
        assert_eq!(normalize_lexical(Path::new("/a/b/../c")), PathBuf::from("/a/c"));
    }

    #[test]
    fn serial_falls_back_to_wwid_then_empty() {
        let root = temp_root("serial");
        let dir = root.join("disk");
        fs::create_dir_all(dir.join("device")).expect("建目录");
        assert_eq!(serial_of(&dir), "");
        write(&dir, "device/wwid", "t10.ATA_____XYZ\n");
        assert_eq!(serial_of(&dir), "XYZ");
        write(&dir, "device/serial", "SERIAL-1\n");
        assert_eq!(serial_of(&dir), "SERIAL-1");
        let _ = fs::remove_dir_all(&root);
    }
}
