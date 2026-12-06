//! 系统层：子进程调用、journal 落盘、kprobe/BTF 环境探测。
//!
//! 本 crate 不包含任何 smr-manager 业务逻辑，只提供可独立测试的
//! 进程/文件系统原语，供 crates/core 与 crates/fn-host-smr 复用。

pub mod exec;
pub mod journal;
pub mod probe;
