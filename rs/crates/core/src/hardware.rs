//! 控制器与端口识别：只读 /sys/class/scsi_host、/sys/class/ata_port、/sys/bus/pci。
//!
//! 控制器身份（policy 文件的 key）按规格第 6 节：
//!   "<vendor|dev|subv|subd|pci-path>"
//! 端口 id 与 Python 网关的 port_identify.py 保持一致："<pci-address>/ataN"。
//!
//! 关键点：/sys/class/ata_port/ataN 的符号链接里没有 hostN，
//! 因此 host↔ata 的对应关系只能从 /sys/class/scsi_host/hostN 的真实路径取
//! （真实布局是 devices/pci.../ataN/hostN）。

use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Path, PathBuf};

/// 一个 ATA 端口。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Port {
    /// "<controller>/ataN"，作为 API 里的端口 id。
    pub id: String,
    /// ataN。
    pub ata: String,
    /// PCI 地址，如 0000:00:17.0。
    pub controller: String,
    /// port_no - 1（0 起的端口序号）。
    pub index: i32,
    /// host 编号。
    pub host: u32,
    /// 该端口是否已枚举到设备。
    pub occupied: bool,
    /// 端口上的块设备名。
    pub devices: Vec<String>,
}

impl Port {
    pub fn name(&self) -> &str {
        &self.id
    }
}

/// 一个 AHCI 控制器。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Controller {
    /// 稳定身份，用于 /etc/smr-manager/controllers 与前端 policy 请求。
    pub identity: String,
    /// 驱动名，通常是 ahci。
    pub driver: String,
    /// PCI 地址。
    pub address: String,
    pub vendor: String,
    pub device: String,
    pub subsystem_vendor: String,
    pub subsystem_device: String,
    /// 说明（读不到 PCI 信息、没有端口等）。
    pub note: Option<String>,
    pub ports: Vec<Port>,
}

impl Controller {
    pub fn total_ports(&self) -> usize {
        self.ports.len()
    }

    /// 策略是否可独立设置（读到了 PCI 标识）。
    pub fn policy_supported(&self) -> bool {
        !self.vendor.is_empty() && !self.device.is_empty()
    }
}

/// 一个 AHCI host 及其 PCI 地址 / 所属 ATA 端口。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HostEntry {
    pub number: u32,
    pub address: String,
    pub ata: Option<String>,
    pub dir: PathBuf,
}

fn read_attr(dir: &Path, name: &str) -> Option<String> {
    let text = fs::read_to_string(dir.join(name)).ok()?;
    let trimmed = text.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed.to_string())
    }
}

/// PCI 地址形如 0000:00:17.0（4:2:2.1 位十六进制）。
pub fn looks_like_pci_address(component: &str) -> bool {
    let bytes = component.as_bytes();
    if bytes.len() != 12 {
        return false;
    }
    let hex = |index: usize| bytes[index].is_ascii_hexdigit();
    for index in [0usize, 1, 2, 3] {
        if !hex(index) {
            return false;
        }
    }
    if bytes[4] != b':' || bytes[7] != b':' || bytes[10] != b'.' {
        return false;
    }
    for index in [5usize, 6, 8, 9] {
        if !hex(index) {
            return false;
        }
    }
    matches!(bytes[11], b'0'..=b'7')
}

/// ataN 形式。
pub fn looks_like_ata(component: &str) -> bool {
    match component.strip_prefix("ata") {
        Some(rest) => !rest.is_empty() && rest.bytes().all(|byte| byte.is_ascii_digit()),
        None => false,
    }
}

/// hostN → N。
pub fn host_number(component: &str) -> Option<u32> {
    component.strip_prefix("host")?.parse::<u32>().ok()
}

/// 把 sysfs 的 0x8086 归一成 8086（小写、无 0x、补足 4 位）。
pub fn normalize_hex_id(value: &str) -> String {
    let trimmed = value.trim();
    let without_prefix = trimmed
        .strip_prefix("0x")
        .or_else(|| trimmed.strip_prefix("0X"))
        .unwrap_or(trimmed);
    let lowered = without_prefix.to_ascii_lowercase();
    if lowered.is_empty() {
        "0000".to_string()
    } else {
        format!("{lowered:0>4}")
    }
}

