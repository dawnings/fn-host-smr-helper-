# host-smr-rs — smr-manager Rust 后端重建

> **状态：未上线，不随 FPK 发布。**
>
> 目前 FPK 里跑的是**生产版二进制** `app/bin/smr-manager`（md5 `fa362d60e4f5b8600fe2be840b08ed24`）。
> 本目录是它的重写实现，功能上已经补齐（识别、格式化、挂载、归属、掉盘追踪、静态页面服务），
> 但**在 NAS 上存在 HTTP 层卡死**：进程接受连接后不返回响应，会把网关拖成 502，
> 而同一份代码在 macOS 上本地 5/5 请求正常。这个问题没定位之前不要替换生产二进制。
>
> 之所以并入主仓库，是因为之前它不在任何版本管理里，改一次就可能永久丢失。
>
> 相对生产版已完成但未生效的改动：
> - `backend/data.rs`：读取 `volumes.json` 把卷记录挂到磁盘视图上（界面上「未登记 / 文件系统未确定」的根治办法，生产版靠前端兜底）
> - `backend/dropin.rs`：`has_native_space()` 同时认 `fnos-xfs` 与 `fnos-f2fs`
> - `daemon.rs`：静态文件服务（生产版本来就有）
> - `crates/sys/src/journal.rs`：只收集形如 `*.json` 且后缀可解析的记录，修掉 `identify-attempts.json` 的误报
> - `backend/data.rs`：依赖分级表提成 `DEP_CHECKS`，gcc/make/ld 归 compat 档



本目录是 **smr-manager 的 Rust 后端**（二进制名 `smr-manager`）的重建实现。
原始 Rust 源码已彻底丢失，只剩 strip 过的二进制与 Python 网关；本工程按
`rust-recover/RECOVERY-SPEC.md` 的规格、并对照 `app/bin/usb-gateway.py`
与 `app/www/app.js` 的实际契约重写。

- 版本：`0.1.21`（与 `manifest` 及生产二进制对齐）
- 依赖：**仅 serde + serde_json**，其余全部 std（离线可构建）
- 目标机：Debian 12 / 内核 6.18.18.c1274-trim / x86_64
- 代码量：17 个 `.rs` 文件，约 7475 行（含单元测试）

---

## 1. 架构

```
                    浏览器 (app/www/app.js)
                             │  fetch /app/smr-manager/api/...
                             ▼
              usb-gateway.py（fnOS 网关注册的 usb-gateway.sock）
                 │ 自己处理 7 个端点（scan/zoned-status/registry/…）
                 │ 只把 2 个端点转发给上游
                 ▼
              <root>/app.sock  ◄──── 本工程：smr-manager daemon
                 │
                 ├── daemon.rs    unix socket + 最小 HTTP/1.1 + CSRF + 路由
                 ├── backend.rs   动作模型 / 校验 / 后台任务 / 操作锁
                 │     ├── backend/data.rs          /api/state 组装
                 │     ├── backend/identify.rs      识别与磁盘生命周期
                 │     └── backend/services_impl.rs 服务开关与控制器策略
                 ├── crates/core  btf / disks / hardware / presence（只读 sysfs）
                 └── crates/sys   exec / journal / probe（进程与落盘原语）
```

### crate 布局（与规格第 1 节逐一对应）

| 规格路径 | 本工程文件 | 职责 |
|---|---|---|
| `crates/core/src/btf.rs` | [btf.rs](crates/core/src/btf.rs) | 解析 `/sys/kernel/btf/vmlinux`，取 `ahci_port_priv.rx_fis` 偏移 |
| `crates/core/src/disks.rs` | [disks.rs](crates/core/src/disks.rs) | 块设备枚举（sysfs/mountinfo/by-id） |
| `crates/core/src/hardware.rs` | [hardware.rs](crates/core/src/hardware.rs) | 控制器与 ATA 端口识别、控制器 key |
| `crates/core/src/presence.rs` | [presence.rs](crates/core/src/presence.rs) | 在位判断（host-managed 等） |
| `crates/fn-host-smr/src/main.rs` | [main.rs](crates/fn-host-smr/src/main.rs) | 入口与 CLI |
| `crates/fn-host-smr/src/daemon.rs` | [daemon.rs](crates/fn-host-smr/src/daemon.rs) | unix socket 服务、CSRF、HTTP 生命周期 |
| `crates/fn-host-smr/src/backend.rs` | [backend.rs](crates/fn-host-smr/src/backend.rs) | 业务聚合、动作分发、任务与锁 |
| `crates/fn-host-smr/src/backend/data.rs` | [data.rs](crates/fn-host-smr/src/backend/data.rs) | state 数据组装、config.json 模型 |
| `crates/fn-host-smr/src/backend/identify.rs` | [identify.rs](crates/fn-host-smr/src/backend/identify.rs) | 识别流程 |
| `crates/fn-host-smr/src/backend/services_impl.rs` | [services_impl.rs](crates/fn-host-smr/src/backend/services_impl.rs) | 服务开关实现、native.conf 登记表 |
| （新增）systemd 单元同步 | [units.rs](crates/fn-host-smr/src/backend/units.rs) | `--task reconcile-services` / `unregister`，单元模板与生产版逐字节一致 |
| （新增）trim_main drop-in | [dropin.rs](crates/fn-host-smr/src/backend/dropin.rs) | 写/删 `70-smr-manager.conf` 与 4 条门控 |
| `crates/sys/src/exec.rs` | [exec.rs](crates/sys/src/exec.rs) | 子进程调用（固定搜索路径 + 超时） |
| `crates/sys/src/journal.rs` | [journal.rs](crates/sys/src/journal.rs) | 操作日志落盘、identify-attempts |
| `crates/sys/src/probe.rs` | [probe.rs](crates/sys/src/probe.rs) | kprobe/BTF/模块装载探测 |

