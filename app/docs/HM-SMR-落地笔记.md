# HM-SMR 在飞牛上的落地笔记

记录 Host-Managed SMR（HGST HC620 / HSH721414ALE6M0 与 ALN6M0，14TB，52156 zones × 256 MiB）在 fnOS 上的实测结论。带具体数字的结论都来自真机测量，不是文档推断。

## 一、掉盘的真正原因：盘位供电失效

长时间被误判成"信号完整性"问题。实测推翻了这条。

### 证据链

**盘在故障瞬间是"电气上不存在"**，不是"数据传错了"：

```
ata5: SATA link down (SStatus 0 SControl 310)
ata5: found unknown device (class 0)
```

`SStatus 0` 表示 DET=0，链路层压根没有 OOB 信号。全部 1154 次风暴事件都是这个形态。

**盘侧计数器全零，说明盘当时没电、记不了：**

| 字段 | VEGB6D7Y | VEGBH9EY | VEGDW3MY |
|---|---|---|---|
| ICRC 错误 | 0 | 0 | 0 |
| CRC 错误 | 0 | 0 | 0 |
| R_ERR | 0 | 0 | 0 |
| PhyRdy→PhyNRdy | 2 | 1 | 1 |
| COMRESET | 1 | 1 | 1 |

**决定性证据：Power_Cycle 增量**

| 序列号 | 故障前 | 故障后 | 增量 |
|---|---|---|---|
| VEGB6D7Y | 231 | 247 | **+16** |
| VEGBH9EY | 203 | 214 | **+10** |
| VEGDW3MY | 90 | 126 | **+35** |

一次正常断电只该 +1。**+16/+10/+35 说明故障期间盘被反复断电上电。**

另一旁证：三盘在同一秒齐灭（00:00:44、00:02:35/36/46/47、00:03:01、01:30:43、06:18:19），单根数据线解释不了，共享供电可以。而系统当时 CPU 功耗只有 4W（RAPL 实测）、负载极低，**空载仍不恢复**，指向供电通路硬失效。

### 已排除的方向

| 假设 | 排除依据 |
|---|---|
| 温度过高 | 35-38°C，终身最高 47°C，`Under/Over Temp Limit 0/0` |
| ALPM | 启动日志 `lpm-pol 1`，全端口 `max_performance` |
| ASPM | `pcie_aspm=off`，FADT 声明不支持 |
| NCQ | 已关闭（`LBA48 NCQ (not used)`） |
| 信号完整性/线材 | 盘侧 ICRC/CRC/R_ERR 全零；**且 1.5 Gbps 下仍掉 124 次** |
| 盘介质故障 | 三盘 Reallocated / Pending / Offline_Unc 全为 0 |
| 降速不够 | 6.0→3.0→1.5 仍掉 |

**换 250W 电源为 300W 后，三盘满速 6.0 Gbps 并发写入零错误、Power_Cycle 零增长。** 另外发现拔掉硬盘风扇时空闲就 49°C（有风扇 35-38°C），风扇必须装。

### 一个容易误判的坑

`UDMA_CRC_Error_Count = 23` 只在 VEGDW3MY 上出现，曾据此推断"该链路接触不良"——**错的**。查 SMART 错误日志时间戳：

```
Error 23 occurred at disk power-on lifetime: 38111 hours
  Powered_Up_Time 00:00:22.913
```

盘当前 38380 小时，最后一次错误在 269 小时前（约 11 天），且全部发生在**上电后第 22 秒**的 IDENTIFY/SET FEATURES 阶段。是历史旧账，与本次掉盘无关。

## 二、掉盘后 dm 映射失效，不用重启就能修

盘掉线后重新枚举会拿到新的 `/dev/sdX` 名字，但 dm-zoned 仍绑在已消失的设备号上，导致卷全断、btrfs 转只读。

修复顺序（实测有效，不停机不重启）：