/// 规格第 6 节的控制器 key。
pub fn controller_key(
    vendor: &str,
    device: &str,
    subsystem_vendor: &str,
    subsystem_device: &str,
    address: &str,
) -> String {
    format!(
        "{}|{}|{}|{}|{}",
        normalize_hex_id(vendor),
        normalize_hex_id(device),
        normalize_hex_id(subsystem_vendor),
        normalize_hex_id(subsystem_device),
        address
    )
}

fn real_components(path: &Path) -> Vec<String> {
    match fs::canonicalize(path) {
        Ok(resolved) => resolved
            .components()
            .map(|component| component.as_os_str().to_string_lossy().into_owned())
            .collect(),
        Err(_) => path
            .components()
            .map(|component| component.as_os_str().to_string_lossy().into_owned())
            .collect(),
    }
}

fn pick_pci_address(components: &[String]) -> Option<String> {
    components
        .iter()
        .rev()
        .find(|component| looks_like_pci_address(component))
        .cloned()
}

fn pick_ata(components: &[String]) -> Option<String> {
    components
        .iter()
        .rev()
        .find(|component| looks_like_ata(component))
        .cloned()
}

/// 扫描 /sys/class/scsi_host，返回 AHCI host。
pub fn ahci_hosts(sysfs: &Path) -> Vec<HostEntry> {
    let class_host = sysfs.join("class/scsi_host");
    let mut hosts = Vec::new();
    let entries = match fs::read_dir(&class_host) {
        Ok(entries) => entries,
        Err(_) => return hosts,
    };
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        let number = match host_number(&name) {
            Some(number) => number,
            None => continue,
        };
        let dir = entry.path();
        // proc_name 为 ahci 才是 AHCI 控制器；读不到时退回驱动名判断。
        let proc_name = read_attr(&dir, "proc_name");
        let driver_name = fs::read_link(dir.join("driver"))
            .ok()
            .and_then(|target| target.file_name().map(|name| name.to_string_lossy().into_owned()));
        let is_ahci = match proc_name.as_deref() {
            Some("ahci") => true,
            Some(_) => false,
            None => driver_name.as_deref() == Some("ahci"),
        };
        if !is_ahci {
            continue;
        }
        let components = real_components(&dir);
        let address = match pick_pci_address(&components) {
            Some(value) => value,
            None => continue,
        };
        hosts.push(HostEntry {
            number,
            address,
            ata: pick_ata(&components),
            dir,
        });
    }
    hosts.sort_by_key(|host| host.number);
    hosts
}

#[derive(Debug, Clone)]
struct ScsiDeviceEntry {
    host: u32,
    devices: Vec<String>,
}

/// /sys/class/scsi_device/<h:c:t:l> 索引，用于判断端口是否已枚举设备。
fn scsi_device_index(sysfs: &Path) -> Vec<ScsiDeviceEntry> {
    let class_scsi = sysfs.join("class/scsi_device");
    let mut index = Vec::new();
    let entries = match fs::read_dir(&class_scsi) {
        Ok(entries) => entries,
        Err(_) => return index,
    };
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        let host = match name
            .split(':')
            .next()
            .and_then(|value| value.parse::<u32>().ok())
        {
            Some(value) => value,
            None => continue,
        };
        let block_dir = entry.path().join("device/block");
        let mut devices = Vec::new();
        if let Ok(entries) = fs::read_dir(&block_dir) {
            for block in entries.flatten() {
                devices.push(block.file_name().to_string_lossy().into_owned());
            }
        }
        devices.sort();
        index.push(ScsiDeviceEntry { host, devices });
    }
    index
}

/// 枚举全部 ATA 端口。
pub fn ports(sysfs: &Path) -> Vec<Port> {
    let hosts = ahci_hosts(sysfs);
    let scsi = scsi_device_index(sysfs);
    let mut ports = Vec::new();

    for host in hosts {
        let ata = match host.ata.clone() {
            Some(ata) => ata,
            None => continue,
        };
        let port_no = read_attr(&sysfs.join("class/ata_port").join(&ata), "port_no")
            .and_then(|value| value.parse::<u32>().ok())
            .unwrap_or(0);
        let (occupied, devices) = match scsi.iter().find(|item| item.host == host.number) {
            Some(item) => (true, item.devices.clone()),
            None => (false, Vec::new()),
        };
        ports.push(Port {
            id: format!("{}/{}", host.address, ata),
            ata,
            controller: host.address,
            index: port_no as i32 - 1,
            host: host.number,
            occupied,
            devices,
        });
    }

    ports.sort_by(|left, right| {
        left.controller
            .cmp(&right.controller)
            .then(left.index.cmp(&right.index))
    });
    ports
}

