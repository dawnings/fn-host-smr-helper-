# Host-SMR 识别

## 服务与识别

分别控制自动识别、自动映射与挂载；“飞牛硬盘归属”是单独开关，开启后飞牛会把已初始化的原生 SMR 空间归属到存储空间（仅 x86 适配，重启飞牛管理服务/系统后生效）。当前版本中 HC620 4Kn 盘还不能通过 ASM SATA 芯片识别，仅有理论可行性，不承诺支持。自动识别主要用于解决硬盘经 ASM SATA 控制器后无法被系统自动识别的问题。关闭开机服务不立即卸载正在使用的空间；停止应用只停止界面后端，已注册的开机服务不受影响。

动态扫描 PCI/libata 控制器及其全部端口，不限定厂商或 PCIe 地址。系统已经枚举的设备优先使用，普通盘直接跳过。只对有明确 ZAC 证据的失败端口作有限兼容处理，无证据不强制分类、不反复复位。

模块使用运行内核对应头文件与本机编译器构建，并校验 vermagic。AHCI 私有字段布局从当前内核 BTF 获取，不复制其他内核的结构偏移；缺少构建或观测条件时明确报错。

## 控制器选项

每块 SATA 控制器可分别设置“强制关闭 NCQ”和“强制 32 位 DMA”。设置保存在配置中，并生成 smr_policy 模块与 initramfs 钩子；**重启后生效**，关闭后重启恢复系统默认。驱动内建时拒绝设置；不会在线缩减既有 DMA 分配。控制器身份在运行系统发现，不写死 PCI 地址。

## 依赖

依赖分两步：`install_callback` / `upgrade_callback`（应用文件已就位）先做**只读检查**（`app/bin/deps.py --status --no-apt --no-build`），缺什么写进安装日志；随后由应用内同一份检查（后端命令白名单 + 只读探测）决定能否继续。

安装流程**不再自动执行 apt 或源码编译**：那两步在网络不通或需要编译时会把安装卡在同一个进度点上十几分钟。需要恢复原来的自动补齐行为（例如自动化装机），在安装时设置环境变量 `SMR_INSTALL_PROVISION_DEPS=1`。缺失的格式化工具由用户在「设置 → 环境自检 → 一键补齐依赖」补齐，或按文末「命令行补齐依赖」手工处理。`install_init` / `upgrade_init` 在解包之前运行，不安装任何软件包。运行期（含内核升级之后）应用不会自行安装软件，只报告缺失项。

**hard（缺任一项拒绝安装/升级，appcenter 回滚）：**（`lvm2` / `btrfs-progs` / `util-linux` / `kmod` 缺失不会中止安装，但会在安装日志和「环境自检」里标出；可在应用内一键补齐，或按文末命令行补齐）
- 架构与包一致（x86 包要求 `uname -m` = x86_64）
- 系统命令：lsblk、blkid、wipefs、dmesg、dmsetup、udevadm、systemctl、modprobe、insmod、rmmod、modinfo、mkfs.btrfs、mount、umount、findmnt、sha256sum、LVM（pvcreate/vgcreate/lvcreate/vgchange/lvs/pvs）
- 随包 dmzadm 可执行且 `ldd` 动态库全部可解析
- dm-zoned 内核模块可用（modinfo 或内建）
- /sys/kernel/btf/vmlinux 存在；内核 config 开启 CONFIG_KPROBES/KRETPROBES/DEBUG_INFO_BTF

**compat（缺失仍可安装，但兼容识别不可用）：**
- gcc 或 gcc-12、make、ld（binutils）——后端 `--check-deps` 把它们固定为 `compat` 档，rc 只看 hard，所以缺编译器不会中止安装；`app/bin/deps.py` 里同样是 `tier="compat"` 的软依赖，缺失只在设置页显示「兼容层降级」。
- /lib/modules/$(uname -r)/build
- 内核版本 >= 6.12

**表现：**
- hard 缺失：安装/升级失败，安装日志（TRIM_TEMP_LOGFILE）逐项列出缺什么、为什么需要、建议安装方式；不会留下半安装状态。
- 仅 compat 缺失：安装期只做检查，不再自动装 `gcc`/`make`/`binutils`；需要时在设置页「一键补齐依赖」，或按文末命令行补齐。若仍缺失，安装成功但兼容识别与控制器策略不可用，安装日志和「设置 → 环境自检」会提示「兼容层降级」并给出补齐入口；`parser_inject.py` / `mountshim_inject.py` 打印的是「缺少 gcc/cc，无法编译兼容层…」，不是 subprocess 原始报错。补齐依赖后可在设置页「一键补齐依赖」重试。
- 安装/升级是唯一会自动安装软件包的时机；运行期与内核升级之后不安装任何软件包，界面只报告缺失项，需用户补齐匹配当前内核的 headers。
- 内核升级后缺新内核头文件：daemon 启动时重新检查，界面直接显示该缺失。
- 若系统软件源没有当前内核匹配的 headers，需先从飞牛对应软件源安装该版本头文件；脚本不会替换内核或安装不匹配的 headers。

