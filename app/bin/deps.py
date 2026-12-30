#!/usr/bin/env python3
"""Probe and install the external tools the formatting modes depend on.

Every formatting mode drives one outside helper: native needs dmzadm (shipped
in the package), btrfs-zoned needs mkfs.btrfs >= 5.12, zonefs needs mkzonefs,
and xfs-zoned / fnos-xfs need mkfs.xfs >= 6.15.  Debian bookworm ships xfsprogs
6.1 and did not always carry zonefs-tools, so on a freshly installed box those
two modes used to require a hand-built tarball.  This module makes that
automatic and doubles as the single read-only source of truth behind
GET /api/deps-status.

Two rules drive the design:

* Filling in dependencies must never break the FPK install.  Nothing here
  raises out of install(), every failure is recorded and reported, and
  --install always exits 0 so a shell running under "set -e" keeps going.
* A machine that is already fine must stay cheap.  A tool whose --version
  already satisfies its mode is reported and left alone; apt-get update only
  runs when something actually needs installing.

For each tool that is missing or too old, install() tries, in order:

1. apt-get install -y <package>          (zonefs-tools, btrfs-progs, xfsprogs)
2. apt-get install -y -t bookworm-backports|sid <package>   (xfsprogs 6.15)
3. a source build from the upstream tarball under /tmp, cleaned up afterwards

The version is re-probed after every step, so an attempt that does not reach
the minimum falls through to the next one.  Source builds are skipped outright
when /tmp does not have enough free space: the NAS system disk is often 16 GiB
with most of it already used.

Two tiers of tools live in this list.  A "format" tool (the default) is needed
by one of the formatting modes; a "compat" tool is needed only to compile the
compatibility layer (bin/parser_inject.py and bin/mountshim_inject.py build the
three .so files on the target).  A missing compat tool therefore degrades the
page to "兼容层不可用" but never counts as a failure: install() still exits 0,
and a package install that called it keeps going.  That distinction is what
keeps a box without gcc from showing "装上了但没效果" with no explanation.
"""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.request


MB = 1024 * 1024

# Probe and install budgets.  The source build is the slow one: xfsprogs needs
# five to ten minutes on NAS hardware, so it gets a hard cap and the whole
# build is abandoned when the cap is hit.
PROBE_TIMEOUT = 15
DOWNLOAD_TIMEOUT = 300
APT_UPDATE_TIMEOUT = 60
APT_INSTALL_TIMEOUT = 600
APT_CLEAN_TIMEOUT = 120
BUILD_TIMEOUT = 900

# A source build needs the tarball plus object files.  Refuse to start below
# this instead of filling a 16 GiB system disk, and say so in the report.
BUILD_SPACE_BYTES = 1536 * MB

# Our own marker for a command that ran out of time.  Anything non-zero is a
# failure for the caller anyway, this just lets the report word it properly.
TIMEOUT_RC = 124

# apt must never stop on a debconf prompt, and LC_ALL keeps the version output
# of the probes stable enough to parse.
BASE_ENV = {
    "DEBIAN_FRONTEND": "noninteractive",
    "DEBCONF_NONINTERACTIVE_SEEN": "true",
    "LC_ALL": "C",
}

# The gateway is started by the fnOS app runner, whose PATH is not guaranteed to
# carry sbin entries, and every mkfs tool lives in /usr/sbin.
TOOL_DIRS = ("/usr/sbin", "/sbin", "/usr/bin", "/bin",
             "/usr/local/sbin", "/usr/local/bin")

JOURNAL = "deps-install.json"
# 补齐过程中的实时进度：当前在补哪个工具、正在跑哪条命令。页面轮询这个文件。
PROGRESS = "deps-install.progress.json"
# 实时执行流：命令在**执行前**先写一行，输出在**执行后**追加。页面边跑边读。
STREAM = "deps-install.stream.log"

# One entry per tool.  minimum=None means "any version will do".  system=True
# means the tool belongs to the base OS: it is probed and reported, never
# installed, because pulling a database or device-mapper stack in behind the
# user's back is not this app's business.
#
# The minimum versions match force_initialize.MIN_VERSIONS; _aligned_specs()
# re-reads them from that module when it is importable so the two cannot drift.
# 编译工具链：缺任何一项，所有源码编译都会在中途失败。补齐开始时先统一装好，
# 而不是等到某个工具需要编译时才发现 gcc 或 autoreconf 不在。
BUILD_TOOLCHAIN = (
    ("build-essential", ("gcc", "make", "ld")),
    ("autoconf", ("autoreconf",)),
    ("automake", ("automake",)),
    ("libtool", ("libtoolize",)),
    ("pkg-config", ("pkg-config",)),
    ("gettext", ("msgfmt",)),
)


def msgfmt_stub():
    """configure 只需要「有这个命令」；翻译目录本项目用不到。

    xfsprogs 的 configure 在找不到 msgfmt 时直接 FATAL，但生成的 .mo 只影响
    mkfs.xfs 的本地化提示。这里给一个空壳：解析 -o 参数，写出空文件即可。
    """
    return (
        "#!/bin/sh\n"
        "# 只为让 configure 通过：不生成翻译，二进制用不到。\n"
        "out=\n"
        "for a in \"$@\"; do [ \"$prev\" = \"-o\" ] && out=\"$a\"; prev=\"$a\"; done\n"
        "[ -n \"$out\" ] && : > \"$out\"\n"
        "exit 0\n"
    )


