# HM-SMR 助手 · 飞牛上架专版

需要飞牛原生存储空间管理功能，可在 GitHub 查看完整版，当前提供 x86 预编译包。作者暂无 ARM 实机，尚未进行 ARM 实机测试。需要 ARM 完整版的用户可请 AI 协助适配、编译和打包。

<https://github.com/dawnings/fn-host-smr-helper-/tree/main>

## 0.2.0 硬盘管理

在「设置 → 环境自检」中可查看工具来源和版本。展开工具可查看调用路径及符号链接目标。

「硬盘」页按 HM-SMR 和普通盘分类，只统计物理盘。普通盘支持带唯一序列号的 SATA、USB 存储和 NVMe 整盘。可选择 EXT4、XFS、Btrfs 或 F2FS，格式化后挂载至 `/vol00`。**整盘格式化会清空已有分区和数据。** 列表按挂载点显示系统盘与存储空间编号，展开可查看分区表和文件系统。普通盘和 HM-SMR 共用「格式化硬盘」窗口与整盘格式化流程。应用根据硬盘类型显示适用的文件系统，自动选择区带参数。

输入完整序列号确认后，应用尝试卸载已确认的挂载点、移除单盘直接映射并格式化。外置卷格式化后自动挂载并登记。系统命令报错会停止，已完成的步骤可能无法撤销。**操作系统盘或阵列成员可能导致系统无法启动或整个存储空间丢失。** 上架专版不会清理飞牛原生空间登记，请先在存储管理中处理。

物理盘详情中可删除已卸载、没有上层占用的单盘 linear 或 zoned 映射。操作保留磁盘数据和卷记录，管理该卷的服务可能再次创建映射。应用管理的卷请使用对应的解除映射操作。

在「设置」中展开环境自检可检查工具并手动补齐依赖。安装使用管理员权限，会更改宿主的软件包环境。


本分支面向 fnOS x86-64 和 ARM64，使用 root 权限管理 HM-SMR 外置数据盘。

## 使用

1. 选择对应架构的 FPK，在飞牛应用中心手动安装。应用会只读扫描 ATA 设备类型。内核已标记为 `zac` 但尚未生成块设备的硬盘会按端口显示，暂时无法格式化或挂载。
2. SATA 盘未出现时，可在「高级识别」里选择正确的 AHCI 端口手动探测。探测会复位目标端口，需要兼容的内核、BTF、内核构建目录、gcc、make 和模块加载权限。ARM 设备的控制器和内核未必具备这些条件。
3. 新盘选择格式并输入完整序列号。**格式化将清空整盘数据。** 外置卷挂到 `/vol00/<目录名>`，可以修改挂载点或解除链接。
4. 应用每次启动时扫描系统已识别的 HM-SMR 盘，自动挂载已登记的外置卷。启动时未就绪的盘可稍后手动识别和挂载。已登记的 dm-zoned 卷会在挂载时按需恢复映射。解除映射保留卷记录。不要用格式化恢复旧盘。

| 外置格式 | 工作方式 |
| --- | --- |
| Btrfs（Zoned） | 直接在 HM-SMR 设备上使用Zoned 模式 |
| Btrfs（dm-zoned） | 用 dmzadm 建立映射并在映射设备上创建普通 Btrfs |
| XFS（Zoned） | 直接使用区带设备，要求内核支持XFS Zoned |
| F2FS（Zoned） | 使用区带元数据并以 LFS 模式挂载 |
| zonefs | 按区带访问，只适用于了解该接口的程序 |

应用内置 EXT4、XFS、Btrfs、F2FS、zonefs 格式化工具及配套动态库。环境自检和格式化优先使用包内工具，缺少可执行文件时再查找系统工具。实际格式化与挂载还需要内核支持对应文件系统，dm-zoned 模式单独依赖 dm-zoned 内核模块。按端口识别需要宿主编译工具和匹配的内核头文件。软件源可能没有当前内核的头文件。

## 构建

准备 Docker 的 linux/amd64 与 linux/arm64 运行环境、Rust、fnpack 和已导入的开发者证书。

```sh
rustup target add x86_64-unknown-linux-musl aarch64-unknown-linux-musl
bash packaging/build.sh
```

脚本在临时 Debian 容器中准备两套工具，按架构将 Rust 后端和相应的工具、库、许可证一起打入 `dist/` 中的两个 FPK，文件名为 `fn-smr-lite-<版本>-x86-<Git短哈希>.fpk` 和 `fn-smr-lite-<版本>-arm-<Git短哈希>.fpk`。打包时自动读取当前分支 HEAD 的 Git 短哈希（至少 8 位）。已生成工具时可用 `bash packaging/build.sh --reuse-tools`。请使用该脚本打包，直接对项目根目录运行 fnpack 不会组装双架构依赖。

## 测试

```sh
cargo test --locked --workspace --manifest-path rs/Cargo.toml
python3 -B tests/gateway_security_test.py
python3 -B tests/external_test.py
python3 -B tests/consistency_test.py
python3 -B tests/plain_test.py
node tests/disk_tabs_test.js
node --check app/www/app.js
```

外置卷测试使用模拟命令，覆盖五种格式的启动挂载、重复启动和 dm-zoned 映射恢复，不访问真实硬盘。

## 后续计划 · 外置盘阵列管理

**规划中，尚未实机验证。** 0.2.0 不提供 RAID 创建或管理功能。

优先验证每块 HM-SMR 硬盘独立建立 dm-zoned 映射，再使用映射设备创建 Btrfs RAID1。计划覆盖以下场景：

- 创建阵列，监控成员盘健康状态和阵列状态。
- 应用启动时按物理盘身份恢复各盘映射，核对阵列成员后挂载。
- 模拟掉盘，验证降级运行、故障盘替换、数据重建和重建后的完整性。
- 执行 Btrfs Scrub 数据校验，验证添加成员盘后的扩容流程。

后续还将评估两条路线：

- **dm-zoned + mdadm RAID5 + XFS**：测量正常写入、降级写入和重建期间的吞吐量、延迟及重建耗时。
- **原生 Btrfs Zoned RAID**：核实不同 RAID 配置对 `raid-stripe-tree`、内核配置和 `btrfs-progs` 版本的要求。

## 许可证

项目使用 [GPL-3.0](LICENSE)。dmzadm 来自 [dm-zoned-tools](https://github.com/westerndigitalcorporation/dm-zoned-tools)，源码位于 `app/compat/source/dm-zoned-tools.tar.gz`。其他工具的来源和版本见 `packaging/`。