1. `systemctl stop trim_file_monitor.service`（释放挂载占用）
2. `umount /volN`，busy 则 `umount -l`
3. **先删上层 LVM**：`dmsetup remove trim_<uuid>-0`
4. **再删下层 dmz**：`dmsetup remove SMR_<serial>`
5. `dmzadm --start /dev/disk/by-id/ata-*<serial>`（从超级块读标签，自动还原原名）
6. `pvscan --cache` + `vgchange -ay trim_<uuid>`
7. 用原参数挂载（`rw,relatime,discard=async,trimacl,space_cache=v2,subvolid=5,subvol=/`）
8. `systemctl start trim_file_monitor.service`

应用里已做成「一键修复映射」。

**dmz 超级块的标签在偏移 0x30（48），不在 0。** `dmz.h` 里 `/* 80 */` 这类注释是字段**结束**偏移，容易读错。

## 三、文件系统选型实测

同一台机器、同一批盘、3.0 与 6.0 Gbps 两种链路速率下测的。

### 汇总

| 指标 | dm-zoned | btrfs zoned | zonefs | **XFS zoned** |
|---|---|---|---|---|
| 顺序写吞吐 | 崩塌 | 145 MiB/s | 218 MiB/s | **234 MiB/s** |
| 写放大 | 2-3× | 1.0× | 1.0000× | **1.0000×** |
| 能删文件 | 可以 | 可以 | **不能（EPERM）** | **可以** |
| 删后空间回收 | 要 GC | **回收 0（死锁）** | 需离线 reset | **100% 回收** |
| 目录树 | 有 | 有 | **无** | 有 |
| 掉线容忍 | 映射失效 | 0 I/O 错 | **立刻 remount-ro** | 待测 |

### dm-zoned：随机区是性能崩溃的根源

盘上有 52156 个 zone，dm-zoned 只划 **520 个**（1%）做 random 池。文件系统元数据是随机写的，会持续填满这个池；填满后必须 GC——读旧数据、写新位置、改映射表。**这是搬运，是写放大，是性能雪崩。**

### btrfs zoned：删除会导致永久 ENOSPC 死锁

在 dm-linear 切出的 65 GiB zoned 盘上实测：

| 阶段 | used | 说明 |
|---|---|---|
| 填到 95% | 62.10 GiB | 写速稳定 138-143 MiB/s |
| 交错删 50% | 31.06 | 2.3 秒完成，写放大仅 0.002× |
| 往释放空间重写 | 42.57 | **只写 11.5 GiB 就 ENOSPC** |
| `balance -dusage=50` | 冻结 | rc=1，86 次 ENOSPC，6.5 秒放弃 |
| `rm -rf` 全部 | 42.20 冻结 | rm 也失败，fs 强制只读 |

内核现场：

```
BTRFS: Transaction aborted (error -28)
space_info DATA free=21.2GiB "is full"          <- 有空间但不可用
space_info METADATA total=256MiB zone_unusable=182MiB  <- 元数据只剩70MiB
```

**三方死锁**：DATA 有空间但不可用 + METADATA 只剩 1 个 zone 且 182/256 MiB 不可用 + balance 需要空闲 zone 才能搬（没有）+ 删除需要元数据空间（没有）。**无自愈路径，容量悬崖在 65.5%。**

其他限制：只支持 `single`（两块真盘 `-d raid1` 仍报 `zoned mode does not yet support RAID/DUP profiles`）；默认 `mkfs.btrfs` 会生成 Metadata:DUP 且能跑，但显式 `-m dup` 被拒（工具链自相矛盾）；`fstrim` 不可用。

### zonefs：架构正确，但没法当媒体库

**优点**：整 zone 独占分配，数学零碎片；掉盘前实测 218 MiB/s。

**致命缺点**：

1. **不能删**：`rm` → EPERM，`truncate` → 失败
2. **不能在线 reset**：挂载时 `blkzone reset` 全部 EBUSY，删除必须 umount→reset→mount
3. **掉线零容忍**：`remounting filesystem read-only` + 踢盘（同一次掉线 btrfs 是 0 I/O 错）
4. **呈现方式不可用**：`seq/` 下是 51632 个固定 256 MiB 的文件，名字是 zone 编号（0、1、2…），一部 4 GB 电影被拆成 16 个碎片，播放器和刮削都认不出
5. **小文件浪费惊人**：30 MB FLAC 独占 256 MiB zone = 88% 浪费