---

## 2. 运行方式

### 2.1 构建（离线）

```bash
cd work/host-smr-rs
cargo build --offline          # 零错误、零警告
cargo test  --offline          # 86 个单元测试
```

离线依赖已锁定在 `Cargo.lock`：`serde 1.0.229`、`serde_json 1.0.154`
（及 serde_derive / serde_core / itoa / ryu / memchr / proc-macro2 / quote / syn /
unicode-ident），全部来自本机 `~/.cargo/registry` 缓存。

### 2.2 本机（macOS / Linux 开发机）

本机没有 `/sys/class/block`、`/proc/self/mountinfo` 与 fnOS 工具链，
**daemon 能启动并正常提供 /api/state，但所有真正的磁盘动作会返回明确错误**
（这正是设计目标：不静默成功）。可以用临时目录体验协议：

```bash
BIN=target/debug/smr-manager
WORK=/tmp/smr-demo
mkdir -p $WORK/root $WORK/var $WORK/sys/class/block

$BIN --root $WORK/root --var $WORK/var --sysfs $WORK/sys &
sleep 1
# 另开一个终端，用 curl 走 unix socket：
curl --unix-socket $WORK/root/app.sock http://localhost/api/state | python3 -m json.tool
```

其它 CLI（与原二进制一致）：

```bash
smr-manager --version            # SMR Manager daemon 0.1.21
smr-manager --help
smr-manager --deps               # 依赖自检（JSON，对应 state.dependencies）
smr-manager --fis-offset         # 从 BTF 取 rx_fis 偏移（JSON）
smr-manager --check-kprobe-abi   # AHCI 探针 ABI 报告（JSON）
smr-manager --task identify      # 同步跑一次识别后退出
```

### 2.3 目标机（Debian 12 / fnOS）的真实布局

飞牛应用的实际部署路径（与下面「目标机」老示例的 `/var/apps/...` 不同，以真机为准）：

```text
/usr/local/apps/@appcenter/smr-manager/          # --root
  ├── bin/smr-manager                            # 本二进制
  ├── bin/*.py                                   # 网关与兼容脚本（不改）
  ├── compat/{smr-parser.so,dmzadm,...}
  ├── app.sock                                   # 本后端监听
  └── usb-gateway.sock                           # Python 网关监听
/usr/local/apps/@appdata/smr-manager/            # --var
  ├── config.json  native.conf  association.enabled
  ├── journal/  modules/
/etc/smr-manager/{controllers,speed,alpm}
/etc/systemd/system/smr-manager-{identify,mapping,alpm,automount}.service
/etc/systemd/system/trim_main.service.d/70-smr-manager.conf   # §10
```

由 Python 网关拉起（网关进程自己 spawn 后端，不需要单独 start）：

```bash
python3 /usr/local/apps/@appcenter/smr-manager/bin/usb-gateway.py \
    --root /usr/local/apps/@appcenter/smr-manager \
    --var  /usr/local/apps/@appdata/smr-manager
```

网关侧（`usb-gateway.py`）会用同样的参数拉起本 daemon，并等待
`<root>/app.sock` 出现后再开始转发，所以 socket 路径与 CLI 参数必须完全一致。

daemon 本身不需要单独的 systemd 单元（由网关 spawn）。需要开机跑的是
`--task identify` 与 `--task mapping` 两个 oneshot 单元，它们由
`--task reconcile-services` 按 `config.services` 自动生成/启用，内容与生产版逐字节一致（§10、§12.1）。

---

## 3. 接口契约

### 3.1 端点（只有两个，与规格第 2 节一致）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/state` | 完整状态（含 `csrf`） |
| POST | `/api/action` | 动作分发，**必须带 `X-CSRF-Token`** |

同时接受 fnOS 网关转发时的 `/app/smr-manager` 前缀
（`/app/smr-manager/api/state` 等价于 `/api/state`）。
未知路径一律 404，已知路径方法不符 405，CSRF 失败 403。

### 3.2 /api/state 顶层字段

`csrf`、`version`、`services{}`、`association_supported`、`dependencies{}`、
`controllers[]`、`controller-options[]`（规格里的旧键，内容同 controllers）、
`disks[]`、`lvm[]`、`config{}`、`job`、`warnings[]`、`error`。

`disks[]` 同时满足两处契约：

| 规格第 3 节的键 | 前端 app.js 的键 |
|---|---|
| `serial` `id` `dm` `vg` `uuid` `mode` `state` | `name` `model` `size` `format` `mounts[]` |
| `block-device-present` | `managed{mode,dm,vg,uuid,id}` |
| `storage-driver-without-block-device` | `mapping_active` |
| `host-managed` `busy` `error` `selected` | `vg_active` |

