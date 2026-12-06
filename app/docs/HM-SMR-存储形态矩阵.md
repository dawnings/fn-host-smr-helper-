# HM-SMR 存储形态矩阵

> 全部数据来自在 10.0.0.55（mediabox）上的实测，不是理论值。硬件：HGST HC620 14TB ×3，
> SATA 接在 YLB3118（20c3:3118）扩展卡上，链路 PCIe 8.0 GT/s ×2，每口 SATA 6.0 Gbps。
> 测量日期 2026-12-06，fnOS 1.2.1202。

## 一、硬件与容量事实

| 项 | 值 |
|---|---|
| 型号 | HGST HC620（HSH721414ALE6M0 / ALN6M0） |
| 容量 | 14 TB 标称 / 12.7 TiB 可用 |
| 区带 | 52156 个 × 256 MiB |
| 传统区带 | 524 个 = 131 GiB（元数据用，不算浪费） |
| `max_open_zones` | 128 |
| 写指针约束 | SATA ZAC **没有 zone append**，只能按区带顺序写 |

顺序写是 SMR 的强项；随机写会不断触发区带回收，这是各文件系统表现拉开差距的根本原因。

## 二、七种形态对比

| 形态 | 挂载点 | 飞牛可见 | 可用容量 | 顺序写 | 顺序读 | 删除回收 | 2000 小文件 |
|---|---|---|---|---|---|---|---|
| XFS（zoned） | `/vol00/<名字>` | 否 | 12.7 TiB | **234** | **237** | **100%** | 0.7 s |
| 飞牛空间（XFS） | `/vol<N>` | **是** | 12.7 TiB | **234** | **237** | **100%** | 0.7 s |
| F2FS（zoned） | `/vol00/<名字>` | 否 | 12.7 TiB − 190 GB | 204 / 161† | 209 / 218† | 正常 | **0.2 s** |
| 飞牛空间（F2FS） | `/vol<N>` | **是** | 12.7 TiB − 190 GB | 204 / 161† | 209 / 218† | 正常 | **0.2 s** |
| Btrfs（zoned） | `/vol00/<名字>` | 否 | 12.7 TiB | 接近盘速 | 接近盘速 | **✗ 死锁** | 一般 |
| zonefs | `/vol00/<名字>` | 否 | **128.7 GiB** | 最快 | 最快 | **✗ 不能删** | 不适合 |
| dm-zoned（原生，旧） | `/vol<N>` | 是 | 12.7 TiB | 严重劣化 | — | 写放大 | 不适合 |

单位 MiB/s。† 前一个是缓冲 I/O，后一个是 O_DIRECT。

「飞牛空间」走 dm-linear 映射，实测零开销，性能与同文件系统的外置形态**完全一致**。

## 三、故障模式

| 形态 | 问题 | 触发条件 | 后果 |
|---|---|---|---|
| **Btrfs（zoned）** | 空间无法回收 | 填充到 **65.5%** | ENOSPC 死锁，删不掉东西，只能重新格式化 |
| **zonefs** | 不能删除 | `rm` 任何文件 | EPERM；每个区带是只能追加的文件 |
| **zonefs** | 容量极小 | 一直存在 | 只有传统区带部分可用，**128.7 GiB** |
| **dm-zoned** | 写放大 | 随机区回收 | 大文件复制可能慢到不可用 |
| **F2FS** | 容量虚高 | 一直存在 | 预占约 1.3%（14T 盘 190 GB）做 GC，飞牛算成已用 |
| **飞牛空间（XFS/F2FS）** | 被误判「已损坏」 | 飞牛按 LVM 卷组查健康 | 裸盘上的文件系统没有 LVM 元数据 → 判损坏。**已由兼容层修复** |
| **飞牛空间（XFS/F2FS）** | 硬盘页显示「未使用」 | 同上 | 飞牛找不到成员盘。**已由兼容层修复** |
| **飞牛空间（XFS/F2FS）** | trimacl 不可用 | 一直存在 | fnOS ACL 走 btrfs/ext4 内核补丁。**已由 xattr 回落修复** |
| **飞牛空间（全部）** | 「尝试修复」毁盘 | 用户点击 | 飞牛执行 `pvcreate`/`vgchange`，把 LVM 元数据写到裸盘文件系统上，**数据全丢**。兼容层已置灰按钮 |
| **所有形态** | `/vol00` 不被识别 | 只认 `/volN` 的应用 | 应用报找不到路径。需要 `/volN` 就只能用飞牛空间 |