**安装/卸载钩子时序**（install/upgrade/uninstall 钩子自 0.1.19 起未改动；0.1.19 于 2026-10-29 在真机实测，0.1.20 依据脚本文本复核）：
- `install_init` 在应用文件解包**之前**执行（此时 TRIM_APPDEST 不存在），当前实现只 `exit 0`：不安装依赖、不调用包内任何程序。
- `install_callback` 在应用文件就位**之后**执行：校验 Python ≥ 3.8 → 校验包内 `bin/smr-manager`、`bin/install-deps` 存在 → `deps.py --status` 只读检查缺什么 → 后端 `--check-deps` 复核（安装期不跑 apt、不编译源码；自动化装机可设 `SMR_INSTALL_PROVISION_DEPS=1` 恢复自动补齐） → 按配置同步 systemd 单元（不启动、不清盘）。hard 失败会让 appcenter 中止安装并回滚（实测应用目录被删除、appcenter 列表无残留）。
- `upgrade_init` 在文件替换前执行，只写日志说明检查已交给 callback；依赖安装与复核在 `upgrade_callback`（新文件就位后）执行，逻辑与 `install_callback` 相同。
- `uninstall_init` 在删除应用文件**之前**执行，调用后端 `--task unregister`，撤销 identify/mapping 单元、飞牛归属 drop-in 与内核侧钩子；盘上映射与文件系统保留。
- `uninstall_callback` 在卸载后只清理 `TRIM_PKGVAR`（且仅当路径等于 `/usr/local/apps/@appdata/com-dawnings-hm-smr-helper`），不影响盘上数据。
- `install_ui` / `uninstall_ui` 均为空操作；`main` 只负责 `start` / `stop` / `status` 界面后端（`bin/usb-gateway.py`，套接字 `$TRIM_APPDEST/usb-gateway.sock`），不注册也不清理开机服务。
- 命令行本地升级在 appcenter-cli 下未触发 upgrade 钩子（同版本/本地包被当作已安装），升级钩子的时序以飞牛安装器实际路径为准。

**内核侧钩子（0.1.20 审计后行为）：**
- `bin/initramfs-hook`（安装到 `/etc/initramfs-tools/hooks/smr-manager`）：仅当 `/etc/smr-manager/controllers` 存在、且 `/lib/modules/$version` 下确实有 `smr_policy` 模块时才把配置与该模块打进 initramfs；`$version` 是本次生成 initramfs 的内核，可能不是运行内核。模块缺失只告警并跳过，绝不跨内核取模块，也不会让 `update-initramfs` 失败。
- `bin/initramfs-policy`（安装到 `/etc/initramfs-tools/scripts/init-top/00-smr-manager`）：早启动读取 `controllers`，只有 PCI 身份（vendor/device/subsystem 及 root port、槽位路径）与记录完全一致时才向 `smr_policy` 下发 `ncq=` / `dma32=`，避免 PCI 地址重编号后误伤其他控制器；模块未构建或加载失败只提示并回落到系统默认。
- `bin/kernel-postinst`（安装到 `/etc/kernel/postinst.d/smr-manager`，排序早于 `zz-update-initramfs`）：内核安装后重建 `smr_policy`，校验 vermagic 一致才安装并 `depmod` + 刷新 initramfs。headers、编译器或源码缺失、构建失败、vermagic 不符，都会写 stderr 与 `/var/log/smr-manager/kernel-postinst.log` 并 `exit 0`，不会让内核包配置失败，也不再静默跳过。

## 命令行补齐依赖

界面上的「设置 → 环境自检 → 一键补齐依赖」和下面这些命令走的是同一个函数（`app/bin/deps.py`）。没有界面、或者界面报错难以定位时，直接用它。

```bash
APP=/usr/local/apps/@appcenter/com-dawnings-hm-smr-helper
VAR=/usr/local/apps/@appdata/com-dawnings-hm-smr-helper
```

**只体检，不改任何东西**

```bash
python3 "$APP/bin/deps.py" --status --no-apt --no-build --root "$APP" --var "$VAR"
```

**补齐（等同界面按钮）**

```bash
python3 "$APP/bin/deps.py" --install --root "$APP" --var "$VAR"
```

**拆开跑，定位是 apt 还是编译的问题**

```bash
# 只走 apt，不编译
python3 "$APP/bin/deps.py" --install --no-build --root "$APP" --var "$VAR"

# 只源码编译，编译上限放宽到 30 分钟
python3 "$APP/bin/deps.py" --install --no-apt --build-timeout 1800 --root "$APP" --var "$VAR"

# 结构化结果
python3 "$APP/bin/deps.py" --install --json --root "$APP" --var "$VAR" | python3 -m json.tool
```