`controllers[]`：`identity`、`driver`、`address`、`note`、`ports[{name,ata,index,occupied,disks[]}]`、
`policy{disable_ncq,dma32}`、`policy_supported`。

### 3.3 /api/action 动作

请求体统一为 JSON，字段 `action` + 各动作参数；后台执行，立即返回
`202 {"accepted":true,"operation":"..."}`，前端通过轮询 `state.job` 拿结果
（`running|done|failed` + `output`）。

| action | 参数 | journal operation | 实现状态 |
|---|---|---|---|
| `identify` | — | `identify` | 真实：枚举 host-managed 盘 → `dmzadm --start` → 登记 config.json |
| `identify-force` | `port` | `identify` | 真实：端口校验 → BTF 偏移 → `insmod smr_sata` → 读 evidence → `rmmod` |
| `activate` | `serial` | `activate` | 真实：`dmzadm --start` + `vgchange -ay` |
| `mount` | `serial` | `mount` | 真实：`mount -t btrfs /dev/mapper/<dm> /vol00` |
| `unmount` | `serial` | `mount`（detail 卸载） | 真实：`umount` |
| `release` | `serial` | `release` | 真实：未挂载才允许 → `vgchange -an` → `dmzadm --stop` → 删登记 |
| `policy` | `controller`, `disable_ncq`, `dma32` | `policy` | 真实：写 config.json + /etc/smr-manager/controllers |
| `service` | `feature`, `enabled` | `service-identify` / `service-mapping` / `service-association` | 真实：marker + config.json + native.conf |
| `initialize` | `serial`, `device`, `mode`, `confirm` | `initialize` | 真实编排（dmzadm/lvm/mkfs.btrfs），需目标机工具链 |

校验失败（缺字段、未知动作、序列号不匹配、非管理员开启归属）**同步返回 4xx**，不会排队。

---

## 4. 落盘格式

### 4.1 journal（严格按规格第 5 节）

目录 `<var>/journal/`，文件名 `<op>-<serial|id>-<epoch>-<seq>.json`，
固定 7 个字段（与二进制里 `struct Journal with 7 elements` 一致）：

```json
{
  "id": "service-mapping-config-1796355307-0",
  "operation": "service-mapping",
  "state": "done",
  "step": 1,
  "detail": "关闭自动映射与挂载",
  "error": null,
  "updated": "2026-12-04T03:35:07Z"
}
```

- 原子写：先写 `.tmp`，`chmod 0600`，再 `rename`；目录 `0700`。
- `state` ∈ `running|done|failed`；`updated` 是 RFC3339 UTC（自己实现，不引 chrono）。
- `<op>` 取值：`activate`、`initialize`、`identify`、`mount`、`policy`、`release`、
  `service-mapping`、`service-identify`（另加 `service-association`）。
- 服务类动作没有序列号，subject 固定写 `config`，文件名仍是 4 段。

`<var>/journal/identify-attempts.json`：`{ boot_id, counts: { "<key>": n } }`，
boot_id 变化自动清零。

### 4.2 config.json（规格第 6 节，4 个字段）

```json
{
  "schema_version": 1,
  "services": { "association": false, "identify": true, "mapping": true },
  "disks": [
    { "serial": "W501ABCD", "id": "/dev/disk/by-id/ata-...", "dm": "SMR_W501ABCD",
      "vg": "trim_1", "uuid": "8b0c...", "mode": "native" }
  ],
  "controllers": { "8086|a352|8086|a352|0000:00:17.0": { "disable_ncq": true, "dma32": false } }
}
```

- `Record` 6 字段（serial/id/dm/vg/uuid/mode），upsert 按 serial 去重。
- 原子写、`0600`；缺失或损坏时回落到默认配置并在 `state.warnings` 里报告。

### 4.3 其它

- `<var>/native.conf`：`identify=` / `mapping=` / `association=`，供 initramfs 钩子读。
- `/etc/smr-manager/controllers`：每行 `<controller-key> <ncq> <dma32>`，
  `ncq` 为 `0` 表示强制关闭 NCQ，`dma32` 为 `1` 表示强制 32 位 DMA。
- 控制器 key 严格为 `<vendor|dev|subv|subd|pci-path>`，如 `8086|a352|8086|a352|0000:00:17.0`。

---

## 5. 哪些是真实实现，哪些是占位

### 5.1 真实实现（有单元测试覆盖，或可在目标机直接跑）