### XFS zoned：目前的答案

内核 6.15+ 原生支持。`mkfs.xfs -f /dev/sdX` 一条命令自动分割：

```
meta-data: blocks=34340864          <- 131 GiB，对应 524 个 conventional zone
realtime:  blocks=3383754752        <- 12.6 TiB，对应 51632 个顺序 zone
           rgcount=51632  zoned=1  start=34340864
```

挂载带 `max_open_zones=128`（自动匹配盘的上限）。

实测：

- 顺序写 **234 MiB/s**（437 秒写完 100 GiB）
- 写放大 **1.0000×**：物理写 209,716,720 sectors × 512 = 107,374,944,640 bytes，对 100 GiB = 107,374,182,400 bytes，差 762 字节（元数据）
- **删 40 GiB 后可用空间 100% 回来**：`avail_before=13031424 MiB → avail_after=13072384 MiB，reclaimed=40960 MiB`
- 往回收空间重写，速率 227 MB/s，无停顿（btrfs 同场景 11.5 GiB 就死）
- 100 GiB 持续写入全程温度 38°C 不变

**为什么 XFS 不会像 btrfs 那样死锁**：XFS 用 realtime extent + rmapbt，删除直接释放 realtime 组，不需要"搬半满 zone"这个动作，所以不存在那个三方互锁。

要求盘起始处 ≥1% conventional zone——HC620 正好 1.02%（524/52156）。

## 四、工作负载与选型建议

实测场景是影视库：**E 盘（1TB 机械盘）暂存 → 复制到 A/B/C/D → 读多写少、基本不删**。

- 如果确实**基本不删**：btrfs zoned 也能用，但要守「每盘写到 70-75% 就停、永不开快照」的纪律
- 如果要**能自由删**（换码率、删烂片、腾空间）：**只有 XFS zoned 满足**
- **zonefs 不推荐**用于媒体库（呈现方式不可用），除非愿意自写索引 + FUSE 层
- **dm-zoned 只用于必须被飞牛识别为存储空间的场景**，代价是性能

三块盘都不做 RAID——btrfs zoned 不支持，XFS zoned 也不适用于多盘冗余。每盘独立用途。

## 五、监控指标：`spdn_cnt` 是废的

它是 libata **EH 内部重试计数**，链路重建成功后清零，恢复后永远读到 0（三次事件全程 0 就是证明）。

**用这些代替**：

| 优先级 | 指标 | 位置 |
|---|---|---|
| 最高 | **盘符漂移** | `readlink /dev/disk/by-id/ata-*_<SERIAL>`，同序列号目标变了 = 盘掉过 |
| 高 | 链路速率 | `/sys/class/ata_link/linkN/sata_spd` |
| 中 | dmesg 增量 | `grep -cE 'SError\|hard resetting\|limiting SATA link speed\|detaching'` |
| 兜底 | by-id 是否存在 | 三盘全消失时唯一能反映的 |

## 六、其他实测事实

- HC620 常规 zone 是 **524 个**（131 GiB），位于盘**最前部**，其余 51632 个是 `SEQ_WRITE_REQUIRED`，`non-seq` 全 0，`max_open_zones=128`
- SATA ZAC **不支持 zone append**，只有 SAS ZBC / NVMe ZNS 有
- JMB585 虚报 64 位 DMA，内核强制 32 位（`controller can't do 64bit DMA, forcing 32bit`，对应上游 `105c42566a55`）
- JMB585 无温度传感器，hwmon 里只有 nvme / i915 / coretemp / drivetemp
- 该 JMB585 的 PCIe 是 5 GT/s ×1（约 500 MB/s），五口共享；AER 曾出现 `CESta: Timeout+`
- 盘符会随掉线反复重新枚举（`sdc/sdd/sde` ↔ `sdf/sdg/sdh` 互换过），**任何脚本都必须按序列号认盘**