## 四、推荐用法

| 场景 | 推荐 | 理由 |
|---|---|---|
| **影视 / 音乐库**（大文件、顺序写、读多、会删） | **飞牛空间（XFS）** | 写 234 / 读 237 MiB/s、写放大 1.00×、删除 100% 回收，七种里唯一三项全优 |
| 同上，但不需要飞牛共享/权限 | **XFS（zoned）** | 少一层 dm-linear 和飞牛登记，故障排查面更小 |
| 需要飞牛 App / 共享 / 权限访问 | **飞牛空间（XFS 或 F2FS）** | 只有 `/volN` 能被飞牛生态识别 |
| **大量小文件**（照片缩略图、文档、代码） | **飞牛空间（F2FS）** | 2000 个小文件 0.2 s vs XFS 0.7 s，快 3.5 倍；代价是 190 GB 预占、O_DIRECT 写低 15% |
| **写一次读很多的归档**（监控、只读素材） | **zonefs** | 最接近裸盘、开销最小；但只有 128.7 GiB 且不能删 |
| 已有 dm-zoned 旧卷要迁 | dm-zoned | 只为兼容，不要新建 |
| **任何新盘** | ❌ **Btrfs（zoned）** | 65.5% 就 ENOSPC 死锁 |

**一句话**：新建就上「飞牛空间（XFS）」，小文件多就换「飞牛空间（F2FS）」，两者都别把 Btrfs（zoned）和 zonefs 当日常盘。

## 五、权限（ACL）与配额

飞牛给每个用户目录（`/volN/1000`）和团队目录（`/volN/@team`）写两类数据：
**trimacl 扩展属性**（权限位）和 **project ID**（配额记账）。

| 格式 | trimacl 权限 | project ID 配额 | 实测/依据 |
|---|---|---|---|
| 飞牛空间（BTRFS） | ✔ 内核原生 | ✔ qgroups | 飞牛的 trimacl 内核补丁就是给 btrfs/ext4 写的 |
| 飞牛空间（XFS） | ✔ 经兼容层映射 | ⚠ 能设 ID，限额不生效 | 内核：`XFS (dm-4): Cannot turn on quotas for realtime filesystem`；`xfs_info` 显示 `zoned=1`，区带盘即 realtime device |
| 飞牛空间（F2FS） | ✔ 经兼容层映射 | ⚠ 文件系统支持，飞牛不认 | 需 mkfs 开 `project_quota`（否则 `chattr -p` 直接 EOPNOTSUPP）；开了之后内核侧 `/sys/fs/f2fs/<dev>/features` 能看到 `projquota quota_ino`，但飞牛界面仍判不可用 |
| 外置（XFS/F2FS/Btrfs/zonefs） | — | — | 挂 `/vol00`，不参与飞牛权限体系 |

### f2fs 的 project_quota 特性（重要）

`mkfs.f2fs` 默认**不开** project quota。不开的下场：

```
chattr: Operation not supported while setting project on /vol6/1000
```

飞牛给用户目录设 project ID 失败 → 用户目录、团队目录、应用目录全都建不出来。
这个特性**只能在 mkfs 时决定，事后无法补**，卷建错只能重新格式化。
本应用从 0.1.33 起自动带 `-O extra_attr,project_quota`，挂载带 `prjquota`。

验证方法（应当输出 `TrimACLConvSucc`）：

```
journalctl -b | grep -E 'StartTrimACLConv|TrimACLConvSucc'
getfattr -d -m - /volN/1000          # 应看到 user.smr_trim_acl
getfattr -d -m - /volN/@team         # 应看到 trusted.trim_team_id + user.smr_trim_acl
chattr -p 1000 /volN/1000            # rc=0
```