| 能力 | 说明 |
|---|---|
| HTTP/1.1 over unix socket | 手写请求行/头/Content-Length 解析，30s 读写超时，431/413/408/405/404/403/500 |
| CSRF | `/dev/urandom` 取 16 字节 → 32 位十六进制；**常数时间比较**；每次启动重新生成 |
| BTF 解析 | 真解析 BTF header / type section / string section，支持 struct/union 成员与 bitfield 编码 |
| rx_fis 偏移 | 从 `/sys/kernel/btf/vmlinux` 取 `ahci_port_priv.rx_fis` 的字节/位偏移 |
| 块设备枚举 | sysfs `class/block`；序列号三级兜底（`device/serial` → `vpd_pg80` → `wwid`）；`dm/name`、`dm/uuid`、`holders`、`slaves`、`queue/zoned` |
| LVM 卷组 | 由 sysfs 的 `dm/uuid`（`LVM-` 前缀）+ `dm/name`（`vg-lv`，`--` 转义）推导活动 VG/LV，不依赖 `lvs`；`state.lvm[]` 输出、`vg_active` 用它判定 |
| 挂载点 | 真解析 `/proc/self/mountinfo`（含 \040 转义），按 major:minor 关联 |
| 稳定 id | `/dev/disk/by-id` 符号链接解析（词法规整，不依赖 canonicalize） |
| 控制器/端口 | `class/scsi_host` → 真实路径取 PCI 地址与 ataN；`port_no-1` 作 index；`class/scsi_device` 判断端口占用 |
| 在位判断 | host-managed / block-device-present / storage-driver-without-block-device / usb-device-present |
| 依赖自检 | 14 个外部命令 + BTF 可用性，区分 hard/compat |
| journal | 文件名、7 字段、原子写、权限、seq 分配、boot_id 计数 |
| config / native.conf / controllers | 读写、合并、原子落盘、格式校验 |
| 动作编排 | 9 个动作全部分发到真实实现（调 dmzadm / lvm / mount / insmod / vgchange / mkfs.btrfs） |
| 后台任务 | 单任务槽、`state.job` 轮询、失败原因透出；`create_new` 语义的操作锁（6h 残留自动清理） |
| 鉴权 | 开启硬盘归属要求 `X-Trim-Isadmin: true`（对应二进制里的 isadmin 头） |

### 5.2 依赖目标机环境（本机会返回明确错误，不是占位）

这些动作的**代码路径是完整的**，但本机没有对应工具/内核设施，因此会返回清晰错误：

- `identify` / `activate` / `release` / `initialize`：需要 `compat/dmzadm`（或 PATH 里的 `dmzadm`），
  否则报 "缺少 dmzadm（…与 PATH 中都没有），无法管理 dm-zoned 映射"。
- `identify-force`：需要目标机内核 BTF、`libahci`，以及 `<var>/modules/**/smr_sata.ko`；
  缺失时报 "未找到 smr_sata.ko…请先在目标机编译 compat 模块"。
- `mount`：需要 root 才能写 `/vol00`（可用 `SMR_MOUNT_ROOT` 覆盖）。
- `policy`：写 `/etc/smr-manager/controllers` 需要 root；失败时会**明确告知**
  "已保存 config.json，但写入 /etc/... 失败，initramfs 策略未更新"，不会假装成功。

### 5.3 刻意未实现（超出 Rust 后端范围）

1. **归属适配表的哈希白名单**：生产版 0.1.21 会把 `/usr/trim/bin/handlers/storage.hdl`
   的 sha256 与编译期白名单比对，不在表内就拒绝启用归属。本重建**只检查文件是否存在**，
   不做哈希门控（按需求：旧解析器依赖 storage.hdl 内的硬编码偏移才需要白名单，
   现在的 `compat/smr-parser.so` 不含构建相关偏移）。
2. **重启 trim_main**：写入/删除 drop-in 后本实现调用 `systemctl daemon-reload`，
   并把「需重启 trim_main 或重启系统后生效」的决定留给调用方。UI 开启归属的路径由
   网关 `/api/association-enable` 用 `systemd-run --on-active=3s systemctl restart trim_main`
   完成重启（见 §10.2），与生产版分工一致。
3. **USB / zoned-status / native-registry / port-identify / release-empty-vg /
   initialize-selected / association-enable**：这 7 个端点由 `usb-gateway.py` 自己处理，
   不在 Rust 侧（与规格第 2 节结论一致）。

### 5.4 与规格不一致的地方（刻意为之，已在代码注释说明）

| 项 | 规格 | 本实现 | 原因 |
|---|---|---|---|
| journal subject（服务类） | `<op>-<serial\|id>-...` | 用 `config` | 服务开关没有序列号，保持 4 段文件名 |
| 顶层控制器字段 | `controller-options` | 同时输出 `controllers`（前端实际读它）与 `controller-options` | 双向兼容 |
| services 默认值 | 未规定 | `identify=true, mapping=true, association=false` | 与前端文案"开机执行识别"一致 |
| 授权 | 未规定 | **不校验** fnOS 门户身份 | 生产版对 `GET /api/state` 直接返回 403「需要飞牛管理员登录」，说明它校验门户注入的身份头；该头名称无法从网关/前端契约确定，猜错会让整个 UI 403，而 socket 本身是 root:0600 只有网关可连，故不校验（见 §12） |
| `--task unregister` 的 `/etc/smr-manager` | 递归删除 | 只删自己写的 `controllers`，目录非空则保留并提示 | 生产版会连带删掉 `alpm`/`speed`；实测该副作用具破坏性，故收窄 |
| 单元内容 | 未规定 | 与生产版逐字节一致 | 已用真机部署文件 diff 验证（§11） |

---

## 6. 与 Python 网关的行为对照