DEFAULT_SPECS = (
    {"name": "mkfs.ext4", "label": "EXT4 (e2fsprogs)", "flags": ("-V",),
     "minimum": None, "modes": ("ext4",), "packages": ("e2fsprogs",), "tiers": ()},
    {
        "name": "mkfs.xfs",
        "label": "xfsprogs (mkfs.xfs)",
        "flags": ("-V", "--version"),
        "minimum": (6, 15, 0),
        "modes": ("xfs-zoned", "fnos-xfs"),
        "packages": ("xfsprogs",),
        "tiers": ("bookworm-backports", "sid"),
        # 源码编译前要补齐的构建依赖：xfsprogs 的 configure 会因缺 msgfmt
        # （gettext）直接 FATAL，其余是编译 xfsprogs 本身需要的头文件。
        # 逐个尝试安装，缺哪个不影响其它包的尝试。
        "build_packages": ("gettext", "uuid-dev", "libblkid-dev",
                           "liburcu-dev", "zlib1g-dev", "libedit-dev",
                           "pkg-config"),
        "source": {
            # 6.15.0 是实测能在这类机器上编译通过的版本，放首选；Debian 源码池
            # 的 7.2.0 作为后备（国内镜像快，但版本更新、未在本机验证过）。
            "urls": ("https://cdn.kernel.org/pub/linux/utils/fs/xfs/"
                     "xfsprogs/xfsprogs-6.15.0.tar.xz",
                     "https://mirrors.ustc.edu.cn/debian/pool/main/x/xfsprogs/"
                     "xfsprogs_7.2.0.orig.tar.xz",
                     "https://mirrors.edge.kernel.org/pub/linux/utils/fs/xfs/"
                     "xfsprogs/xfsprogs-6.15.0.tar.xz"),
            "configure": ("--prefix=/usr",),
            "make": ("make", "-j2"),
        },
    },
    {
        "name": "mkfs.btrfs",
        "label": "btrfs-progs (mkfs.btrfs)",
        "flags": ("--version", "-V"),
        "minimum": (5, 12, 0),
        "modes": ("btrfs-zoned", "fnos-btrfs"),
        "packages": ("btrfs-progs",),
        "tiers": ("bookworm-backports",),
        "source": None,
    },
    {
        "name": "mkzonefs",
        "label": "zonefs-tools (mkzonefs)",
        "flags": ("--version",),
        "minimum": None,
        "modes": ("zonefs",),
        "packages": ("zonefs-tools",),
        "tiers": ("bookworm-backports", "sid"),
        # autotools 工程：没有现成 Makefile，必须先生成 configure。
        "build_packages": ("autoconf", "automake", "libtool", "pkg-config"),
        "source": {
            "urls": (
                # Debian 源码池里的上游 tarball 最稳，镜像多、不会 404。
                "https://deb.debian.org/debian/pool/main/z/zonefs-tools/"
                "zonefs-tools_1.6.0.orig.tar.gz",
                "https://git.kernel.org/pub/scm/linux/kernel/git/dlemoal/"
                "zonefs-tools/snapshot/zonefs-tools-v1.6.0.tar.gz",
                "https://github.com/damien-lemoal/zonefs-tools/archive/"
                "refs/tags/v1.6.0.tar.gz",
            ),
            "autogen": ("./autogen.sh",),
            "configure": ("--prefix=/usr",),
            "make": ("make",),
        },
    },
    {
        "name": "mkfs.f2fs",
        "label": "f2fs-tools (mkfs.f2fs)",
        "flags": ("-V", "--version"),
        # 1.15 起才认 project_quota 特性。飞牛空间（F2FS）必须在 mkfs 时开
        # 这个特性，否则飞牛设 project ID 会 EOPNOTSUPP，用户目录和团队目录
        # 都建不出来（见 force_initialize.F2FS_FEATURES）。
        "minimum": (1, 15, 0),
        "modes": ("f2fs-zoned", "fnos-f2fs"),
        "packages": ("f2fs-tools",),
        "tiers": ("bookworm-backports", "sid"),
        # No source fallback: f2fs-tools is in every Debian release.
        "source": None,
    },
    {
        "name": "dmzadm",
        "label": "dm-zoned-tools",
        "flags": (),
        "minimum": None,
        "modes": ("native",),
        "compat": True,
        "packages": (),
        "tiers": (),
        "source": None,
        "missing_hint": "应随安装包发布（app/compat/dmzadm），请重新安装应用",
    },
    {
        "name": "dmsetup",
        "label": "device-mapper (util-linux)",
        "flags": ("--version",),
        "minimum": None,
        "modes": ("fnos-xfs", "fnos-f2fs", "native"),
        "system": True,
        "packages": (),
        "tiers": (),
        "source": None,
    },
    {
        "name": "psql",
        "label": "PostgreSQL 客户端",
        "flags": ("--version",),
        "minimum": None,
        "modes": ("fnos-xfs", "fnos-f2fs"),
        "system": True,
        "packages": (),
        "tiers": (),
        "source": None,
    },
    {
        "name": "lvs",
        "label": "LVM2 (lvs)",
        "flags": ("--version",),
        "minimum": None,
        "modes": ("native", "fnos-xfs", "fnos-f2fs"),
        "system": True,
        "packages": (),
        "tiers": (),
        "source": None,
    },
    # --- 兼容层编译工具链（tier="compat"：软依赖，缺失只降级）--------------
    # 三个兼容层 .so（smr-parser / fnos-mountshim / fnos-trimaclshim）在目标机上
    # 现场编译，靠的就是这三个工具。它们不参与格式化，缺了只会让兼容层
    # （红标、成员盘归属、trimacl）静默失效，磁盘格式化与管理照常可用。
    # 因此归到 tier="compat"：status() 只把它们记进 degraded / compat_missing，
    # 不影响 ok；install() 也不把它们算进失败，退出码仍然是 0，绝不中止 FPK 安装。
    {
        "name": "gcc",
        "label": "C 编译器 (gcc)",
        "flags": ("--version",),
        "minimum": None,
        "modes": ("compat-compile",),
        "tier": "compat",
        "packages": ("gcc",),
        "tiers": (),
        "source": None,
        "missing_hint": "编译兼容层 .so 需要 gcc；缺失时归属/成员盘/trimacl 不生效",
    },
    {
        "name": "make",
        "label": "make 构建工具",
        "flags": ("--version",),
        "minimum": None,
        "modes": ("compat-compile",),
        "tier": "compat",
        "packages": ("make",),
        "tiers": (),
        "source": None,
        "missing_hint": "兼容层备用构建（compat/Makefile）与源码编译兜底需要 make",
    },
    {
        "name": "ld",
        "label": "链接器 (binutils)",
        "flags": ("--version",),
        "minimum": None,
        "modes": ("compat-compile",),
        "tier": "compat",
        "packages": ("binutils",),
        "tiers": (),
        "source": None,
        "missing_hint": "gcc 链接 .so 需要 binutils 的 ld",
    },
)


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _text(version):
    """Format a version tuple the way the page shows it."""
    if not version:
        return ""
    return ".".join(str(part) for part in version)


def parse_version(text):
    """Pull the first dotted version out of a --version style line.

    mkfs.xfs prints "mkfs.xfs version 6.15.0", btrfs-progs prints
    "btrfs-progs v6.2" and mkzonefs prints
    "mkzonefs, part of zonefs-tools v1.6.0": one generic pattern reads all
    three, and picking the first match keeps the leading tool name from being
    mistaken for the version.
    """
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())


def _width(text):
    """Display width of one string: CJK characters occupy two columns."""
    return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
               for char in text)