`--install` 始终返回 0：补齐失败只写进报告，不会让安装流程失败。

**手工装系统依赖**

```bash
apt-get update
apt-get install -y lvm2 btrfs-progs util-linux kmod
apt-get install -y gettext uuid-dev libblkid-dev liburcu-dev zlib1g-dev \
                   libedit-dev pkg-config autoconf automake libtool
```

**手工编译 xfsprogs（bookworm 只有 6.1，需要 ≥ 6.15）**

```bash
cd /tmp
curl -LO https://cdn.kernel.org/pub/linux/utils/fs/xfs/xfsprogs/xfsprogs-6.15.0.tar.xz
tar xf xfsprogs-6.15.0.tar.xz && cd xfsprogs-6.15.0
./configure --prefix=/usr && make -j2 && make install
mkfs.xfs -V
```

没有 gettext 时 `configure` 会因缺 `msgfmt` 直接 FATAL。`msgfmt` 只用于生成翻译，二进制用不到，可以放个空壳绕过：

```bash
mkdir -p /tmp/shim
printf '#!/bin/sh\nout=\nfor a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done\n[ -n "$out" ] && : > "$out"\nexit 0\n' > /tmp/shim/msgfmt
chmod +x /tmp/shim/msgfmt
PATH=/tmp/shim:$PATH ./configure --prefix=/usr
```

**手工编译 zonefs-tools（autotools 工程，必须先 autogen）**

```bash
cd /tmp
curl -LO https://deb.debian.org/debian/pool/main/z/zonefs-tools/zonefs-tools_1.6.0.orig.tar.gz
tar xf zonefs-tools_1.6.0.orig.tar.gz && cd zonefs-tools-1.6.0
./autogen.sh && ./configure --prefix=/usr && make && make install
mkzonefs --version
```

**确认结果**

```bash
mkfs.xfs -V ; mkfs.btrfs --version ; mkzonefs --version
```

**看日志**

```bash
tail -50 "$VAR/server.log"              # 网关日志 + 每条执行的命令与退出码
cat "$VAR/deps-install.json"            # 最后一次补齐的逐项结果
cat "$VAR/deps-install.progress.json"   # 卡住时的当前步骤（实时刷新）
```

## 已知风险：兼容识别的盘在运行中掉线

兼容识别依赖按运行内核临时构建的模块。若已识别的盘在运行中掉线（链路复位后未恢复），内核可能暂时不再枚举该盘，映射与挂载会随之消失；**盘上数据不受影响**。此时到“识别”页执行一次“手动识别”，应用会重新识别并恢复映射/挂载。

## 单盘管理

管理页提供“格式化为外置盘”和“格式化为飞牛存储”。需完整序列号确认，已使用盘拒绝格式化；原生空间先在飞牛删除，再解除映射。

挂载依据当前实际 dm-zoned/Btrfs 或 dm-zoned/LVM/Btrfs 层级判断，并校验 UUID，不以保存的用途标签替代格式检测。飞牛原生初始化为一次性操作。完成后请到飞牛「存储空间管理」挂载该空间；如果空间显示“权限未适配”，点击该提示完成 ACL 转换（数据保留）。后续由飞牛处理；外置盘由应用挂载。

原生初始化受飞牛组件版本门控：storage.hdl 哈希不在适配表内时，原生按钮禁用并提示。卸载撤销自身服务与启动单元，保留磁盘数据与当前映射。

硬盘页显示的存储空间与成员盘信息由 `compat/smr-parser.so` 补全，它通过 `trim_main` 的 `LD_PRELOAD` 注入；安装与升级自动注入，卸载自动撤销。

### 适配表校准（手动，不自动）

后端二进制里编译了一份 storage.hdl 的哈希当门控。飞牛更新存储处理程序后哈希
就过期，硬盘归属功能会被拒绝。

校准会**改写本应用自己的可执行文件**（同长度原地替换，自动生成 `.bak` 备份）
并重载后端，所以不做成安装/升级时的自动行为 —— 由用户明确触发，两个入口：

- 设置页「飞牛硬盘归属」那一行的**校准适配表**按钮；
- 打开归属开关时自动先校准一次（开关本身就是「我要用这个功能」的明确意图）。

安装/升级时不改写二进制，只做一次**只读检查**并写进安装日志：

```
注意：storage.hdl 已变化（当前 xxxxxxxx…，适配表 yyyyyyyy…）。硬盘归属功能
需要到设置页「飞牛硬盘归属」点「校准适配表」才会恢复；安装/升级不会自动改写
本应用的二进制。
```

命令行等价操作（检查只读、校准才写）：