| 行为 | usb-gateway.py | 本实现 |
|---|---|---|
| socket 路径 | `<root>/app.sock` | `<root>/app.sock` |
| 启动参数 | `--root … --var …` | 同（另支持 `--sysfs`） |
| 就绪判定 | 能 connect 到 app.sock | bind 后立即可连 |
| `/api/action` CSRF | 转发 `X-CSRF-Token` | 常数时间校验，失败 403 |
| 动作异步 + 轮询 job | `state.job.status` | 相同 |
| association 二次确认 | `/api/association-enable` 内部再发 `action=service&feature=association&enabled=true` | 该请求要求 `X-Trim-Isadmin: true`，否则 403 |
| 请求体上限 | 64 KiB | 64 KiB（超出 413） |

---

## 7. 单元测试（86 个）

```bash
cargo test --offline
# smr-sys:     23 passed
# smr-core:    22 passed
# fn-host-smr: 41 passed
```

覆盖点（对应任务要求的四类必测项）：

1. **journal 文件名生成**：`journal_file_name_matches_spec`、`journal_file_name_sanitizes_and_limits_subject`、
   `parse_suffix_roundtrip`、`log_allocates_incrementing_sequence`、`journal_has_exactly_seven_fields`、
   `rfc3339_formats_known_instant`、`attempts_are_reset_when_boot_id_changes`。
2. **state JSON 序列化**：`state_json_has_frontend_and_spec_keys`（逐键断言规格与前端字段）、
   `config_roundtrip_and_defaults`、`config_tolerates_missing_sections`、`missing_device_is_marked_missing`。
3. **action 反序列化**：`deserializes_every_action_kind`（9 个动作全覆盖）、`rejects_unknown_action`、
   `rejects_missing_required_fields`（10 组缺字段用例）、`optional_fields_default_safely`、
   `unknown_json_fields_are_ignored`、`journal_operation_names_match_spec`。
4. **CSRF 校验**：`token_has_32_hex_chars_and_is_random`、`constant_time_comparison`、
   `csrf_is_enforced_on_action`（无 token / 错 token 均 403）。

另外还有：BTF 解析（合成 BTF blob、bitfield、坏魔数、截断）、块设备枚举（假 sysfs + mountinfo +
by-id）、LVM 卷组识别（`detects_lvm_volumes_from_sysfs`、`lvm_name_unescapes_double_dash`）、
控制器端口识别（假 PCI/ata/scsi 树）、HTTP 路由（200/202/400/403/404/405）、
**真实 unix socket 端到端**（`serves_over_unix_socket`）、操作锁互斥、后台 job 完成。

---

## 8. 已知限制

- **已在真机（10.0.0.55，Debian 12 / 6.18.18.c1274-trim / x86_64）验证**，见 §11。
  仍未验证的部分：真正替换生产二进制后随开机流程跑一轮（需要重启，用户要求暂不重启）。
- `identify-force` 的"端口是否已枚举设备"只依据 `class/scsi_device`，未做 udev settle 二次确认
  （已调用 `udevadm settle`，但结果未回读）。
- 没有实现 SIGTERM 优雅退出（stdlib 无 signal handler）；socket 文件在下次启动时清理。
- HTTP 只支持 `Connection: close`，不做 keep-alive，不解析 chunked 请求。
- 单进程单任务槽：同时只允许一个磁盘动作，与前端 `state.busy` 语义一致。

---

## 9. 快速自检

```bash
cargo build --offline && cargo test --offline       # 构建 + 86 测试
target/debug/smr-manager --version                  # SMR Manager daemon 0.1.21
target/debug/smr-manager --check-deps --deps-human   # 目标机上应 hard_ok=true compat_ok=true
target/debug/smr-manager --fis-offset --sysfs /sys   # 目标机应 ok=true 且给出 byte_offset
```

---

## 10. trim_main drop-in（本次新增，最关键）

没有它飞牛看不到 SMR 盘的空间与成员盘信息，所以这是重建版必须补齐的一环。

### 10.1 写什么

路径：`/etc/systemd/system/trim_main.service.d/70-smr-manager.conf`（0644，210 字节）

```ini
[Service]
Environment=LD_PRELOAD=/usr/local/apps/@appcenter/smr-manager/compat/smr-parser.so
Environment=SMR_ROOT=/usr/local/apps/@appcenter/smr-manager
Environment=SMR_VAR=/usr/local/apps/@appdata/smr-manager
```

- 三项都是绝对路径（systemd 单元的 CWD 是 `/`，相对路径会指空）。
- `SMR_ROOT`/`SMR_VAR` 由 `--root`/`--var` 决定；`LD_PRELOAD` 固定为
  `<root>/compat/smr-parser.so`。
- md5 = `a75167d964eb1b33820851a64f66af9c`（与生产版写出的文件**逐字节相同**，§12.3）。

实现：[`crates/fn-host-smr/src/backend/dropin.rs`](crates/fn-host-smr/src/backend/dropin.rs)。

### 10.2 门控（4 条，全部满足才写）

| # | 条件 | 不满足时的文案 |
|---|---|---|
| 1 | 归属已开启：`<var>/association.enabled` 存在 **且** `config.services.association=true` | 不写也不报错（按未开启处理） |
| 2 | 解析器存在：`<root>/compat/smr-parser.so` | `归属同步失败：缺少归属库 …` |
| 3 | 至少一个已初始化原生空间：`config.disks` 里有 `mode=native` 记录 | `归属同步失败：没有已初始化的飞牛原生空间，无法启用归属` |
| 4 | 飞牛存储处理器存在：`/usr/trim/bin/handlers/storage.hdl` | `归属同步失败：缺少飞牛存储处理器 …，无法启用归属` |