def _pad(text, width):
    """Left-align one cell so a table of Chinese names still lines up."""
    text = str(text)
    return text + " " * max(0, width - _width(text))


def _tail(text, limit=400):
    """Last part of a command log, collapsed to one line for the report."""
    compact = " ".join((text or "").split())
    if len(compact) <= limit:
        return compact
    return "..." + compact[-limit:]


def _compat_warning(names):
    """One sentence for a machine that cannot compile the compat layer.

    Missing compiler tools are reported in exactly one place so the CLI, the
    install journal and the page all say the same thing: the compat layer is
    off, and the package install is not affected.
    """
    names = [name for name in (names or []) if name]
    if not names:
        return ""
    return ("缺少兼容层编译工具（{}）：归属识别、成员盘显示与 trimacl 兼容层当前不可用；"
            "不影响安装与磁盘管理，可在设置页「一键补齐依赖」补齐后重试。").format(
        "、".join(names))


def tool_location(path, root):
    """Report the invocation path and the resolved file, including symlinks."""
    if not path:
        return {"path": "", "real_path": "", "source": "missing"}
    path = os.path.abspath(path)
    actual = os.path.realpath(path)
    compat = os.path.realpath(Path(root) / "compat")
    bundled = os.path.commonpath([actual, compat]) == compat
    return {"path": path, "real_path": actual, "source": "bundled" if bundled else "system"}


def _which(name):
    """Locate one tool, PATH first and then the usual sbin directories."""
    found = shutil.which(name)
    if found:
        return found
    for directory in TOOL_DIRS:
        candidate = Path(directory) / name
        try:
            if candidate.is_file() and os.access(str(candidate), os.X_OK):
                return str(candidate)
        except OSError:
            continue
    return ""


def _disk_free(path):
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return (usage.total, usage.used, usage.free)


def run(command, timeout, cwd=None, env=None):
    """Run one command and return (returncode, combined output).

    Never raises: a timeout becomes TIMEOUT_RC and a missing binary becomes
    127 with the OSError text, so every caller can treat the outcome as data.
    """
    environment = dict(os.environ)
    environment.update(BASE_ENV)
    if env:
        environment.update(env)
    arguments = [str(part) for part in command]
    try:
        result = subprocess.run(arguments,
                                cwd=str(cwd) if cwd else None,
                                env=environment,
                                capture_output=True, text=True,
                                timeout=timeout)
    except subprocess.TimeoutExpired:
        return TIMEOUT_RC, "命令超时（{} 秒）：{}".format(timeout, " ".join(arguments))
    except OSError as error:
        return 127, "{}: {}".format(arguments[0], error)
    output = ((result.stdout or "") + (result.stderr or "")).strip()
    return result.returncode, output


def download_tarball(url, path, timeout=DOWNLOAD_TIMEOUT):
    """Fetch one tarball, preferring curl over urllib.

    curl 的行为和用户手工下载一致：连接阶段有独立超时、自动处理重定向、
    失败时退出码和原因一目了然。urllib 会读 http_proxy/https_proxy 之类的
    环境变量，而应用是被 fnOS 拉起的，环境与登录 shell 不同 —— 一旦带着
    指向不存在的代理，就会在「没有输出的情况下」卡满整个超时。

    返回 (ok, detail)，和其他步骤一样不抛异常。
    """
    curl = shutil.which("curl")
    reason = ""
    if curl:
        # 和手工下载完全一致：curl -LO <url>，工作目录设成临时目录，文件名由
        # curl 按 URL 取。只额外加 --max-time，避免网络卡住时无限等待。
        # 不加 --retry：带上它 curl 会把 404 也报成退出码 0。
        target_dir = os.path.dirname(str(path)) or "."
        command = [curl, "-fLO", "--max-time", str(int(timeout)), url]
        code, output = run(command, int(timeout) + 30, cwd=target_dir)
        produced = os.path.join(target_dir, os.path.basename(url))
        if produced != str(path) and os.path.exists(produced):
            try:
                os.replace(produced, str(path))
            except OSError:
                pass
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if code == 0 and size > 0:
            return True, "{} 字节".format(size)
        reason = "下载失败（curl 退出码 {}，文件 {} 字节）：{}".format(
            code, size, (output or "").strip()[:200])
        try:
            os.unlink(path)
        except OSError:
            pass

    # curl 不可用或失败时的兜底：不读代理环境变量、只信系统默认路由。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={"User-Agent": "smr-manager-deps"})
    try:
        with opener.open(request, timeout=timeout) as response:
            with open(path, "wb") as handle:
                shutil.copyfileobj(response, handle, 1 << 20)
    except OSError as error:   # URLError, HTTPError and disk errors are all OSError
        return False, reason or "下载失败：{}".format(error)
    except ValueError as error:
        return False, "下载地址无效：{}".format(error)
    return True, "{} 字节".format(os.path.getsize(path))


# ---------------------------------------------------------------------------
# specs
# ---------------------------------------------------------------------------

def _aligned_specs():
    """Merge the version numbers force_initialize owns into our own specs.

    force_initialize is imported by the gateway and edited often, and the
    dependency report must keep working while it is being changed, so this is a
    best-effort import inside a function: any failure (including a circular
    import, when force_initialize itself grows an import of this module) falls
    back to the copies in DEFAULT_SPECS.

    The direction is deliberate: force_initialize never depends on the heavier
    logic here, so importing it stays as cheap as it is today.
    """
    specs = [dict(spec) for spec in DEFAULT_SPECS]
    try:
        import force_initialize as source
    except Exception:
        return specs
    minimums = getattr(source, "MIN_VERSIONS", None) or {}
    flags = getattr(source, "TOOL_FLAGS", None) or {}
    for spec in specs:
        name = spec["name"]
        if isinstance(minimums.get(name), (tuple, list)):
            spec["minimum"] = tuple(int(part) for part in minimums[name])
        if isinstance(flags.get(name), (tuple, list)) and flags[name]:
            spec["flags"] = tuple(flags[name])
    return specs


# ---------------------------------------------------------------------------
# the probe/install worker
# ---------------------------------------------------------------------------