/// 枚举 AHCI 控制器（含端口）。
pub fn enumerate(sysfs: &Path) -> Vec<Controller> {
    let hosts = ahci_hosts(sysfs);
    let all_ports = ports(sysfs);
    let mut controllers: Vec<Controller> = Vec::new();

    for host in &hosts {
        if controllers
            .iter()
            .any(|controller| controller.address == host.address)
        {
            continue;
        }
        let pci_dir = sysfs.join("bus/pci/devices").join(&host.address);
        let vendor = read_attr(&pci_dir, "vendor").unwrap_or_default();
        let device = read_attr(&pci_dir, "device").unwrap_or_default();
        let subsystem_vendor = read_attr(&pci_dir, "subsystem_vendor").unwrap_or_default();
        let subsystem_device = read_attr(&pci_dir, "subsystem_device").unwrap_or_default();
        let driver = fs::read_link(pci_dir.join("driver"))
            .ok()
            .and_then(|target| target.file_name().map(|name| name.to_string_lossy().into_owned()))
            .unwrap_or_else(|| "ahci".to_string());
        let pci_missing = vendor.is_empty() || device.is_empty();

        let controller_ports: Vec<Port> = all_ports
            .iter()
            .filter(|port| port.controller == host.address)
            .cloned()
            .collect();

        let note = if pci_missing {
            Some("无法读取该控制器的 PCI 标识，策略设置不可用".to_string())
        } else if controller_ports.is_empty() {
            Some("未发现 ATA 端口".to_string())
        } else {
            None
        };

        controllers.push(Controller {
            identity: controller_key(
                &vendor,
                &device,
                &subsystem_vendor,
                &subsystem_device,
                &host.address,
            ),
            driver,
            address: host.address.clone(),
            vendor: normalize_hex_id(&vendor),
            device: normalize_hex_id(&device),
            subsystem_vendor: normalize_hex_id(&subsystem_vendor),
            subsystem_device: normalize_hex_id(&subsystem_device),
            note,
            ports: controller_ports,
        });
    }

    controllers.sort_by(|left, right| left.address.cmp(&right.address));
    controllers
}