第 1、3、4 条的判定逻辑与文案都是从生产版**实测**出来的（临时 var 里 `disks:[]` 时会
打印「没有已初始化的飞牛原生空间，无法启用归属」）。注意第 3 条看的是 **config.json 里
登记过的记录**，不是实时 dm 设备——所以盘已经重建成 xfs-zoned、`/dev/mapper` 不存在时，
只要登记还在就仍然会注入。

生产版在第 4 条之后还有一层 `storage.hdl` 的 sha256 白名单；本重建按需求跳过（§5.3）。

### 10.3 幂等与删除

- 内容已一致 → 不重写、不 `daemon-reload`（第二次运行输出「服务状态与配置一致，无需同步」）。
- 归属关闭 → 删除 drop-in 并 `daemon-reload`；文件本来不存在时静默。
- 单元同步与 drop-in 同步互不影响：单元正常但归属被门控拦下时，整体仍 rc=0，
  只多打印一行「归属同步失败：…」（与生产版一致）。

### 10.4 与 Python 网关的分工

`/api/association-enable`（由 Python 网关处理）流程是：写 marker → 轮询后端 job →
确认 marker 存在 → `systemd-run --on-active=3s systemctl restart trim_main.service`。
**重启由网关负责**，后端只负责把 drop-in 落盘，两边不重复重启。

> 已知冲突点：`app/bin/parser_inject.py --apply`（安装钩子调用）写的是**精简版**
> drop-in（只有 `LD_PRELOAD` 一行 + 注释头，160 字节），会覆盖后端写的 210 字节版本。
> 两者都能工作（精简版缺 `SMR_ROOT`/`SMR_VAR`，解析器会退回默认路径），但内容不一致。
> 以 `--task reconcile-services` 或应用内开关归属为准，可把 210 字节版本写回。

---

## 11. 编译链：怎样产出 x86_64 Linux 二进制

开发机是 macOS/aarch64，目标机是 Debian 12/x86_64。**推荐在 NAS 上直接装 rustup 编译**
（比 docker 快，迭代无需重建镜像）。

### 11.1 开发机（只跑单测，不产出目标二进制）

```bash
cd work/host-smr-rs
cargo build --offline && cargo test --offline    # 86 个测试
```

### 11.2 NAS 上装 rustup（推荐，已在 10.0.0.55 实测可用）

```bash
# 1) 装 rustup（static.rust-lang.org 可达；crates.io 也可达，无需 vendor）
cd /tmp
curl -L -o rustup-init \
  https://static.rust-lang.org/rustup/dist/x86_64-unknown-linux-gnu/rustup-init
chmod +x rustup-init
HOME=/root ./rustup-init -y --profile minimal --default-toolchain stable --no-modify-path

# 2) 确认 cargo 组件（minimal profile 有时只落 rustc）
export HOME=/root PATH=/root/.cargo/bin:$PATH
rustup component list --installed          # 应含 cargo-x86_64-unknown-linux-gnu
rustc --version && cargo --version

# 3) 传源码并编译
tar czf /tmp/smr-rs.tar.gz -C work/host-smr-rs --exclude=target --exclude=.git .
scp /tmp/smr-rs.tar.gz <nas>:/tmp/ && ssh <nas> \
  'rm -rf /tmp/smr-rs && mkdir -p /tmp/smr-rs && tar xzf /tmp/smr-rs.tar.gz -C /tmp/smr-rs'
ssh <nas> 'export HOME=/root PATH=/root/.cargo/bin:$PATH && cd /tmp/smr-rs && cargo build --release --locked'
# 产物：/tmp/smr-rs/target/release/smr-manager
```

踩过的坑（都已在脚本里规避）：

1. `sudo bash -c` 会继承 `HOME=/home/fanchen`（该目录不存在），rustup 会把工具链装到
   奇怪的位置 → **必须显式 `export HOME=/root`**。
2. `--profile minimal` 有时只装 `rustc`+`rust-std`，`cargo` 组件状态是「已安装」但
   二进制不在 toolchain 的 `bin/` 里 → `rustup component remove cargo && rustup component add cargo`。
3. 首次 `rustup-init` 用时 >2 分钟，前台跑容易被截断 → 放到后台作业里跑完再核对
   `rustc --version`。

### 11.3 备选：docker

NAS 上有 docker 28.5.2，但 docker hub 不可达（`registry-1.docker.io` 无响应），
需要用国内镜像源拉 `rust:bookworm`。既然 rustup 方案已跑通，未继续投入。

### 11.4 产物

```text
/tmp/smr-rs/target/release/smr-manager
ELF 64-bit LSB pie executable, x86-64, dynamically linked, stripped=no
1,439,552 bytes   md5 0a747bd8d480599f774f03fbc0e1afd1
依赖：libgcc_s.so.1, libc.so.6（Debian 12 自带）
```

比生产版（1,309,176 字节，已 strip）大，因为未 strip 且 Rust 版本/优化选项不同；
功能上无差别。需要更小的体积可加 `-C strip=symbols`。

---

## 12. NAS 验证结果（2026-12-05，10.0.0.55）