class Deps:
    """Probe and (optionally) install the formatting helpers.

    Every collaborator is injectable so the unit tests can describe a machine
    without touching it:

    which(name) -> path or ""
    runner(command, timeout, cwd=None, env=None) -> (returncode, output)
    disk_free(path) -> (total, used, free) or None
    download(url, path) -> (ok, detail)
    """

    def __init__(self, root=None, var=None, which=None, runner=None,
                 disk_free=None, download=None, allow_apt=True,
                 allow_build=True, build_timeout=BUILD_TIMEOUT,
                 build_space=BUILD_SPACE_BYTES, echo=True, align=True):
        self.root = Path(root) if root else None
        self.var = Path(var) if var else None
        self.which = which or _which
        self.runner = runner or run
        self.disk_free = disk_free or _disk_free
        self.download = download or download_tarball
        self.allow_apt = allow_apt
        self.allow_build = allow_build
        self.build_timeout = int(build_timeout)
        self.build_space = int(build_space)
        self.echo = echo
        self.specs = _aligned_specs() if align else [dict(spec) for spec in DEFAULT_SPECS]
        self.log = []
        self._probed = {}
        self._apt_state = None
        self._progress_state = {}
        # 只有在 install() 里才写进度文件，保证 status() 严格只读。
        self._installing = False
        # 编译工具链是否已经检查/补齐过（一次补齐只做一次）。
        self._toolchain_ready = False
        # 本轮已经成功装过的包：工具链阶段装过的，构建依赖阶段不要重复装。
        self._apt_installed = set()
        # 源码编译时临时加到 PATH 前面的目录（msgfmt 空壳）。
        self._build_path = ""
        self._apt_detail = ""

    # -- reporting ---------------------------------------------------------

    def _note(self, message):
        """Record one log line, and echo it when running as a script."""
        message = str(message).strip()
        if not message:
            return
        self.log.append(message)
        if len(self.log) > 200:
            del self.log[:-200]
        # 每一步都要进实时流：下载、构建依赖、跳过档位这些不经过 _call，
        # 只走 _note，否则弹框里会长时间一片空白。
        self._stream(message)
        if self.echo:
            print(message, flush=True)

    def spec(self, name):
        for spec in self.specs:
            if spec["name"] == name:
                return spec
        raise KeyError(name)

    def _ensure_toolchain(self):
        """源码编译前把工具链装齐，一次补齐只做一次。

        缺 gcc/make/ld/autoreconf 时，configure 或 make 会在中途失败，报错是
        工具层的（例如 "No targets specified"），看不出根因。所以在第一次真正
        要编译之前先补齐；机器上不需要编译时不会碰 apt。
        """
        if self._toolchain_ready:
            return
        self._toolchain_ready = True
        for package, probes in BUILD_TOOLCHAIN:
            missing = [name for name in probes if not self.which(name)]
            if not missing:
                continue
            if not self.allow_apt:
                self._note("编译工具 {} 缺失（{}），且已禁用 apt".format(
                    package, "/".join(missing)))
                continue
            if not self._apt_available():
                self._note("编译工具 {} 缺失（{}），无法自动安装：{}".format(
                    package, "/".join(missing), self._apt_detail or "apt 不可用"))
                continue
            ok, detail = self._apt_install(package, None)
            if ok:
                self._apt_installed.add(package)
            self._note("编译工具 {}（缺 {}）：{}".format(
                package, "/".join(missing),
                "已安装" if ok else "安装失败 - {}".format((detail or "")[:160])))

    def _progress(self, **fields):
        """把当前进度写进数据目录，供页面轮询显示。

        这是给外部看的状态，任何写入失败都不允许影响补齐本身。
        """
        # status() 必须是只读的：只有真正在补齐时才写进度文件。
        if self.var is None or not self._installing:
            return
        self._progress_state.update(fields)
        self._progress_state["updated"] = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            self.var.mkdir(parents=True, exist_ok=True)
            target = self.var / PROGRESS
            temporary = target.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(self._progress_state, ensure_ascii=False, indent=2))
            os.replace(str(temporary), str(target))
        except OSError:
            pass

    def _stream(self, text):
        """把一行写进实时执行流，供弹框边跑边显示。

        命令在执行**之前**就写出去，用户看到的是「接下来要跑什么」，而不是
        事后总结。写失败不影响补齐本身。
        """
        if self.var is None or not self._installing:
            return
        line = str(text).rstrip("\n")
        if not line.strip():
            return
        stamp = time.strftime("%H:%M:%S")
        try:
            # 目录可能还没建（第一次写发生在 install() 建目录之前）。
            self.var.mkdir(parents=True, exist_ok=True)
            with open(self.var / STREAM, "a", encoding="utf-8") as handle:
                for part in line.splitlines():
                    handle.write("[{}] {}\n".format(stamp, part))
        except OSError:
            pass

    def _call(self, command, timeout, cwd=None):
        """Run one command with the non-interactive apt environment applied.

        The environment is passed explicitly (instead of being set in the
        subprocess helper) so a test that injects a runner can see that
        DEBIAN_FRONTEND=noninteractive was really requested.
        """
        env = dict(BASE_ENV)
        if self._build_path:
            env["PATH"] = self._build_path + os.pathsep + os.environ.get("PATH", "")
        shown = " ".join(str(part) for part in command)
        self._note("$ " + shown + ("（超时 {} 秒）".format(int(timeout))))
        # _note 会把这一行也写进实时流，且发生在执行之前。
        self._progress(step=shown, step_timeout=int(timeout))
        code, output = self.runner(command, timeout, cwd=cwd, env=env)
        lines = [line for line in str(output or "").strip().splitlines() if line]
        for line in lines[-12:]:
            self._stream("  " + line)
        # 输出行已经逐条进了实时流，这里只补退出码，避免重复。
        self._note("  -> rc={}".format(code))
        return code, output

    # -- probing -----------------------------------------------------------

    def _locate(self, spec):
        """Absolute path of one tool: package copy first, then PATH."""
        name = spec["name"]
        if (spec.get("compat") and self.root is not None) or name.startswith("mkfs.") or name == "mkzonefs":
            root = self.root or Path(__file__).resolve().parents[1]
            directory = root / "compat"
            if not spec.get("compat"):
                directory /= "tools"
            candidate = directory / name
            try:
                if candidate.is_file() and os.access(str(candidate), os.X_OK):
                    return str(candidate)
            except OSError:
                pass
        return self.which(spec["name"]) or ""

    def _read_version(self, path, flags):
        for flag in flags:
            code, output = self._call([path, flag], PROBE_TIMEOUT)
            version = parse_version(output)
            if version:
                return version
        return None

    def probe(self, name):
        """One tool: where it is, which version, and whether that is enough."""
        if name in self._probed:
            return self._probed[name]
        spec = self.spec(name)
        path = self._locate(spec)
        minimum = spec.get("minimum")
        version = None
        if path and spec.get("flags"):
            version = self._read_version(path, spec["flags"])
        ok, state, reason = bool(path), "ok", ""
        if not ok:
            state = "missing"
            reason = "未找到 {}：{}".format(name, spec.get("missing_hint") or
                                           "未安装")
        elif minimum and (version is None or tuple(version) < tuple(minimum)):
            ok, state = False, "old"
            reason = "{} 版本过低（{}），需要 {} 及以上".format(
                name, _text(version) or "未知", _text(minimum))
        installable = bool(not spec.get("system") and
                           (spec.get("packages") or spec.get("source")))
        tier = spec.get("tier") or "format"
        record = {
            "name": name,
            "label": spec.get("label") or name,
            **tool_location(path, self.root or Path(__file__).resolve().parents[1]),
            "version": _text(version),
            "minimum": _text(minimum),
            "modes": list(spec.get("modes") or ()),
            # tier: "format" (a formatting mode needs it) or "compat" (only the
            # on-target compile of the compat layer needs it).  blocking keeps
            # the one place that decides whether the install is healthy: a
            # missing compat tool is a degradation, never a failure.
            "tier": tier,
            "blocking": bool(not spec.get("system") and tier != "compat"),
            "system": bool(spec.get("system")),
            "installable": installable,
            "ok": ok,
            "state": state,
            "reason": reason,
        }
        self._probed[name] = record
        return record

    def _refresh(self, name):
        self._probed.pop(name, None)
        return self.probe(name)

    # -- status ------------------------------------------------------------

    def status(self):
        """Read-only report of every tool, for the page and for --status."""
        tools = [self.probe(spec["name"]) for spec in self.specs]
        required = [tool for tool in tools if tool["blocking"]]
        compat_missing = [tool["name"] for tool in tools
                          if tool["tier"] == "compat" and not tool["ok"]]
        return {
            # Only the blocking tier decides this: a box without a compiler can
            # format and manage every disk, so reporting "not ok" there would
            # make the page (and anyone reading deps-install.json) believe the
            # install is broken when only the compat layer is off.
            "ok": all(tool["ok"] for tool in required),
            "checked": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "root": str(self.root or ""),
            "tools": tools,
            "missing": [tool["name"] for tool in tools if not tool["ok"]],
            "installable": [tool["name"] for tool in tools
                            if tool["installable"] and not tool["ok"]],
            "degraded": bool(compat_missing),
            "compat_missing": compat_missing,
            "compat_warning": _compat_warning(compat_missing),
            "host": self._host(),
            "last_install": self.last_install(),
        }

    def _host(self):
        usage = None
        try:
            usage = self.disk_free("/tmp")
        except Exception:
            usage = None
        free = int(usage[2]) if usage else None
        return {
            "kernel": getattr(os.uname(), "release", ""),
            "python": sys.version.split()[0],
            "apt_get": self.which("apt-get") or "",
            "dpkg_query": self.which("dpkg-query") or "",
            "superuser": (os.geteuid() == 0) if hasattr(os, "geteuid") else None,
            "tmp_free_bytes": free,
            "build_space_bytes": self.build_space,
            "build_space_ok": bool(free is not None and free >= self.build_space),
            "allow_apt": self.allow_apt,
            "allow_build": self.allow_build,
        }

    def last_install(self):
        """Outcome of the previous --install, so the page can show it."""
        if self.var is None:
            return None
        try:
            record = json.loads((self.var / JOURNAL).read_text())
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) else None

    def _write_journal(self, result):
        if self.var is None:
            return
        snapshot = {
            "ok": result["ok"],
            "degraded": result.get("degraded", False),
            "compat_missing": result.get("compat_missing") or [],
            "finished": result["finished"],
            "counts": result["counts"],
            "results": [{key: item.get(key) for key in
                         ("name", "label", "tier", "action", "method", "version",
                          "minimum", "ok", "message")}
                        for item in result["results"]],
        }
        try:
            self.var.mkdir(parents=True, exist_ok=True)
            target = self.var / JOURNAL
            temporary = target.with_suffix(".tmp")
            temporary.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2))
            temporary.replace(target)
        except OSError as error:
            self._note("无法写入依赖安装记录：{}".format(error))

    # -- apt ---------------------------------------------------------------

    def _apt_available(self):
        """Refresh the index once per run, and give up quickly when offline.

        Only called when a tool actually needs installing: a machine whose
        tools are already fine never touches apt, and therefore never waits for
        apt-get update.
        """
        if self._apt_state is not None:
            return self._apt_state
        if not self.which("apt-get"):
            self._apt_state = False
            self._apt_detail = "系统未提供 apt-get，跳过所有 apt 步骤"
            self._note(self._apt_detail)
            return False
        self._note("刷新软件包索引（超时 {} 秒）".format(APT_UPDATE_TIMEOUT))
        code, output = self._call(["apt-get", "update"], APT_UPDATE_TIMEOUT)
        if code != 0:
            self._apt_state = False
            if code == TIMEOUT_RC:
                self._apt_detail = "软件源无响应（apt-get update 超过 {} 秒），跳过所有 apt 步骤".format(
                    APT_UPDATE_TIMEOUT)
            else:
                self._apt_detail = "软件源不可用（apt-get update 退出码 {}）：{}".format(
                    code, _tail(output))
            self._note(self._apt_detail)
            return False
        self._apt_state = True
        self._apt_detail = ""
        return True

    def _apt_clean(self):
        """Keep apt from leaving archives on a small system disk."""
        self._call(["apt-get", "clean"], APT_CLEAN_TIMEOUT)

    def _apt_install(self, package, tier=None):
        command = ["apt-get", "install", "-y", "--no-install-recommends"]
        if tier:
            command.extend(["-t", tier])
        command.append(package)
        label = package if not tier else "{}（-t {}）".format(package, tier)
        self._note("正在通过 apt 安装 {}".format(label))
        code, output = self._call(command, APT_INSTALL_TIMEOUT)
        # Clean even after a failure: a partial download costs disk we may need.
        self._apt_clean()
        if code != 0:
            detail = "apt 安装 {} 失败".format(label)
            if code == TIMEOUT_RC:
                detail += "（超时 {} 秒）".format(APT_INSTALL_TIMEOUT)
            else:
                detail += "（退出码 {}）".format(code)
            detail += "：{}".format(_tail(output)) if output else ""
            return False, detail
        return True, "apt 安装 {} 完成".format(label)

    def _apt_attempts(self, spec):
        attempts = []
        for package in spec.get("packages") or ():
            attempts.append((package, None))
            for tier in spec.get("tiers") or ():
                attempts.append((package, tier))
        return attempts

    # -- source build ------------------------------------------------------

    def _build_step(self, label, command, deadline, steps, cwd=None):
        """Run one build step inside the remaining budget."""
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            detail = "编译超时（超过 {} 秒），已放弃".format(self.build_timeout)
            steps.append({"step": label, "result": "failed", "detail": detail})
            self._note("{}：{}".format(label, detail))
            return False, detail
        self._note(label)
        code, output = self._call(command, remaining, cwd=cwd)
        if code != 0:
            if code == TIMEOUT_RC:
                detail = "{}超时（超过 {} 秒），已放弃".format(label, self.build_timeout)
            else:
                detail = "{}失败（退出码 {}）".format(label, code)
            detail += "：{}".format(_tail(output)) if output else ""
            steps.append({"step": label, "result": "failed", "detail": detail})
            self._note(detail)
            return False, detail
        steps.append({"step": label, "result": "ok", "detail": ""})
        return True, ""

    def _source_install(self, spec):
        """Build one tool from its upstream tarball under /tmp.

        Returns (ok, detail, steps).  The working directory is removed on every
        exit path, including failures and timeouts, so nothing is left behind on
        the system disk.
        """
        source = spec["source"] or {}
        steps = []
        usage = None
        try:
            usage = self.disk_free("/tmp")
        except Exception:
            usage = None
        if not usage:
            detail = "无法读取 /tmp 可用空间，跳过源码编译"
            steps.append({"step": "检查磁盘空间", "result": "skipped", "detail": detail})
            self._note(detail)
            return False, detail, steps
        free = int(usage[2])
        if free < self.build_space:
            detail = "磁盘可用空间不足（剩余 {} MiB，需要 {} MiB），跳过源码编译".format(
                free // MB, self.build_space // MB)
            steps.append({"step": "检查磁盘空间", "result": "skipped", "detail": detail})
            self._note(detail)
            return False, detail, steps
        steps.append({"step": "检查磁盘空间", "result": "ok",
                      "detail": "剩余 {} MiB".format(free // MB)})

        # 编译工具链（gcc/make/ld/autoreconf/automake/libtool/pkg-config/gettext）
        # 必须在下面这道闸门之前装好：缺 make 或 cc 时，闸门会直接返回
        # 「缺少 xxx，无法编译」，根本没机会安装。
        self._ensure_toolchain()

        for tool in ("tar", "make") + (("cc",) if source.get("configure") else ()):
            if not self.which(tool):
                detail = "缺少 {}，无法编译".format(tool)
                steps.append({"step": "检查编译工具", "result": "failed", "detail": detail})
                self._note(detail)
                return False, detail, steps

        work = Path(tempfile.mkdtemp(prefix="smr-deps-"))
        deadline = time.monotonic() + self.build_timeout
        try:
            archive = work / (os.path.basename(source["urls"][0]) or "source.tar")
            fetched = False
            for url in source["urls"]:
                self._note("下载源码 {}（超时 {} 秒）".format(url, DOWNLOAD_TIMEOUT))
                self._progress(step="下载 " + url)
                ok, detail = self.download(url, str(archive))
                if ok:
                    fetched = True
                    steps.append({"step": "下载源码", "result": "ok", "detail": url})
                    break
                steps.append({"step": "下载源码", "result": "failed", "detail": detail})
                self._note(detail)
            if not fetched:
                return False, steps[-1]["detail"], steps

            # _build_step answers (ok, detail): unpack it, a bare tuple is
            # always truthy and would silently continue after a failure.
            ok, detail = self._build_step("解压源码",
                                          ["tar", "-xf", str(archive),
                                           "-C", str(work), "--strip-components=1"],
                                          deadline, steps)
            if not ok:
                return False, detail, steps

            # 构建依赖：缺 gettext 时 xfsprogs 的 configure 会直接 FATAL，
            # 所以要在这里补上。逐个装，某个包名不可用不影响其它包。
            # build_packages 写在 spec 顶层（和 packages/tiers 同级），也允许
            # 写在 source 里；两处都认，避免再次出现「配了却没装」。
            for package in (spec.get("build_packages")
                            or source.get("build_packages") or ()):
                if package in self._apt_installed:
                    continue
                if not self.allow_apt:
                    break
                if not self._apt_available():
                    detail = "构建依赖无法自动安装（{}），继续尝试编译".format(
                        self._apt_detail)
                    steps.append({"step": "构建依赖", "result": "skipped",
                                  "detail": detail})
                    self._note(detail)
                    break
                ok, detail = self._apt_install(package, None)
                if ok:
                    self._apt_installed.add(package)
                steps.append({"step": "构建依赖 " + package,
                              "result": "ok" if ok else "failed",
                              "detail": detail})
                self._note("构建依赖 {}：{}".format(package, detail))

            # 解压根目录可能多套一层，真正的构建目录看构建脚本在哪。
            # 解压根目录直接用；只有它本身没有构建脚本时才往下找一层。
            # 早先的写法在 work 命中后没有停下，会一路走到 scrub/ 这种子目录，
            # 那里的 Makefile 引用 ../include/builddefs，于是 make 直接失败。
            markers = ("configure", "configure.ac", "Makefile",
                       "makefile", "GNUmakefile", "meson.build")
            build_root = work
            if not any((work / name).exists() for name in markers):
                for candidate in sorted(p for p in work.iterdir() if p.is_dir()):
                    if any((candidate / name).exists() for name in markers):
                        build_root = candidate
                        break

            # gettext 的 msgfmt 只用来生成翻译目录，本应用只要二进制。缺它时
            # 用空壳顶上，避免 configure 直接 FATAL。
            self._build_path = ""
            if (build_root / "configure").exists() and not self.which("msgfmt"):
                shim_dir = work / ".shim"
                shim_dir.mkdir(exist_ok=True)
                stub = shim_dir / "msgfmt"
                stub.write_text(msgfmt_stub())
                stub.chmod(0o755)
                self._build_path = str(shim_dir)
                self._note("未安装 gettext，用 msgfmt 空壳跳过翻译生成")

            steps.append({"step": "构建目录", "result": "ok",
                          "detail": str(build_root)})

            autogen = source.get("autogen")
            if autogen:
                ok, detail = self._build_step("生成 configure", list(autogen),
                                              deadline, steps, cwd=build_root)
                if not ok:
                    return False, detail, steps

            configure = source.get("configure")
            if configure is not None and (build_root / "configure").exists():
                ok, detail = self._build_step("配置编译",
                                              [str(build_root / "configure")] + list(configure),
                                              deadline, steps, cwd=build_root)
                if not ok:
                    return False, detail, steps
            ok, detail = self._build_step("编译",
                                          list(source.get("make") or ("make",)),
                                          deadline, steps, cwd=build_root)
            if not ok:
                return False, detail, steps
            ok, detail = self._build_step("安装", ["make", "install"],
                                          deadline, steps, cwd=build_root)
            if not ok:
                return False, detail, steps
            return True, "", steps
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # -- install -----------------------------------------------------------

    def _install_one(self, spec):
        name = spec["name"]
        current = self.probe(name)
        record = {
            "name": name,
            "label": spec.get("label") or name,
            "tier": spec.get("tier") or "format",
            "system": bool(spec.get("system")),
            "action": "none",
            "method": "",
            "ok": current["ok"],
            "version": current["version"],
            "minimum": current["minimum"],
            "path": current["path"],
            "message": "",
            "steps": [],
        }
        if current["ok"]:
            record["message"] = "已满足（{}）".format(
                current["version"] or "已安装")
            return record
        if spec.get("system"):
            record["action"] = "skipped"
            record["message"] = "系统基础组件，只探测不安装"
            return record
        if not (self.allow_apt or self.allow_build):
            record["action"] = "skipped"
            record["message"] = "已禁用自动安装（--no-apt --no-build）"
            return record

        failures = []
        # 1) apt: plain package, then backports / sid when the release is older
        #    than the version the mode needs.
        if self.allow_apt and (spec.get("packages") or ()):
            if not self._apt_available():
                record["steps"].append({"step": "apt", "result": "skipped",
                                        "detail": self._apt_detail})
            else:
                for package, tier in self._apt_attempts(spec):
                    ok, detail = self._apt_install(package, tier)
                    step = {"step": "apt " + (package if not tier else
                                              "{} -t {}".format(package, tier)),
                            "result": "ok" if ok else "failed", "detail": detail}
                    record["steps"].append(step)
                    if not ok:
                        failures.append(detail)
                        # 这个 release 根本不在软件源里（例如没配 sid）时，
                        # 后面的 tier 只会重复同样的报错，直接放弃 apt。
                        if ("APT::Default-Release" in detail
                                or "not available in the sources" in detail):
                            self._note("软件源里没有 {}，跳过其余 apt 档位".format(tier))
                            break
                        continue
                    refreshed = self._refresh(name)
                    if refreshed["ok"]:
                        record.update(action="installed", method="apt",
                                      ok=True, version=refreshed["version"],
                                      path=refreshed["path"],
                                      message="已通过 apt 安装（{}）".format(
                                          refreshed["version"] or "已安装"))
                        return record
                    detail = "安装后版本仍不达标（{}）".format(
                        refreshed["version"] or "未知")
                    step["result"] = "failed"
                    step["detail"] = "{}；{}".format(
                        step["detail"], detail)
                    failures.append("{}：{}".format(package, detail))

        # 2) source build from the upstream tarball
        if self.allow_build and spec.get("source"):
            ok, detail, steps = self._source_install(spec)
            record["steps"].extend(steps)
            if ok:
                refreshed = self._refresh(name)
                if refreshed["ok"]:
                    record.update(action="installed", method="source",
                                  ok=True, version=refreshed["version"],
                                  path=refreshed["path"], message="已从源码编译安装")
                    return record
                detail = "编译完成但版本仍不达标（{}）".format(
                    refreshed["version"] or "未知")
                failures.append(detail)
                self._note(detail)
            else:
                failures.append(detail)

        record.update(action="failed", ok=False,
                      version=current["version"], path=current["path"],
                      message="未能自动补齐")
        if failures:
            record["message"] += "：{}".format("；".join(_tail(item, 200)
                                                        for item in failures[-3:]))
        if record["tier"] == "compat":
            record["message"] += "（只影响兼容层，不会中止安装）"
        self._note("{} 自动补齐失败".format(name))
        return record

    def install(self):
        """Try to fill in every missing tool.  Never raises out of here.

        Returns a JSON-ready report: per tool action/method/version plus the
        fresh status, so the page can re-render from one answer.
        """
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self._installing = True
        # 每轮重新开始记，弹框里不会混进上一轮的内容。
        if self.var is not None:
            try:
                self.var.mkdir(parents=True, exist_ok=True)
                (self.var / STREAM).write_text("", encoding="utf-8")
            except OSError:
                pass
        results = []
        # 编译工具链先补齐：mkfs.xfs / mkzonefs 的源码兜底要用 make 和 cc，而它们
        # 排在表尾。空机器上一轮里先跑源码编译就会以「缺少 make，无法编译」告终，
        # 要等第二次 --install 才成功。按"先补编译器、再补格式化工具"排序即可。
        ordered = ([spec for spec in self.specs if spec.get("tier") == "compat"] +
                   [spec for spec in self.specs if spec.get("tier") != "compat"])
        for index, spec in enumerate(ordered, 1):
            self._progress(phase="running", tool=spec["name"],
                           tool_label=spec.get("label") or spec["name"],
                           index=index, done=index - 1, total=len(ordered),
                           step="", started=started, finished="")
            self._stream("=== [{}/{}] {} ===".format(
                index, len(ordered), spec.get("label") or spec["name"]))
            try:
                results.append(self._install_one(spec))
            except Exception as error:   # one broken tool must not stop the rest
                self._note("{} 补齐过程出现异常：{!r}".format(spec["name"], error))
                results.append({
                    "name": spec["name"],
                    "label": spec.get("label") or spec["name"],
                    "tier": spec.get("tier") or "format",
                    "system": bool(spec.get("system")),
                    "action": "failed", "method": "", "ok": False,
                    "version": "", "minimum": _text(spec.get("minimum")),
                    "path": "", "steps": [],
                    "message": "补齐过程异常：{}".format(error),
                })
        # Re-probe everything once: the answer the page renders must describe
        # the machine as it is now, not the guesses made before installing.
        self._probed.clear()
        current = self.status()
        # System components are only probed, so they are never counted here:
        # "跳过 3" on a healthy machine would read like a failure.
        counts = {"total": 0, "satisfied": 0, "installed": 0,
                  "failed": 0, "skipped": 0, "soft_failed": 0}
        hard_failed = []
        for item in results:
            if item.get("system"):
                continue
            counts["total"] += 1
            action = item["action"]
            if action == "none":
                counts["satisfied"] += 1
            elif action == "installed":
                counts["installed"] += 1
            elif action == "failed":
                counts["failed"] += 1
                if item.get("tier") == "compat":
                    counts["soft_failed"] += 1
                else:
                    hard_failed.append(item["name"])
            else:
                counts["skipped"] += 1
        # Even when a compat tool could not be installed, ok stays true: the
        # package install that called us is still healthy, it just loses the
        # compat layer.  --install keeps returning 0 either way.
        result = {
            "ok": not hard_failed,
            "hard_failed": hard_failed,
            "degraded": bool(current.get("compat_missing")),
            "compat_missing": current.get("compat_missing") or [],
            "compat_warning": current.get("compat_warning") or "",
            "started": started,
            "finished": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "counts": counts,
            "results": results,
            "tools": current["tools"],
            "missing": current["missing"],
            "installable": current["installable"],
            "host": current["host"],
            "log": list(self.log),
        }
        self._progress(phase="done", tool="", step="", done=len(ordered),
                       total=len(ordered), started=started,
                       finished=result["finished"],
                       ok=result["ok"], counts=result["counts"])
        self._write_journal(result)
        return result


# ---------------------------------------------------------------------------
# module level entry points (the gateway serves these directly)
# ---------------------------------------------------------------------------

def status(root=None, var=None, **kwargs):
    """Read-only tool report; the gateway answers GET /api/deps-status with it."""
    return Deps(root=root, var=var, **kwargs).status()


def install(root=None, var=None, **kwargs):
    """Try to fill in every missing tool; never raises."""
    return Deps(root=root, var=var, **kwargs).install()


# ---------------------------------------------------------------------------
# text renderers (used by the CLI and readable in the install log)
# ---------------------------------------------------------------------------

def render_status(report):
    lines = ["依赖工具状态（{}）".format(report.get("checked") or "")]
    lines.append(" ".join((_pad("工具", 12), _pad("状态", 6), _pad("已装版本", 10),
                           _pad("最低要求", 10), "说明")))
    for tool in report.get("tools") or []:
        state = {"ok": "正常", "old": "过低", "missing": "缺失"}.get(
            tool.get("state"), tool.get("state") or "")
        note = tool.get("reason") or ""
        if tool.get("tier") == "compat":
            # 兼容层编译工具：正常时说明用途，缺失时强调"只降级"，避免被读成
            # 一个需要中止安装的失败。
            note = ("兼容层编译工具（缺失只降级，不中止安装）" if tool.get("ok")
                    else (note + "；只降级兼容层，不中止安装").strip("；"))
        elif tool.get("ok") and tool.get("system"):
            note = "系统组件，只探测不安装"
        elif tool.get("ok"):
            note = "随包发布" if tool.get("modes") == ["native"] else "可格式化对应模式"
        elif tool.get("installable"):
            note = (note + "；可自动安装").strip("；")
        lines.append(" ".join((_pad(tool.get("name") or "", 12),
                               _pad(state, 6),
                               _pad(tool.get("version") or "-", 10),
                               _pad(tool.get("minimum") or "-", 10),
                               note)))
    host = report.get("host") or {}
    if host:
        free = host.get("tmp_free_bytes")
        lines.append("")
        lines.append("apt-get：{}；/tmp 可用：{}；源码编译：{}".format(
            host.get("apt_get") or "未找到",
            "{} MiB".format(free // MB) if isinstance(free, int) else "未知",
            "允许" if host.get("build_space_ok") else "空间不足，将跳过"))
    compat_missing = report.get("compat_missing") or []
    if report.get("ok"):
        overall = "核心依赖就绪，兼容层降级" if compat_missing else "全部就绪"
    else:
        overall = "有工具缺失或版本不足"
    lines.append("总体：{}".format(overall))
    if compat_missing:
        lines.append(_compat_warning(compat_missing))
    return "\n".join(lines)


def render_install(report):
    lines = []
    actions = {"none": "已满足", "installed": "新装", "failed": "失败",
               "skipped": "跳过"}
    for item in report.get("results") or []:
        lines.append(" ".join((_pad(item.get("name") or "", 12),
                               _pad(actions.get(item.get("action"),
                                                item.get("action") or ""), 6),
                               _pad(item.get("version") or "-", 10),
                               item.get("message") or "")))
    counts = report.get("counts") or {}
    lines.append("")
    totals = "结果：{} 个工具，已满足 {}，新装 {}，失败 {}，跳过 {}".format(
        counts.get("total", 0), counts.get("satisfied", 0),
        counts.get("installed", 0), counts.get("failed", 0),
        counts.get("skipped", 0))
    if counts.get("soft_failed"):
        # 失败 3 而总体 ok 会让人以为自相矛盾，这里直接点明失败的是哪一类。
        totals += "（其中兼容层编译工具 {} 个，只降级）".format(counts["soft_failed"])
    lines.append(totals)
    compat_missing = report.get("compat_missing") or []
    remaining = [name for name in (report.get("missing") or [])
                 if name not in compat_missing]
    if remaining:
        lines.append("仍有缺失或版本不足：{}（只记录，不中断安装流程）".format(
            "、".join(remaining)))
    elif compat_missing:
        lines.append("核心依赖就绪。")
    else:
        lines.append("全部依赖就绪。")
    if compat_missing:
        lines.append(_compat_warning(compat_missing))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="探测并补齐格式化模式依赖的外部工具（只读探测默认开启）。")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true",
                      help="只探测并报告，不安装（默认）")
    mode.add_argument("--install", action="store_true",
                      help="尝试补齐缺失/过低的工具；失败只记录，不中断安装")
    parser.add_argument("--root", type=Path, help="应用根目录（含 compat/dmzadm）")
    parser.add_argument("--var", type=Path, help="应用数据目录（记录上次安装结果）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--no-apt", action="store_true", help="不调用 apt-get")
    parser.add_argument("--no-build", action="store_true", help="不源码编译")
    parser.add_argument("--build-timeout", type=int, default=BUILD_TIMEOUT,
                        help="源码编译总超时秒数（默认 {}）".format(BUILD_TIMEOUT))
    args = parser.parse_args(argv)

    worker = Deps(root=args.root, var=args.var,
                  allow_apt=not args.no_apt, allow_build=not args.no_build,
                  build_timeout=args.build_timeout, echo=not args.json)
    if args.install:
        report = worker.install()
        print(json.dumps(report, ensure_ascii=False, indent=2) if args.json
              else render_install(report))
        # Always 0: a failed dependency only has to be logged, never to abort
        # the package installation that called us.
        return 0
    report = worker.status()
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json
          else render_status(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
