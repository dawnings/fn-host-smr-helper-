# Host-SMR 识别（fn-host-smr-helper）

## HC620 接飞牛官方硬件或 ASM 扩展卡，该装哪个版本？

**在飞牛官方硬件上使用 HC620，或通过其他 ASM SATA 扩展卡连接 HC620，请务必安装完整版（Full）。** 请到 [GitHub Releases](https://github.com/dawnings/fn-host-smr-helper-/releases) 下载文件名以 `fn-smr-full-` 开头的安装包。

飞牛上架专版（Lite）0.3.0 也已优化 ASM 识别逻辑，但无法保证 HC620 在上述设备上正常识别和使用。此前飞牛审核指出，向官方 `trim_main.service` 注入解析器、启用宿主 systemd 服务和写入 `/etc/smr-manager` 可能影响系统稳定性。为满足上架要求，Lite 移除了这些操作。Lite 能否上架，以飞牛官方审核结果为准。

完整版目前提供 x86 预编译包。作者暂无 ARM 实机，尚未进行 ARM 实机测试。需要 ARM 完整版的用户可请 AI 协助适配、编译和打包。

## 0.3.0 更新说明

优化通过 ASM SATA 控制器连接的 HM-SMR 硬盘识别逻辑，修复按端口识别时误报「当前内核的 AHCI 探针校验未通过」的问题。识别弹窗会显示内核版本、BTF 来源和校验详情。

### 开机自动识别

在「设置 → 自动服务」查看「自动识别」开关和本次开机的执行结果。默认开启，升级保留已关闭的设置。系统先执行常规识别，再对仍未上线的已登记 HM-SMR 硬盘按原端口尝试一次强制识别。随后由原有映射和挂载服务继续恢复。应用启动时若本次开机没有执行记录，会请求启动同一个识别服务。

安装或升级时，程序会为在线登记盘自动记录控制器 PCI 地址和物理端口号。首次升级时已离线的盘如果没有端口记录，请先手动按端口识别一次。端口已被占用、定位不唯一或校验失败时会跳过该盘。强制识别会复位目标端口，可能短暂影响同一控制器上的其他盘。

## 硬盘管理

在「设置 → 环境自检」中可查看工具来源和版本。展开工具可查看调用路径及符号链接目标。

「硬盘」页按 HM-SMR 和普通盘分类，只统计物理盘。普通盘支持带唯一序列号的 SATA、USB 存储和 NVMe 整盘。可选择 EXT4、XFS、Btrfs 或 F2FS，格式化后挂载至 `/vol00`。**整盘格式化会清空已有分区和数据。** 列表按挂载点显示系统盘与存储空间编号，展开可查看分区表和文件系统。普通盘和 HM-SMR 共用「格式化硬盘」窗口与整盘格式化流程。应用根据硬盘类型显示适用的文件系统，自动选择区带参数。

输入完整序列号确认后，应用尝试卸载已确认的挂载点、移除单盘直接映射并格式化。外置卷格式化后自动挂载并登记。系统命令报错会停止，已完成的步骤可能无法撤销。**操作系统盘或阵列成员可能导致系统无法启动或整个存储空间丢失。** 未由本应用管理的飞牛空间请先在存储管理中解除登记。

物理盘详情中可删除已卸载、没有上层占用的单盘 linear 或 zoned 映射。操作保留磁盘数据和卷记录，管理该卷的服务可能再次创建映射。应用管理的卷请使用对应的解除映射操作。

在「设置」中展开环境自检可检查工具并手动补齐依赖。安装使用管理员权限，会更改宿主的软件包环境。


飞牛 fnOS 第三方应用：识别、映射和管理**主机管理型 SMR（Host-Managed SMR / ZAC）硬盘**。

主要解决 Host-SMR 硬盘接在 ASM 等 SATA 控制器后无法被系统自动识别的问题，并提供 dm-zoned 映射、外置盘挂载、飞牛原生存储空间初始化、开机服务、控制器 NCQ / 32 位 DMA 设置、依赖检查和卸载清理。

> ⚠️ 本项目处于测试阶段，涉及磁盘格式化和内核模块。请先在测试机验证，并做好数据备份。即使安装完整版，也无法保证所有 HC620 4Kn 硬盘都能通过 ASM 控制器识别。若硬盘未上电，请先检查背板和供电。

> 📖 HM-SMR 在飞牛上的落地经验（掉盘根因、dm-zoned / btrfs-zoned / zonefs / XFS-zoned 实测对比）见 [HM-SMR-落地笔记.md](app/docs/HM-SMR-落地笔记.md)。

## 功能

- **识别**：动态扫描 PCI/libata 控制器端口，只对有明确 ZAC 证据的端口做兼容处理；支持按端口强制尝试一次识别。
- **USB**：只读 sysfs，分别显示主控、桥接设备、驱动和块设备。
- **单盘管理**：四种格式化方式任选——飞牛原生存储空间（dm-zoned + LVM + Btrfs）、Btrfs（zoned）、zonefs、XFS（zoned）。后三种直接在裸区带上建文件系统，完全跳过 dm-zoned。
- **区带状态和清理**：读取 dm-zoned 卷状态，发送后台 reclaim 请求。
- **手动重建登记**：根据现有映射和 UUID 补回应用配置。
- **映射修复**：盘掉线后重新枚举会让 dm-zoned 指向已消失的设备号，界面上会标出「映射已失效，可修复」，一键按序列号重建映射、激活 LVM 并恢复挂载，不需要重启。安全校验包括：按序列号认盘（不认 `/dev/sdX`）、校验 dmz 超级块标签等于 `SMR_<serial>`、只处理已登记且未被占用的盘、任一步失败即回滚。
- **控制器选项**：每块 SATA 控制器可单独强制关闭 NCQ / 强制 32 位 DMA(ARM如果走了ASM建议使用)，重启后生效。
- **关闭 ALPM**：把每块 SATA 控制器的 `link_power_management_policy` 固定为 `max_performance`，避免链路在省电与唤醒之间反复切换。
- **外置盘挂载命名**：挂载点用 `<型号>_<序列号>`，同型号的多块盘不会抢同一个目录；也可以在调用时手动指定挂载点名称。
- **开机自动挂载**：裸 zoned 卷（Btrfs / zonefs / XFS）没有 dm 映射，飞牛后端重启后不会挂，应用自己的 `smr-manager-automount.service` 会按序列号找回设备并挂回原挂载点。

> **链路速率上限（`speed_mbps`）：按需求不做。**
>
> 已明确决定暂不实现：实测降速对掉盘无效（1.5 Gbps 下仍掉 124 次，根因是盘位供电而非信号完整性），下调链路速率没有实际收益。
>
> 代码里保留了半成品：内核模块参数 `speed_mbps`、配置 `/etc/smr-manager/speed`、`initramfs-policy` 的读取逻辑。但**开机注入没有接通**（initramfs 未打包 `speed` 文件，重启后模块参数为空），界面也**不暴露**这个开关。请勿依赖，也不要当成待修 bug——它是主动搁置的。

详细说明和依赖列表见 [app/docs/README.md](app/docs/README.md)。

## 格式化方式（四种）

界面上是四张单选卡片，每张写明用途、性能特点和风险，**不可用的模式会置灰并说明原因**；默认推荐 **XFS（zoned）**。格式化仍然要求输入完整序列号二次确认。

| 模式 | 底层 | 挂载 | 适合 | 风险 |
|---|---|---|---|---|
| 飞牛原生存储空间 `native` | dm-zoned + LVM + Btrfs | 飞牛「存储空间管理」 | 要与飞牛存储体系统一管理、需要 LVM | dm-zoned 随机区回收有写放大，大文件复制可能慢到不可用 |
| Btrfs（zoned）`btrfs-zoned` | 裸盘 `mkfs.btrfs -d single -m single` | 本应用挂到 `/vol00/<型号>_<序列号>` | 想用 Btrfs（快照、压缩），写多为顺序大文件 | **反复增删会让空间无法回收**：实测删掉文件后盘填充到 65% 即 ENOSPC 死锁 |
| zonefs `zonefs` | 裸盘 `mkzonefs` | 同上 | 写一次、读很多的归档 | **不能删除文件**（EPERM）；挂载期间不能 reset 区带；掉线会 remount-ro |
| XFS（zoned）`xfs-zoned` | 裸盘 `mkfs.xfs`（元数据在 conventional 区带，数据在 sequential 区带） | 同上 | 通用大容量存放 | 无已知严重问题；随机写仍受区带顺序限制 |

### 为什么跳过 dm-zoned

`native` 之外的三种模式都**不建 dm-zoned 映射**。dm-zoned 用随机区做 GC，删除和覆盖写会触发区带回收，实测 200 GB 复制慢到不可用。直接写在裸区带上没有这一层翻译：

- **XFS zoned** 实测顺序写 234 MiB/s、写放大 1.0000x、删掉 40 GiB 空间 100% 回收、覆盖写零放大；`mkfs.xfs` 会自动把前 131 GiB（524 个 conventional zone）切成元数据区，剩下 12.6 TiB 顺序区带做 realtime 数据区。
- **zonefs** 开销最小，但没有删除语义。
- **Btrfs zoned** 能跑，但删除后的空间回收有死锁问题，只建议写多、删少的场景。

> `native` 仍然保留：飞牛自己的存储空间管理、共享和权限都建立在 dm-zoned + LVM 的卷上，跳过它就无法交给飞牛管理。

### 能力探测与依赖

网关新增 `GET /api/format-options`，打开格式化弹窗时读一次，逐项返回可用性、说明、性能与风险：

- 应用内置 EXT4、XFS、Btrfs、F2FS、zonefs 格式化工具与动态库。环境自检和格式化优先使用 `app/compat/tools/` 下的可执行文件，缺少时再查找系统工具。
- **版本门槛**：XFS zoned 需要 xfsprogs ≥ 6.15（Debian bookworm 只有 6.1）；Btrfs zoned 需要 btrfs-progs ≥ 5.12。
- 缺少工具或版本太低时该模式**置灰并写明原因**；工具本身由 `app/bin/deps.py` 负责补齐：安装/升级时自动跑一次，也可以在设置页「环境自检」里点「一键补齐依赖」手动触发，见下节。
- `native` 只检查内核有没有 dm-zoned 模块可加载（`modinfo dm-zoned` 或 `/lib/modules/.../dm-zoned.ko*`），不看当前是否已经加载，因为拆过映射的机器上模块可能是卸下的。

### 依赖工具自动安装（`app/bin/deps.py`）

「环境自检」保留手动补齐依赖功能。下表列出包内工具缺失时的补齐方式，以及仍需宿主提供的环境。

| 工具 | 用于 | 版本门槛 | 来源与补齐方式 |
|---|---|---|---|
| `dmzadm` | native | 无 | 随包发布（`app/compat/dmzadm`），只探测 |
| `mkfs.ext4` | ext4 | 无 | apt `e2fsprogs` |
| `mkfs.f2fs` | f2fs、f2fs-zoned、fnos-f2fs | 区带模式 ≥ 1.13 | apt `f2fs-tools` |
| `mkfs.btrfs` | btrfs、btrfs-zoned | ≥ 5.12 | 系统自带（bookworm 6.2）；缺了走 apt `btrfs-progs` |
| `mkzonefs` | zonefs | 无（只要存在） | apt `zonefs-tools` → bookworm-backports / sid → 从 zonefs-tools 源码编译 |
| `mkfs.xfs` | xfs-zoned、fnos-xfs | ≥ 6.15 | apt `xfsprogs` → `-t bookworm-backports` / `sid` → 从 xfsprogs 6.15.0 源码编译 |
| `dmsetup`、`psql`、`lvs` | fnos-xfs、native | 无 | 系统基础组件，**只探测不安装** |
| `gcc` | 兼容层现场编译 | 无 | apt `gcc`；**软依赖**，缺了只降级兼容层 |
| `make` | 兼容层备用构建、源码兜底 | 无 | apt `make`；**软依赖** |
| `ld`（binutils） | gcc 链接兼容层 `.so` | 无 | apt `binutils`；**软依赖** |

工具分两档：`tier="format"`（默认，服务于某个格式化模式）与 `tier="compat"`（只服务于目标机上的兼容层编译：`compat/smr-parser.so`、`fnos-mountshim.so`、`fnos-trimaclshim.so`）。`compat` 档缺失**只降级**：`status()` 里进 `degraded` / `compat_missing` 并附一句 `compat_warning`，`ok` 不受影响，`install()` 也不把它算进失败，`--install` 退出码照样是 0——/usr/bin/gcc 装不上的机器仍然能装上包并正常格式化，只是归属、成员盘与 trimacl 兼容层不生效。这也是 `mountshim_inject.py` / `parser_inject.py` 在缺编译器时只打印「缺少 gcc/cc，无法编译兼容层；请在设置页「一键补齐依赖」补齐」而不抛 subprocess 原始报错的原因。

**探测**（`--status`，纯只读）：先按 PATH 找，再扫 `/usr/sbin`、`/sbin`、`/usr/bin`、`/bin`、`/usr/local/{sbin,bin}`（网关的 PATH 经常没有 sbin）；`dmzadm` 优先取包内的 `app/compat/dmzadm`。版本用 `--version` 风格调用拿到输出后，用**一个通用正则** `(\d+)\.(\d+)(?:\.(\d+))?` 取第一个点分版本号——`mkfs.xfs` 的 `"mkfs.xfs version 6.15.0"`、btrfs-progs 的 `"btrfs-progs v6.2"`、`"mkzonefs, part of zonefs-tools v1.6.0"` 都能解析。

判达标**只看命令输出，不看 dpkg 数据库**：源码编译装到 `/usr/sbin` 的 xfsprogs 6.15 和 `apt` 装的完全一样算达标。

**安装**（`--install`）：对每个缺失/过低且可安装的工具，按优先级逐级尝试，**每一步之后都重新读一次版本**，不达标才进入下一步。

1. `apt-get install -y --no-install-recommends <包>`
2. `apt-get install -y -t bookworm-backports <包>`，再试 `-t sid`
3. 从上游 tarball 源码编译：下载 → 解压（`--strip-components=1`）→ `./configure`（有则跑）→ `make` → `make install`

| 预算 | 值 | 说明 |
|---|---|---|
| `apt-get update` | 60 秒 | 只在**确实需要安装**时才跑；失败即跳过所有 apt 步骤，不会卡在网络重试上 |
| `apt-get install` | 600 秒 | 装完（无论成败）都执行 `apt-get clean` 清理缓存 |
| 整个源码编译 | 900 秒 | 下载 / 解压 / 配置 / 编译 / 安装共用这个预算，超时立即放弃 |
| 单次版本探测 | 15 秒 | `--version` 调用 |

所有命令都带 `DEBIAN_FRONTEND=noninteractive`、`DEBCONF_NONINTERACTIVE_SEEN=true`、`LC_ALL=C`，不会停在 debconf 交互提示上。

**磁盘空间**：源码编译前检查 `/tmp` 可用空间，**低于 1536 MiB 直接跳过编译**并写明「剩余 X MiB，需要 Y MiB」。编译在 `/tmp/smr-deps-*` 下进行，无论成功、失败还是超时都会删除该目录。NAS 系统盘 16 GiB 已用 11 GiB 时仍有约 5 GiB，可以编译；再紧张就只走 apt。

**顺序**：`--install` 先补编译工具链（gcc/make/binutils），再补格式化工具——否则空机器上 mkfs.xfs 的源码兜底会因为 make 还没装上而在本轮失败，要跑第二次才成功。

**失败处理**：安装失败**绝不中断 FPK 安装**。`--install` 永远退出码 0；`install_callback` 里也用 `set +e` 包住，失败只往安装日志写一行说明。每个工具的尝试记录（每级步骤、退出码、输出尾部）都会返回，界面可以直接展示，并可用「一键补齐依赖」重试。上一次的结果落在 `<var>/deps-install.json`。

**接口**（网关 `app/bin/usb-gateway.py`，`/app/com-dawnings-hm-smr-helper/api/...` 同样可用）：

- `GET /api/deps-status`：只读，返回 `{ok, tools[], missing[], installable[], degraded, compat_missing[], compat_warning, host{}, last_install}`。每个工具带 `name / label / path / version / minimum / ok / state(ok|old|missing) / reason / modes / tier(format|compat) / blocking / system / installable`。`ok` 只看 `blocking` 为真（format 档、非 system）的工具；`degraded` 表示兼容层编译工具缺失。**不调用 apt、不联网、不写文件**，SATA 后端重启期间也能用。
- `POST /api/deps-install`：需要 `X-CSRF-Token`（和其他写接口一样从 `GET /state` 取），请求体可为空 `{}`。同步返回 `{ok, results[], counts, tools[], missing[], log[]}`；单个工具可能耗时数分钟，前端要把请求超时放宽（服务端 3600 秒）并提示「正在补齐，最长约 15 分钟」。同一时刻只允许一个任务，有磁盘任务在跑时返回 409。

设置页「环境自检」用到的样式已加在 `app/www/style.css`：`.deps-toolbar`（说明 + 按钮）、`.deps-progress`（`busy`/`warn`/`bad` 进度条）、`.dep-version`（版本徽章，`ok`/`bad`）、`.dep-action`（行尾「可自动安装」标签或按钮）。

**版本判断的唯一来源**：门槛值默认写在 `deps.py` 的 `DEFAULT_SPECS` 里，与 `force_initialize.MIN_VERSIONS` 一致；如果 `force_initialize` 能被 import，`deps.py` 会读它的 `MIN_VERSIONS` / `TOOL_FLAGS` 覆盖自己的副本，保证「格式化弹窗」和「环境自检」用同一套数字。方向是单向的：`force_initialize` 不 import `deps`（它被网关高频导入，保持轻量），import 失败（例如正在改这个文件）时 `deps.py` 用自带副本继续工作。

### 安全与挂载

- 格式化前先卸载该盘的所有挂载点，再复核**没有残留挂载、没有进程占用**（`fuser -m`），否则直接拒绝，不会硬格式化。
- 后三种模式会先拆掉旧的 dm-zoned 层（停用卷组、`dmsetup remove SMR_<序列号>`、`dmzadm --stop`），再按 `/dev/disk/by-id/ata-*<序列号>` 这个稳定路径格式化。
- 格式化完成后自动挂载到 `/vol00/<型号>_<序列号>`：zonefs 没有文件系统 UUID，用设备路径挂载，其余按 UUID 挂载。
- 裸 zoned 模式（Btrfs / zonefs / XFS）没有 dm 映射，飞牛后端的挂载动作只认 dm-zoned + Btrfs，所以这三种的「挂载使用 / 卸载」走本应用自己的 `POST /api/format-mount`。
- **已知限制**：飞牛后端的开机自动挂载面向 dm-zoned 卷，裸 zoned 卷重启后不会自动挂载。应用自己的开机服务会补上这一步，见下节。

### 开机自动挂载（裸 zoned 卷）

飞牛后端的自动挂载只认带 `dm` 字段的 dm-zoned 记录，裸 zoned 记录没有这个字段，所以重启后本会一直保持未挂载。

`smr-manager-automount.service`（oneshot，`After=local-fs.target remote-fs.target systemd-udev-settle.service`，`WantedBy=multi-user.target`）在开机后执行 `app/bin/automount.py --apply`：

- 记录来自 `<var>/volumes.json`（格式化时写入的侧车文件，字段为 `mountpoint` / `mode` / `id` / `uuid`）。
- 设备**按序列号**从 `/dev/disk/by-id/ata-*<序列号>` 解析，不认 `/dev/sdX`；脚本最多等 30 秒、每 0.5 秒轮询，设备齐了就提前开始。
- 逐条判断：挂载点已在挂载表里→跳过（幂等）；设备不存在→跳过并记警告；`blkid` 读到的 `TYPE` 与记录模式不符→跳过并记警告（防止挂错盘）。
- 按模式执行 `mount -t xfs|btrfs|zonefs`，挂载点不存在时先 `mkdir -p`（0755）。一条失败不影响其他条；有任何一条失败时脚本退出码非 0，但不影响开机（`TimeoutStartSec=60`，所有异常只记日志）。
- 安装/升级时由 `cmd/install_callback` 写入并 `enable`（**不启动**，安装过程不挂载任何盘）；卸载时由 `cmd/uninstall_init` 移除。
- 只读状态：`GET /api/automount-status`，或 `python3 app/bin/automount.py --status`（JSON）。

## 系统要求

- 当前预编译包面向 fnOS 1.2.0 及以上的 x86-64 设备。系统需提供 `apt-get` 与 `dpkg-query`（dpkg）以及可用软件源。
- Python 3.8 及以上；`install_callback` / `upgrade_callback` 会先检查解释器版本。

依赖分两档，由 `app/bin/install-deps` 安装、后端 `--check-deps` 复核（详见 [app/docs/README.md](app/docs/README.md)）：

- **auto（安装/升级时通过 apt 自动补齐，失败即中止安装/升级）**：`lvm2`、`btrfs-progs`、`util-linux`、`kmod`。
- **compat（尝试自动安装，失败只告警、不中止）**：`gcc`（或 `gcc-12`）、`make`、与当前运行内核匹配的 `linux-headers-$(uname -r)`，且内核版本 ≥ 6.12。缺失时应用可用，但兼容识别与控制器策略不可用。
- `dm-zoned` 内核模块、内核 BTF 与相关内核配置无法通过通用软件包可靠补齐：安装脚本只做检查，缺少必须条件时中止安装/升级并在安装日志中说明。

依赖安装只发生在 `install_callback` / `upgrade_callback`，即应用文件解包之后。`install_init` / `upgrade_init` 在解包之前执行，不安装任何软件包，也不调用包内程序。运行期（含内核升级之后）应用不会**自动**安装软件：`linux-headers` 这类与内核版本绑定的包只报告缺少什么；格式化工具（`mkfs.xfs` / `mkzonefs`）例外，可在设置页「环境自检」里点「一键补齐依赖」按需安装，见上文「依赖工具自动安装」。

安装脚本以非交互方式调用 apt（`DEBIAN_FRONTEND=noninteractive`、`--no-install-recommends`）；软件包索引过期时会先 `apt-get update` 再重试一次。必须依赖安装或检查失败时，安装/升级会中止并写明原因。

## 安装

从 [Releases](https://github.com/dawnings/fn-host-smr-helper/releases) 下载 `.fpk`，在飞牛应用中心使用「手动安装」选择该文件。

## 构建

如需自行构建 ARM 版，请先阅读 [Rust 后端说明](rs/README.md)。当前打包脚本使用预编译的 x86-64 后端和兼容组件。请为 ARM 适配后端、dmzadm、解析器和工具库，调整打包脚本与 manifest 的架构设置，并在目标设备上验证。

在仓库根目录执行打包脚本。首次构建使用 Docker 的 Debian 12 容器准备 x86-64 工具、动态库和许可证。已有缓存可运行 `bash package-full.sh --reuse-tools`。脚本使用 fnpack 签名，输出 `dist/fn-smr-full-<版本>-x86-<Git短哈希>.fpk`。打包时自动读取当前分支 HEAD 的 Git 短哈希（至少 8 位）。

```bash
bash package-full.sh
```

`fnpack` 会把 `app/` 目录原样打成 `app.tgz`。打包前请确认 `app/` 里没有 `__pycache__`、`.pyc`、`.DS_Store` 之类的本地残留：它们已被 `.gitignore` 忽略，但仍会被打进安装包。

内核模块（`app/compat/smr_sata.c`、`smr_policy.c`）在目标机上按运行内核现场编译。`app/compat/smr-parser.so` 是预编译文件，修改 `smr-parser.c` 后需在 x86-64 Linux 上重新编译：

```bash
gcc -shared -fPIC -O2 -o app/compat/smr-parser.so app/compat/smr-parser.c -ldl
```

该解析器不会自动生效：它通过 systemd drop-in 给飞牛的 `trim_main.service` 注入 `LD_PRELOAD`，注入逻辑在 `app/bin/parser_inject.py`。安装与升级钩子会自动调用（失败只告警，不影响安装），卸载钩子会先撤销。

```bash
python3 app/bin/parser_inject.py --status              # handler 哈希、门控结果、注入状态
python3 app/bin/parser_inject.py --apply --restart    # 写入 drop-in 并重启 trim_main
python3 app/bin/parser_inject.py --remove             # 撤销
```

注入的兼容性判断**不依赖 `storage.hdl` 的哈希**，因为飞牛每次更新都会重建它。改为三层动态适配：

1. **符号门控**：解析器需要的 10 个 `PPJson` 符号由 `libppjson.so` 提供，
   `--status` 逐个核对（`symbols_ok` / `missing_symbols`）。缺任何一个就跳过注入，
   而不是注入不兼容的 ABI。
2. **模块作用域**：判断调用方用 `dladdr` 看它属于哪个模块，不看模块内的偏移。
   `storage.hdl` 重建后偏移会变，模块路径不会。
3. **运行时 ABI 自检**：第一次写 JSON 前，用 PPJson 做一次字符串往返（写入再读回）。
   不通过就整体禁用所有钩子——退化成直通，飞牛照常工作。

注入后如果 `trim_main` 没能保持运行，`--apply` 会自动撤掉 drop-in 并重启恢复，接口不会被破坏。

紧急情况下可设环境变量 `SMR_PARSER_DISABLE=1` 立即关闭所有钩子，无需卸载；
`SMR_PARSER_DEBUG=1` 会输出诊断日志到 journal。

`--status` 里的 `parser_level` 是**当前 `.so` 实际写入的卷级别**。预编译的 `.so` 若早于源码改动，该字段会显示 `linear` 而源码是 `basic`，此时必须在 x86-64 Linux 上重编才会生效。

## 链路追踪（排障用）

SMR 盘在链路退化时会先降速（6.0 → 3.0 → 1.5 Gbps）再断链，而 `dmesg` 是环形缓冲、寄存器状态在重启后消失，事后往往什么都查不到。`app/bin/ata_trace.py` 把证据落到磁盘：

```bash
python3 app/bin/ata_trace.py --install-service    # 安装并启动 systemd 单元
python3 app/bin/ata_trace.py --report             # 查看当前状态与历史事件
python3 app/bin/ata_trace.py --foreground         # 前台运行（调试）
python3 app/bin/ata_trace.py --uninstall-service  # 移除
```

产物在 `<var>/trace/`：

| 文件 | 内容 |
|---|---|
| `ata-events.log` | 过滤后的内核消息（ata/ahci/libata/SError/超时/复位/dm-zoned），2 MB 轮转，留 3 份 |
| `ata-state.jsonl` | 每 10 秒一次快照：各 ata 端口的 `sata_spd`/`sata_spd_limit`、盘的型号序列号与 `zoned` 状态、libata `spdn_cnt`（降速次数）与 `ering`（错误环）、dm 映射、`/vol*` 挂载 |
| `ata-incident-*.json` | 检测到降速/掉链路/盘消失的瞬间，立刻落一份完整快照 + 最近 200 行内核日志 |

`spdn_cnt` 是最直接的指标：它直接记录这条链路被降速过多少次，比翻 `dmesg` 可靠。

追踪器只读 sysfs 和内核日志，**不下发复位、不写设备、不碰映射**。寄存器级信息（PxSSTS/PxSERR）sysfs 拿不到，需要内核模块的 `dump_ports=1`，追踪器刻意不加载模块——在链路已经不稳的时候加载模块风险更大。

## 目录结构

```
manifest              应用元数据（版本号在这里改）
cmd/                  飞牛安装 / 升级 / 卸载 / 启停脚本
config/               权限与资源声明
app/bin/              后端二进制、USB 网关和扫描脚本（Python）
app/compat/           内核模块、smr-parser、dmzadm 及其源码
app/www/              Web 界面
app/ui/               飞牛桌面入口配置和图标
app/docs/             应用内说明文档
```


## 许可证

本项目以 [GNU General Public License v3.0](LICENSE) 发布。

`app/compat/dmzadm` 来自 Western Digital 的 [dm-zoned-tools](https://github.com/westerndigitalcorporation/dm-zoned-tools)（GPL-3.0），源码见 `app/compat/source/dm-zoned-tools.tar.gz`。