验证原则：**不替换生产二进制、不重启任何服务**。凡涉及写 `/etc` 的用例都用
`unshare -m` + `mount --bind` 把 `/etc/systemd/system`、`/etc/smr-manager`、
`/usr/trim/bin/handlers` 与 var 目录换成临时副本；`systemctl` 用打桩脚本记录调用。

脚本：[verify-nas.sh](verify-nas.sh)（`bash verify-nas.sh units|dropin-on|dropin-off|gate|identify|http|gateway|unregister`）

### 12.1 `--task reconcile-services` 创建并启用单元（逐字节比对）

```text
$ smr-manager --root /usr/local/apps/@appcenter/smr-manager \
              --var /usr/local/apps/@appdata/smr-manager --task reconcile-services
已同步单元 smr-manager-identify.service
已同步单元 smr-manager-mapping.service
rc=0
$ diff 生产部署的 identify.service  本次生成    → IDENTIFY_UNIT_EXACT（395 字节，无差异）
$ diff 生产部署的 mapping.service   本次生成    → MAPPING_UNIT_EXACT（443 字节，无差异）
```

单元模板与生产版逐字节一致（`[Unit]/Description/After/Before/[Service]/Type/RemainAfterExit/
ExecStart … --task identify|mapping / TimeoutStartSec=300 / [Install]`），
`TimeoutStartSec=300`、`Before=trim_main.service filestor_service.service` 等细节都对上了。
真实生产路径上跑（无隔离）输出「服务状态与配置一致，无需同步」，`systemctl is-enabled`
仍为 `enabled` —— 幂等、不破坏现有部署。

### 12.2 `--task identify` 识别三块 host-managed zoned 盘

```text
$ smr-manager --root …/@appcenter/smr-manager --var <var> --task identify
识别完成：新增 0 块，已登记 3 块
sdc VEGB6D7Y HGST HSH721414AL host-managed 已登记
sdd VEGDW3MY HGST HSH721414AL host-managed 已登记
sde VEGBH9EY HGST HSH721414AL host-managed 已登记
rc=0
```

三块盘的序列号、型号、`host-managed` 属性都识别到了；因为都已在 config.json 登记，
**没有触发任何 `dmzadm` 操作**（盘是 xfs-zoned 且已挂载，这点很关键）。

### 12.3 归属开启 → 写 drop-in（逐字节）

```text
$ bash verify-nas.sh dropin-on
已同步单元 smr-manager-identify.service
已同步单元 smr-manager-mapping.service
rc=0
--- 内容 (cat -A):
[Service]$
Environment=LD_PRELOAD=/usr/local/apps/@appcenter/smr-manager/compat/smr-parser.so$
Environment=SMR_ROOT=/usr/local/apps/@appcenter/smr-manager$
Environment=SMR_VAR=/usr/local/apps/@appdata/smr-manager$
--- 字节数: 210
--- md5: a75167d964eb1b33820851a64f66af9c
--- 与生产版实测字节比对: DROPIN_EXACT
--- 幂等（第二次）: 服务状态与配置一致，无需同步
```

`a75167d964eb1b33820851a64f66af9c` 与生产二进制写出的文件 md5 完全相同。

### 12.4 归属关闭 → 删除 drop-in

```text
$ bash verify-nas.sh dropin-off
rc=0
--- drop-in 目录: (空)
DROPIN_REMOVED
```

### 12.5 门控逐项

```text
(a) 缺原生盘（disks:[]）:
归属同步失败：没有已初始化的飞牛原生空间，无法启用归属
(b) 缺 storage.hdl（bind 空目录覆盖 /usr/trim/bin/handlers）:
归属同步失败：缺少飞牛存储处理器 /usr/trim/bin/handlers/storage.hdl，无法启用归属
```

(a) 与生产版文案逐字相同；(b) 生产版这里是 `sha256sum 执行失败`，
本实现改为明确的「缺少存储处理器」（因为不做哈希门控，见 §5.3）。

### 12.6 HTTP：`/api/state` 与 `/api/action`

```text
SMR Manager daemon 0.1.21 启动：…/app.sock
GET  /api/state                        -> 200
  version = 0.1.21
  services = {'association': False, 'identify': True, 'mapping': True}
  association_supported = True
  disks = 3
  csrf[:8] = 1d6876e0
POST /api/action {"action":"identify"} -> 202 {"accepted":true,"operation":"identify"}
POST 不带 X-CSRF-Token                 -> 403
```

### 12.7 现有 Python 网关代理（网关代码未改）

把重建版放进 `/tmp/v/gw/bin/smr-manager`、网关用 `--root /tmp/v/gw` 启动
（`SMR_SKIP_STARTUP_IDENTIFY=1` 避免 systemd-run），然后连 `usb-gateway.sock`：

```text
srw-rw---- /tmp/v/gw/app.sock
srw-rw---- /tmp/v/gw/usb-gateway.sock
gateway GET  /app/smr-manager/api/state   -> 200
  version = 0.1.21  services = {...}  disks = 3  csrf_len = 32
gateway POST /app/smr-manager/api/action  -> 202 {"accepted":true,"operation":"identify"}
gateway POST 不带 CSRF                    -> 403
```

### 12.8 `--task unregister`（全隔离）