```bash
python3 /usr/local/apps/@appcenter/com-dawnings-hm-smr-helper/bin/parser_inject.py --check-allowlist   # 只检查
python3 /usr/local/apps/@appcenter/com-dawnings-hm-smr-helper/bin/parser_inject.py --patch-allowlist  # 真校准
```

飞牛升级后若硬盘页的存储空间信息消失，先看解析器是否还能加载（libppjson 的
C++ 符号缺失会自动跳过注入，不会破坏 `trim_main`），再决定要不要校准适配表。


## 打包与签名

自 2026-12 起飞牛要求 FPK 带开发者证书签名，未签名包在支持的设备上会提示
「未经验证应用」，上架审核也会被拒。

### 工具版本

需要 **fnpack 1.3.4 及以上** —— 旧版（1.2.3）没有 `cert` 子命令，也没有签名能力。

macOS Apple Silicon：

```bash
curl -L -o fnpack https://static2.fnnas.com/fnpack/fnpack-1.3.4-darwin-arm64
chmod +x fnpack && sudo mv fnpack /usr/local/bin/fnpack
```

### 首次导入证书

```bash
fnpack cert import -key ./developer.key -crt ./developer.crt
fnpack cert status
```

`cert status` 会显示 subject、有效期和文件位置。证书装在
`~/Library/Application Support/fnpack/certificates/`；导入只做本地校验。

### 打包

```bash
fnpack build
```

导入过证书后默认签名。产物里应出现签名元数据，没有就说明工具不是签名版：

```
META-INF/developer.crt
META-INF/signature.json      RSA-SHA256 + certificate_sha256
META-INF/checksums.json
```

`fnpack build --nosign` 仅用于本地调试，不能上架。也可显式指定证书：

```bash
fnpack build --key ./developer.key --cert ./developer.crt
```
## socket 暴露面

应用**不监听任何 TCP 端口**，只用两个 Unix domain socket：

```
usb-gateway.sock   本应用创建，前端经飞牛 Web 层访问这里
app.sock           上游后端自己创建，网关在应用内部代理到它
```

### 只收紧自己的那个

`usb-gateway.sock` 是本应用创建的，强制 **0600**，只有 root 能连 —— 它前面
是 dmsetup、mount、psql、apt 这类 root 级操作，允许非 root 连接等于本地提权。

收紧是两道锁：

1. `restrict_socket()` 把权限 chmod 成 0600，bind 之后立刻执行；bind 之前
   已把 umask 收到 077，所以窗口期最坏也只有 0700。
2. 每个请求读 `SO_PEERCRED`，uid 不是 0 就 403 并记 `denied-nonroot` 审计。
   权限万一被改宽，这一道仍然拦得住。

`app.sock` 由后端自己创建，**权限归它，本应用只读不改**。启动日志里会记下
它的实际权限；如果它是世界可写，日志会明确提示「其他用户可写，本应用不改
它」—— 那是上游的暴露面，要收紧得在上游处理。

# 仅管理员可做写操作

飞牛门户在转发每个请求时注入两个身份头（名字取自生产后端的二进制）：

```
X-Trim-Isadmin    true / 1 表示当前登录用户是管理员
X-Trim-Userid     当前登录用户 id
```

网关据此判权限：

| 请求 | 要求 |
|---|---|
| GET / HEAD（看状态、看详情） | 不限制，普通用户可读 |
| POST / PUT / PATCH / DELETE | **必须是管理员**，否则 403 |

校验放在 dispatch() 里、路由分派之前，所以覆盖所有写路径 —— 包括本应用自己
处理的 7 个接口和转发给上游的请求，不存在漏掉的分支。

头缺失时同样拒绝（不放行）。fnOS 每个代理请求都会带，缺了说明不是从门户来的；
磁盘操作全是管理员级动作，这里选择失败即拒绝。

审计日志同时记录用户和角色：

```
audit: action=format-mount user=1000 role=admin uid=0 gid=0 pid=2846
audit: action=denied-nonadmin user=1001 role=user ...
```

逃生阀：飞牛版本差异导致门户不注入身份头时，界面会完全无法保存。

```bash
touch /usr/local/apps/@appdata/com-dawnings-hm-smr-helper/allow-nonadmin-write
```

存在时非管理员写操作放行并逐条告警。确认原因后请删掉。
### 如果界面打不开

说明飞牛 Web 层不是以 root 连接网关。临时恢复：

```bash
touch /usr/local/apps/@appdata/com-dawnings-hm-smr-helper/allow-nonroot
```

存在这个标记文件时非 root 连接会被放行，并在日志里逐条告警。确认原因后请
删掉它。

### 排查

```bash
stat -c '%a %U:%G %n' /usr/local/apps/@appcenter/com-dawnings-hm-smr-helper/*.sock
grep -E 'socket|audit:|denied-nonroot' /usr/local/apps/@appdata/com-dawnings-hm-smr-helper/server.log
```
