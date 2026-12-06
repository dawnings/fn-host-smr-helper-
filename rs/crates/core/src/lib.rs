//! smr-manager 内核态只读抽象：BTF 解析、块设备枚举、控制器/端口识别、在位判断。
//!
//! 所有模块都只读取 sysfs / procfs / BTF，不修改系统状态。

pub mod btf;
pub mod disks;
pub mod hardware;
pub mod presence;

/// BTF 中承载 rx_fis 的结构体（与 compat/smr_sata.c 的用法一致）。
pub const RX_FIS_STRUCT: &str = "ahci_port_priv";
/// BTF 中承载 rx_fis 的成员名。
pub const RX_FIS_MEMBER: &str = "rx_fis";