### 配额（容量限额）：两种 SMR 空间都用不了

这是**实测结论**，不是配置问题：

| 层 | XFS（zoned） | F2FS |
|---|---|---|
| 内核/文件系统 | ✗ 直接拒绝 | ✓ 已启用 |
| 依据 | `Cannot turn on quotas for realtime filesystem` | `/sys/fs/f2fs/dm-N/features = blkzoned, extra_attr, projquota, quota_ino, pin_file` |
| 飞牛层 | ✗ 无代码路径 | ✗ 无代码路径 |

飞牛的配额实现只覆盖它自己的两种文件系统：btrfs 走 qgroups、ext4 走 prjquota。
它按文件系统类型分支，**没有 XFS / F2FS 的路径**，所以界面上判定为不可用。

> 注意：数据库里 `storage` / `user_storage` 两张表是云存储（115 Open、WebDAV）
> 用的，与本地空间配额无关 —— 本地配额完全靠文件系统实现。

**结论**：要按用户限容量，只能用飞牛空间（BTRFS）。

### XFS 的配额限制（内核硬限制）

```
XFS (dm-4): EXPERIMENTAL zoned RT device feature enabled. Use at your own risk!
XFS (dm-4): 51632 zones of 65536 blocks (128 max open zones)
XFS (dm-4): Cannot turn on quotas for realtime filesystem
```

区带盘被 XFS 当作 realtime device，而 XFS 不允许在 RT 文件系统上启用配额。
挂载时传 `prjquota` 会被静默忽略，`/proc/mounts` 仍显示 `noquota`。
**后果**：权限位和 project ID 都能写，飞牛建目录正常，但**容量限额不会生效**。
要限额必须用 btrfs。

## 六、并发与带宽实测

三块 SMR 盘**同时**顺序读写（各 4 GB），全部挂在一张 YLB3118 上：

```
并发写  19.0 s   合计 646.3 MiB/s   (234.1 + 220.8 + 215.6)
并发读  18.7 s   合计 656.4 MiB/s   (235.8 + 225.6 + 219.0)
```
| 检查项 | 压测前 | 压测后 |
|---|---|---|
| VEGBH9EY CRC / 上电 | 0 / 216 | 0 / 216 |
| VEGB6D7Y CRC / 上电 | 0 / 249 | 0 / 249 |
| VEGDW3MY CRC / 上电 | 23 / 128 | 23 / 128 |
| 温度 | 30–31 °C | 30–31 °C |
| dmesg ata/IO 错误 | — | **0 条** |

结论：x2 链路（约 2 GB/s 理论）远未饱和，三块盘各自跑满单盘顺序带宽；同时压测**没有触发任何掉盘**。
这也再次印证：掉盘是**供电 / 背板**问题，不是链路带宽或 HBA 芯片问题。

## 七、掉盘排查顺序

1. **先看 SMART 的 `Power_Cycle_Count` 是否在涨** —— 涨 = 掉电。
2. **看盘侧 CRC（属性 199）和驱动侧 reset** —— 如果两者都不涨，而盘却掉了，就是供电瞬态，换线没有意义。
3. **看是否多块盘同一秒掉** —— 同一控制器上多盘同时掉，指向共享供电或背板。
4. **加盘前估 PSU 浪涌** —— 14TB 企业盘启动电流大，多盘同时上电是最大压力点。

## 八、已知问题与限制

- **F2FS 预占 190 GB** 会被飞牛算成已用，`df` 看到 190G/13T 是正常的。
- **飞牛空间不支持 prjquota**（XFS/F2FS 均无对应语义），飞牛配额界面不可用。
- **不要点飞牛「尝试修复」**，会毁文件系统。
- **生产版后端二进制的 journal 误报**：`identify-attempts.json` 缺 `id` 字段导致每次读未完成操作报错，前端已过滤。
- 盘符重启后会漂移（`/dev/sde` → `/dev/sda` 等），本应用全程按 by-id 定位，不受影响。
