//! 在位判断：把 sysfs 事实归纳成 original 前端的 state / 布尔标志。
//!
//! 规格第 3 节要求 disks[] 带这些键：
//!   block-device-present, storage-driver-without-block-device,
//!   host-managed, busy, state

use std::fs;
use std::path::Path;

/// 盘的在位/形态分类。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DiskState {
    /// 已枚举为 host-managed SMR 盘。
    HostManaged,
    /// 有块设备但不是 host-managed。
    BlockDevicePresent,
    /// 存储驱动已加载但没有块设备。
    StorageDriverWithoutBlockDevice,
    /// 只有 USB 设备，没有存储驱动。
    UsbDevicePresent,
    /// 什么都看不到。
    Absent,
}

impl DiskState {
    pub fn as_str(self) -> &'static str {
        match self {
            DiskState::HostManaged => "host-managed",
            DiskState::BlockDevicePresent => "block-device-present",
            DiskState::StorageDriverWithoutBlockDevice => "storage-driver-without-block-device",
            DiskState::UsbDevicePresent => "usb-device-present",
            DiskState::Absent => "absent",
        }
    }
}

/// 与前端/规格字段一一对应的在位快照。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Presence {
    pub block_device_present: bool,
    pub storage_driver_without_block_device: bool,
    pub host_managed: bool,
    pub state: String,
}

impl Presence {
    pub fn absent() -> Self {
        Presence {
            block_device_present: false,
            storage_driver_without_block_device: false,
            host_managed: false,
            state: DiskState::Absent.as_str().to_string(),
        }
    }
}

/// host-managed 判定：queue/zoned 读作 host-managed。
pub fn host_managed(zoned: Option<&str>) -> bool {
    matches!(zoned, Some(value) if value == "host-managed")
}

/// 纯函数：由事实推导在位状态。
pub fn evaluate(
    block_present: bool,
    zoned: Option<&str>,
    driver_present: bool,
    usb_present: bool,
) -> Presence {
    let host_managed_flag = host_managed(zoned);
    let state = if host_managed_flag {
        DiskState::HostManaged
    } else if block_present {
        DiskState::BlockDevicePresent
    } else if driver_present {
        DiskState::StorageDriverWithoutBlockDevice
    } else if usb_present {
        DiskState::UsbDevicePresent
    } else {
        DiskState::Absent
    };
    Presence {
        block_device_present: block_present,
        storage_driver_without_block_device: !block_present && driver_present,
        host_managed: host_managed_flag,
        state: state.as_str().to_string(),
    }
}

/// 从真实 sysfs 观察一个盘（按内核名）。
pub fn observe(sysfs: &Path, name: &str) -> Presence {
    let dir = sysfs.join("class/block").join(name);
    if !dir.is_dir() {
        return Presence::absent();
    }
    let zoned = fs::read_to_string(dir.join("queue/zoned"))
        .ok()
        .map(|text| text.trim().to_string())
        .filter(|text| !text.is_empty());
    let driver_present = sysfs.join("module/libahci").is_dir() || sysfs.join("module/ahci").is_dir();
    evaluate(true, zoned.as_deref(), driver_present, false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn host_managed_detection() {
        assert!(host_managed(Some("host-managed")));
        assert!(!host_managed(Some("host-aware")));
        assert!(!host_managed(Some("none")));
        assert!(!host_managed(None));
    }

    #[test]
    fn evaluate_priority_order() {
        let smr = evaluate(true, Some("host-managed"), true, false);
        assert_eq!(smr.state, "host-managed");
        assert!(smr.host_managed);
        assert!(smr.block_device_present);
        assert!(!smr.storage_driver_without_block_device);

        let plain = evaluate(true, Some("none"), true, false);
        assert_eq!(plain.state, "block-device-present");
        assert!(!plain.host_managed);

        let driver_only = evaluate(false, None, true, true);
        assert_eq!(driver_only.state, "storage-driver-without-block-device");
        assert!(driver_only.storage_driver_without_block_device);

        let usb_only = evaluate(false, None, false, true);
        assert_eq!(usb_only.state, "usb-device-present");

        let nothing = evaluate(false, None, false, false);
        assert_eq!(nothing.state, "absent");
        assert!(!nothing.block_device_present);
    }

    #[test]
    fn observe_reads_real_sysfs_shape() {
        let root = std::env::temp_dir().join(format!("smr-presence-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let sysfs = root.join("sys");
        fs::create_dir_all(sysfs.join("class/block/sda/queue")).expect("建目录");
        fs::write(sysfs.join("class/block/sda/queue/zoned"), "host-managed\n").expect("写");
        let observed = observe(&sysfs, "sda");
        assert!(observed.host_managed);
        assert_eq!(observed.state, "host-managed");

        let missing = observe(&sysfs, "sdz");
        assert_eq!(missing, Presence::absent());
        let _ = fs::remove_dir_all(&root);
    }
}