```text
已 disable smr-manager-identify.service
已删除 /etc/systemd/system/smr-manager-identify.service
已 disable smr-manager-mapping.service
已删除 /etc/systemd/system/smr-manager-mapping.service
已删除 /etc/systemd/system/trim_main.service.d/70-smr-manager.conf
已删除 /etc/smr-manager/controllers
保留 /etc/smr-manager（仍有其它配置文件，未递归删除）
已撤销 identify/mapping 服务与支撑文件，现有卷和映射保持
rc=0
```

与生产版文案一致，仅最后两行不同（生产版递归删 `/etc/smr-manager`，见 §13）。

### 12.9 CLI 兼容性

| 命令 | 重建版输出 | 生产版 |
|---|---|---|
| `--task identify` / `mapping` / `reconcile-services` / `unregister` | 支持 | 支持 |
| `--task frobnicate` | stderr `未知任务：frobnicate`，rc=1 | 同（实测） |
| `--check-deps --deps-human` | `依赖检查：hard_ok=true compat_ok=true（arch=x86_64 kernel=6.18.18.c1274-trim）`，rc=0 | 逐字相同 |
| `--version` / `--help` | 打印并退出 | 不支持（会当 daemon 启动）→ 本实现是**扩展** |
| `--action … --serial …` | 同步执行并打印结果 | 实测**未实现**（忽略后进入 daemon）→ 本实现是扩展 |
| 无参数 | 启动 daemon，打印 `SMR Manager daemon 0.1.21 启动：<root>/app.sock` | 同（措辞一致） |

---

## 13. 与生产二进制（0.1.21）的差异清单

| # | 项 | 生产版 | 重建版 | 影响 |
|---|---|---|---|---|
| 1 | `storage.hdl` 哈希白名单 | 有（编译期表） | 无，只看文件是否存在 | 飞牛升级后生产版会拒绝启用归属，重建版不会 —— 按需求是期望行为 |
| 2 | 门户身份鉴权 | `GET /api/state` 无身份头 → 403「需要飞牛管理员登录」 | 不校验（socket 0600 root-only） | 换二进制后接口更宽松；UI 功能不受影响 |
| 3 | `--task unregister` 删 `/etc/smr-manager` | 递归删除（连带 alpm/speed） | 只删 controllers，非空则保留 | 更安全；卸载后 `/etc/smr-manager` 可能残留空目录 |
| 4 | 重启 trim_main | 由网关 `systemd-run --on-active=3s` 负责 | 同（后端只落盘 + daemon-reload） | 无 |
| 5 | `--task mapping` 的实现深度 | 会做真正的映射/挂载编排 | 只做幂等检查与提示，不主动 `dmzadm`/`lvm` | 当前硬件（xfs-zoned 无 dm 映射）下两者都是空操作；有 dm-zoned 盘时需补 |
| 6 | `--task identify` 输出 | 逐端口一行（`0000:00:17.0 ata1 已由系统枚举（sdb），跳过`） | 汇总行 + 逐盘一行 | 仅文案不同，`identify-force` 的端口复位路径仍是原实现 |
| 7 | `--version` / `--help` / `--action` | 不支持 | 支持 | 纯扩展，不影响既有调用 |
| 8 | 二进制体积 / 符号 | 1,309,176 字节，已 strip | 1,439,552 字节，未 strip | 无功能影响 |
| 9 | `--deps`（JSON） | 未见 | 保留 | 纯扩展 |

---

## 14. 能否替换生产二进制

**结论：可以替换，建议先灰度一轮再长期使用。** 依据：

1. 生产版 4 个 `--task` 全部实现，单元内容与 drop-in 内容**逐字节一致**（§12.1/12.3）。
2. 生产版没有 `--version`/`--help`/`--action`，所以不存在「被安装脚本的未知参数」
   问题；安装/升级钩子用到的 `--check-deps --deps-human` 与 `reconcile-services`
   输出格式一致。
3. 网关不改代码即可代理（§12.7）。
4. `GET /api/state` 的字段是前端 `app.js` 的超集（含 `disks[].serial/id/dm/vg/uuid/mode`
   与 `name/model/size/format/mounts/managed` 两套键）。

替换步骤（不要直接覆盖，先留备份）：

```bash
ROOT=/usr/local/apps/@appcenter/smr-manager
cp "$ROOT/bin/smr-manager" "$ROOT/bin/smr-manager.bak-$(date +%Y%m%d-%H%M%S)"
install -m 0755 /tmp/smr-rs/target/release/smr-manager "$ROOT/bin/smr-manager"
"$ROOT/bin/smr-manager" --root "$ROOT" --var /usr/local/apps/@appdata/smr-manager \
    --task reconcile-services          # 复核单元 + drop-in 仍是期望内容
```

回滚：把备份覆盖回去，再跑一次 `--task reconcile-services`。

**替换前必须注意的两点**：

- 替换后第一次开机/重启会由新二进制的 `--task identify`/`mapping` 接管；
  当前三块盘都是 xfs-zoned 且无 dm 映射，两者都是幂等空操作（§12.2）。
- 归属开着时新二进制会写 **210 字节** drop-in；如果之后又跑安装钩子，
  `parser_inject.py` 会把它覆盖成 160 字节精简版（两者都能工作，见 §10.4）。