/// 用真实 /sys 枚举控制器。
pub fn enumerate_host() -> Vec<Controller> {
    enumerate(Path::new("/sys"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicU32, Ordering};

    static COUNTER: AtomicU32 = AtomicU32::new(0);

    fn temp_root(tag: &str) -> PathBuf {
        let unique = COUNTER.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!(
            "smr-hw-{}-{}-{}",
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
    fn pci_address_shape_is_checked() {
        assert!(looks_like_pci_address("0000:00:17.0"));
        assert!(looks_like_pci_address("0000:3b:00.1"));
        assert!(!looks_like_pci_address("0000:00:17.8"), "function 只到 7");
        assert!(!looks_like_pci_address("host0"));
        assert!(!looks_like_pci_address("0000:00:17"));
        assert!(looks_like_ata("ata1"));
        assert!(!looks_like_ata("ataX"));
        assert_eq!(host_number("host12"), Some(12));
        assert_eq!(host_number("ata1"), None);
    }

    #[test]
    fn controller_key_uses_spec_format() {
        assert_eq!(
            controller_key("0x8086", "0xa352", "0x8086", "0xa352", "0000:00:17.0"),
            "8086|a352|8086|a352|0000:00:17.0"
        );
        assert_eq!(normalize_hex_id("0X1"), "0001");
        assert_eq!(normalize_hex_id(""), "0000");
    }

    /// 真实 sysfs 布局：devices/pci0000:00/0000:00:17.0/ata1/host0。
    fn build_fake_sysfs(root: &Path, with_device: bool) -> PathBuf {
        let sysfs = root.join("sys");
        fs::create_dir_all(&sysfs).expect("建目录");

        let pci_device = sysfs.join("devices/pci0000:00/0000:00:17.0");
        let host_dir = pci_device.join("ata1/host0");
        let ata_dir = pci_device.join("ata1");
        fs::create_dir_all(&host_dir).expect("建目录");
        write(&host_dir, "proc_name", "ahci\n");

        // PCI 标识
        let pci = sysfs.join("bus/pci/devices/0000:00:17.0");
        fs::create_dir_all(&pci).expect("建目录");
        write(&pci, "vendor", "0x8086\n");
        write(&pci, "device", "0xa352\n");
        write(&pci, "subsystem_vendor", "0x8086\n");
        write(&pci, "subsystem_device", "0xa352\n");
        let driver_dir = sysfs.join("bus/pci/drivers/ahci");
        fs::create_dir_all(&driver_dir).expect("建目录");
        let _ = std::os::unix::fs::symlink(&driver_dir, pci.join("driver"));

        // ata_port/ata1 提供 port_no
        fs::create_dir_all(sysfs.join("class/ata_port")).expect("建目录");
        write(&ata_dir, "port_no", "1\n");
        std::os::unix::fs::symlink(&ata_dir, sysfs.join("class/ata_port/ata1"))
            .expect("建符号链接");

        // scsi_host/host0 → devices/.../ata1/host0
        fs::create_dir_all(sysfs.join("class/scsi_host")).expect("建目录");
        std::os::unix::fs::symlink(&host_dir, sysfs.join("class/scsi_host/host0"))
            .expect("建符号链接");

        if with_device {
            let scsi = host_dir.join("target0:0:0/0:0:0:0");
            fs::create_dir_all(scsi.join("device/block/sda")).expect("建目录");
            fs::create_dir_all(sysfs.join("class/scsi_device")).expect("建目录");
            std::os::unix::fs::symlink(&scsi, sysfs.join("class/scsi_device/0:0:0:0"))
                .expect("建符号链接");
        }
        sysfs
    }

    #[test]
    fn enumerates_ahci_controller_and_ports() {
        let root = temp_root("enumerate");
        let sysfs = build_fake_sysfs(&root, true);

        let controllers = enumerate(&sysfs);
        assert_eq!(controllers.len(), 1, "应识别到一个 AHCI 控制器");
        let controller = &controllers[0];
        assert_eq!(controller.identity, "8086|a352|8086|a352|0000:00:17.0");
        assert_eq!(controller.address, "0000:00:17.0");
        assert_eq!(controller.driver, "ahci");
        assert_eq!(controller.note, None);
        assert!(controller.policy_supported());
        assert_eq!(controller.ports.len(), 1);

        let port = &controller.ports[0];
        assert_eq!(port.id, "0000:00:17.0/ata1");
        assert_eq!(port.ata, "ata1");
        assert_eq!(port.index, 0);
        assert_eq!(port.host, 0);
        assert!(port.occupied, "有 scsi_device 时应标记占用");
        assert_eq!(port.devices, vec!["sda".to_string()]);
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn free_port_is_not_occupied() {
        let root = temp_root("free");
        let sysfs = build_fake_sysfs(&root, false);
        let controllers = enumerate(&sysfs);
        assert_eq!(controllers.len(), 1);
        assert_eq!(controllers[0].ports.len(), 1);
        assert!(!controllers[0].ports[0].occupied);
        assert!(controllers[0].ports[0].devices.is_empty());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn non_ahci_host_is_ignored() {
        let root = temp_root("non-ahci");
        let sysfs = build_fake_sysfs(&root, false);
        write(&sysfs.join("devices/pci0000:00/0000:00:17.0/ata1/host0"), "proc_name", "usb-storage\n");
        assert!(enumerate(&sysfs).is_empty());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn empty_sysfs_yields_nothing() {
        let root = temp_root("empty");
        let sysfs = root.join("sys");
        fs::create_dir_all(&sysfs).expect("建目录");
        assert!(enumerate(&sysfs).is_empty());
        assert!(ports(&sysfs).is_empty());
        assert!(ahci_hosts(&sysfs).is_empty());
        let _ = fs::remove_dir_all(&root);
    }
}
