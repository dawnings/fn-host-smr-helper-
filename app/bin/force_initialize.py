"""Whole-disk formatting for external volumes and fnOS storage spaces."""

import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid


NATIVE = "native"
BTRFS_ZONED = "btrfs-zoned"
ZONEFS = "zonefs"
XFS_ZONED = "xfs-zoned"
FNOS_XFS = "fnos-xfs"
FNOS_F2FS = "fnos-f2fs"
# dm-linear + btrfs 直接建在区带上。飞牛的原生文件系统就是 btrfs，所以这条路
# 不需要任何文件系统层面的兼容层：shim 看到魔术值既不是 XFS 也不是 f2fs 就
# 原样放行，飞牛照它自己的 btrfs 流程挂载，trimacl 和 qgroups 全部走内核原生
# 路径。代价是 btrfs 区带模式有已知的删除回收问题（见使用指南）。
FNOS_BTRFS = "fnos-btrfs"
F2FS_ZONED = "f2fs-zoned"
# fnOS 存储空间：dm-linear + 一个能当 btrfs 用的文件系统。
FNOS_MODES = (FNOS_XFS, FNOS_F2FS, FNOS_BTRFS)
ALIASES = {"external": BTRFS_ZONED}
RECOMMENDED = XFS_ZONED

# Filesystem type used to mount each mode this module mounts itself under
# /vol00.  native is mounted by fnOS through its own storage stack, and
# fnos-xfs is mounted on /vol<id> by the code below, so neither has an entry.
MOUNT_TYPES = {BTRFS_ZONED: "btrfs", ZONEFS: "zonefs", XFS_ZONED: "xfs",
               F2FS_ZONED: "f2fs"}
# 外置卷的挂载选项。区带盘有两个必须显式给的东西：
#   XFS  max_open_zones=128 —— 盘只允许同时打开 128 个区带，不给这个上限时
#        多个文件并发写入会报 too many open zones；
#   F2FS mode=lfs            —— 区带设备上必须用 LFS 模式，否则 mkfs 的区带
#        布局和挂载模式对不上。
# 之前这两条只在「飞牛空间」那条路上有，外置卷挂载完全没传 -o，于是重启后
# 选项就丢了（开发机上看到的现象是 media1/media2 有 max_open_zones，那是旧版
# 本挂的，重启就会退化）。btrfs 和 zonefs 不需要额外选项，留空。
BARE_MOUNT_OPTIONS = {XFS_ZONED: "max_open_zones=128",
                      F2FS_ZONED: "mode=lfs"}
# Reverse map used when a volume already exists on disk and has to be adopted
# rather than formatted: the probed filesystem says which mode it must be.
BARE_FSTYPES = {fstype: mode for mode, fstype in MOUNT_TYPES.items()}


# External volumes are mounted under /vol00/<model>_<serial>. Module level
# paths keep the mount point and the lock testable without a real /vol00.
VOL00 = Path("/vol00")
LOCK_PATH = "/run/smr-manager.lock"

# One source of truth for the API and the page: the gateway forwards these
# fields verbatim and the dialog renders them, so the wording cannot drift.
MODE_INFO = {
    **{fs: {"ordinary": True, "label": label, "tool": "mkfs." + fs,
            "desc": desc, "perf": "", "warning": ""}
       for fs, label, desc in (
           ("ext4", "EXT4", "通用文件存储"),
           ("xfs", "XFS", "大文件和媒体库"),
           ("btrfs", "Btrfs", "写时复制与数据校验"),
           ("f2fs", "F2FS", "面向闪存设备"),
       )},
    NATIVE: {
        "label": "飞牛原生空间（BTRFS）",
        "tool": "dmzadm",
        "desc": "dm-zoned + LVM + Btrfs。飞牛建成这个结构。",
        "perf": "要团队空间、又会反复删改的库。",
        "warning": "写入慢，大文件复制明显变慢。只建议给已有旧卷继续用。",
    },
    BTRFS_ZONED: {
        "label": "Btrfs（zoned）",
        "tool": "mkfs.btrfs",
        "desc": "裸盘 btrfs，挂到 /vol00。",
        "perf": "只写不删的长期归档，比如监控录像、素材入库。",
        "warning": "填到约 65% 后再删会死锁，只能重新格式化。",
    },
    ZONEFS: {
        "label": "zonefs",
        "tool": "mkzonefs",
        "desc": "每个区带是一个只能追加写的文件。",
        "perf": "写一次、读很多的固定归档。",
        "warning": "不能删文件，容量只有 128.7 GiB。不适合日常使用。",
    },
    XFS_ZONED: {
        "label": "XFS（zoned）",
        "tool": "mkfs.xfs",
        "desc": "裸盘 XFS，挂到 /vol00。",
        "perf": "影视库、备份、大文件长期存放，可反复增删。不需要飞牛共享时选它。",
        "warning": "飞牛 App 和共享看不到这个目录。",
    },
    F2FS_ZONED: {
        "label": "F2FS（zoned）",
        "tool": "mkfs.f2fs",
        "desc": "裸盘 F2FS，LFS 模式，挂到 /vol00。",
        "perf": "照片、文档、代码这类大量小文件。",
        "warning": "在 14T 的 HC620 上预占约 190 GB；飞牛 App 和共享看不到这个目录。",
    },
    FNOS_XFS: {
        "label": "飞牛原生空间（XFS）",
        "tool": "mkfs.xfs",
        "desc": "dm-linear + XFS，飞牛里显示为 /vol<N>，硬盘页认成员盘。",
        "perf": "影视库、备份、大文件长期存放，可反复增删。新盘首选。",
        "warning": "建不了团队空间，也设不了容量限额。",
    },
    FNOS_F2FS: {
        "label": "飞牛原生空间（F2FS）",
        "tool": "mkfs.f2fs",
        "desc": "dm-linear + F2FS，飞牛里显示为 /vol<N>。",
        "perf": "照片、文档、代码这类大量小文件。",
        "warning": "建不了团队空间和容量限额；在 14T 的 HC620 上预占约 190 GB。",
    },
    FNOS_BTRFS: {
        "label": "飞牛原生空间（BTRFS 区带）",
        "tool": "mkfs.btrfs",
        "desc": "dm-linear + btrfs 建在区带上，飞牛里显示为 /vol<N>。",
        "perf": "要团队空间或容量限额、且以写入为主的卷，比如监控、素材入库。",
        "warning": "填到约 65% 后再删会死锁。会反复增删请改用飞牛原生空间（BTRFS）。",
    },
}

PLAIN_TYPES = tuple(mode for mode, info in MODE_INFO.items() if info.get("ordinary"))
HM_MODES = tuple(mode for mode in MODE_INFO if mode not in PLAIN_TYPES)
MODES = HM_MODES + PLAIN_TYPES
MOUNT_TYPES.update({fs: fs for fs in PLAIN_TYPES})

# Tools are probed, never built.  xfs zoned support (zoned=1 in mkfs.xfs) is
# what needs xfsprogs >= 6.15; btrfs has supported zoned devices since 5.12.
TOOL_FLAGS = {
    "mkfs.ext4": ("-V",),
    "mkfs.xfs": ("-V", "--version"),
    "mkfs.btrfs": ("--version", "-V"),
    "mkzonefs": ("--version",),
    "mkfs.f2fs": ("-V", "--version"),
}
MIN_VERSIONS = {
    "mkfs.xfs": (6, 15, 0),
    "mkfs.btrfs": (5, 12, 0),
    # -m (zoned support) arrived in f2fs-tools 1.13.0.
    "mkfs.f2fs": (1, 13, 0),
}
# The gateway is started by the fnOS app runner, whose PATH is not guaranteed to
# carry sbin entries, and mkfs tools live in /usr/sbin.
TOOL_DIRS = ("/usr/sbin", "/sbin", "/usr/bin", "/bin",
             "/usr/local/sbin", "/usr/local/bin")


def run(args, check=True, timeout=300):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or
                           f"{args[0]} exited with {result.returncode}")
    return result


def _walk(blocks):
    for block in blocks:
        yield block
        yield from _walk(block.get("children") or [])


SYS_BLOCK = Path("/sys/class/block")
COLUMNS = "NAME,KNAME,TYPE,SIZE,RO,MODEL,SERIAL,ZONED,FSTYPE,MOUNTPOINTS,PTTYPE,UUID"


def lock_path(var):
    return LOCK_PATH


def inventory(include_hm=False):
    report = json.loads(run(["lsblk", "-J", "-b", "-o", COLUMNS], timeout=15).stdout)
    disks = []
    mappings = {}
    owners = {}
    btrfs_members = {}
    for physical in report["blockdevices"]:
        if physical["type"] == "disk":
            for node in _walk([physical]):
                if node.get("fstype") == "btrfs" and node.get("uuid"):
                    btrfs_members.setdefault(node["uuid"], set()).add(physical["kname"])
                for point in node.get("mountpoints") or []:
                    if point:
                        owners.setdefault(point, set()).add(physical["kname"])
    for disk in report["blockdevices"]:
        name = disk["kname"]
        if disk["type"] != "disk" or not re.fullmatch(r"sd[a-z]+|nvme[0-9]+n[0-9]+", name):
            continue
        serial = (disk.get("serial") or "").strip()
        descendants = list(_walk(disk.get("children") or []))
        mounts = sorted({m for dev in [disk, *descendants]
                         for m in dev.get("mountpoints") or [] if m})
        filesystems = {m: dev["fstype"] for dev in [disk, *descendants]
                       if dev.get("fstype") for m in dev.get("mountpoints") or [] if m}
        mapped = [dev for dev in descendants if dev["type"] != "part"]
        if serial:
            for dev in disk.get("children") or []:
                if re.fullmatch(r"dm-\d+", dev["kname"]) and dev["type"] in ("dm", "linear", "zoned"):
                    mappings.setdefault(name, []).append({
                        "kernel": dev["kname"], "name": dev["name"],
                        "mounted": bool(mounts or dev.get("children"))})
        hm = disk.get("zoned") == "host-managed"
        if disk.get("zoned") not in ("none", "host-aware") and not (include_hm and hm):
            continue
        reason = ""
        if disk.get("ro") or not disk.get("size"):
            reason = "设备只读或介质未就绪。"
        elif not serial:
            reason = "设备未提供序列号，无法确认整盘格式化目标。"
        elif any(m in ("/", "/boot", "/boot/efi", "/usr", "/var", "/etc") for m in mounts):
            reason = "系统盘正在使用，请从其他系统启动后离线处理。"
        elif any(len(owners[m]) > 1 for m in mounts) or any(
                len(btrfs_members.get(d.get("uuid"), ())) > 1 for d in [disk, *descendants]):
            reason = "多块硬盘共用此存储空间，请先在存储管理中释放该盘，再刷新。"
        elif (mapped and not (hm and len(mapped) == 1 and mappings.get(name))) or any(d.get("fstype") in ("linux_raid_member", "LVM2_member", "zfs_member", "swap", "crypto_LUKS")
                           for d in [disk, *descendants]):
            reason = "请先释放映射、阵列、交换空间或卷组占用，再刷新。"
        protected = bool(reason)
        disks.append({"ordinary": not hm, "name": name, "id": "/dev/" + name, "serial": serial,
                      "model": disk.get("model") or name, "size": disk.get("size") or 0,
                      "mounts": mounts, "fstype": disk.get("fstype") or "",
                      "pttype": disk.get("pttype") or "", "filesystems": filesystems,
                      "blocked": reason, "protectedUse": protected, "upper": [d["kname"] for d in mapped],
                      "format": "unmapped", "busy": bool(reason or mounts)})
    for item in disks:
        duplicate = sum(d.get("type") == "disk" and (d.get("serial") or "").strip() == item["serial"]
                        for d in report["blockdevices"]) > 1
        if duplicate:
            item["blocked"] = "序列号重复，无法唯一识别硬盘。"
        if not item["serial"] or duplicate:
            item["rowKey"] = "device:" + item["name"]
    return {"ordinary": [d for d in disks if d["ordinary"]], "mappings": mappings,
            "hm": [d for d in disks if not d["ordinary"]]}


def remove_mapping(var, payload):
    name = payload.get("device")
    serial = payload.get("serial")
    with open(lock_path(var), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not serial or not isinstance(name, str):
            raise ValueError("请选择物理盘。")
        rows = inventory()["mappings"].get(name, [])
        entry = next((r for r in rows if r["kernel"] == payload.get("kernel")
                      and r["name"] == payload.get("mapping")), None)
        if not entry or entry["mounted"]:
            raise ValueError("映射已变化或仍在使用，请卸载后刷新。")
        target = _mapping_target(name, serial, entry)
        run(["dmsetup", "remove", target])
        return {"message": "已删除当前映射，未清除磁盘数据和卷记录。"}


def _mapping_target(name, serial, entry):
    path = SYS_BLOCK / entry["kernel"]
    if {p.name for p in (path / "slaves").iterdir()} != {name}:
        raise ValueError("只能删除当前单盘的直接映射。")
    if run(["lsblk", "-dn", "-o", "SERIAL", "/dev/" + name]).stdout.strip() != serial:
        raise ValueError("物理盘已变化，请刷新。")
    target = "/dev/" + entry["kernel"]
    lines = run(["dmsetup", "status", "--noflush", target]).stdout.splitlines()
    if not lines or any(len(line.split()) < 3 or line.split()[2] not in ("linear", "zoned") for line in lines):
        raise ValueError("仅支持删除 linear 或 zoned 映射。")
    return target


def prepare_format(name, serial, mode, confirmed_mounts):
    """Release exactly the confirmed target, while holding the formatting lock."""
    report = inventory(include_hm=True)
    disk = next((d for d in report["ordinary"] + report["hm"]
                 if d["name"] == name and d["serial"] == serial), None)
    if not disk or disk.get("rowKey"):
        raise ValueError(disk["blocked"] if disk else "所选设备与确认的序列号不匹配，请刷新。")
    if disk["ordinary"] != (mode in PLAIN_TYPES):
        raise ValueError("格式化模式与硬盘类型不匹配，请刷新后重新选择。")
    mounts = disk["mounts"]
    if sorted(confirmed_mounts or []) != mounts:
        raise ValueError("挂载点已变化，请刷新后重新确认。")

    mappings = report["mappings"].get(name, [])
    for entry in mappings:
        _mapping_target(name, serial, entry)
    for point in sorted(mounts, key=lambda m: (m != "/", -len(m))):
        run(["umount", "--", point])
    for entry in mappings:
        if entry["name"] == "SMR_" + serial and len(disk["upper"]) > 1:
            _stop_old_volume(entry["name"])
        target = _mapping_target(name, serial, entry)
        run(["dmsetup", "remove", target])
        run(["udevadm", "settle", "--timeout=10"], check=False)
    if disk["pttype"]:
        run(["wipefs", "--all", "--", disk["id"]])
        run(["udevadm", "settle", "--timeout=10"], check=False)
    return disk


def _mountpoints(device):
    listing = json.loads(run(["lsblk", "-J", "-o", "NAME,MOUNTPOINTS", device]).stdout)
    return sorted({mount for item in _walk(listing.get("blockdevices", []))
                   for mount in (item.get("mountpoints") or []) if mount},
                  key=lambda mount: mount.count("/"), reverse=True)


def _journal(var, serial, state, detail, error=""):
    directory = var / "journal"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = int(time.time())
    record = {"id": f"initialize-{serial}-{stamp}-0", "operation": "initialize",
              "state": state, "step": 1 if state == "failed" else 0,
              "detail": detail,
              "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if error:
        record["error"] = error
    path = directory / f"initialize-{serial}-{stamp}-0.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    return path


def _archive_failed(var, serial):
    journal = var / "journal"
    if not journal.is_dir():
        return
    resolved = journal / "resolved"
    for path in journal.glob(f"*-{serial}-*.json"):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if record.get("state") == "failed":
            resolved.mkdir(mode=0o700, exist_ok=True)
            shutil.move(str(path), str(resolved / path.name))


def _disk_id(device):
    target = os.path.realpath(device)
    for path in Path("/dev/disk/by-id").glob("*"):
        if os.path.realpath(path) == target and not path.name.startswith(("wwn-", "scsi-")):
            return str(path)
    return target


def _save_record(var, record):
    path = var / "config.json"
    config = json.loads(path.read_text())
    config.setdefault("disks", [])
    config["disks"] = [item for item in config["disks"]
                       if item.get("serial") != record["serial"]]
    config["disks"].append(record)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def _stop_old_volume(dm):
    mapper = f"/dev/mapper/{dm}"
    result = run(["pvs", "--reportformat", "json", "--noheadings", "-o", "pv_name,vg_name"],
                 check=False)
    if result.returncode == 0:
        try:
            data = json.loads(result.stdout)
            for section in data.get("report", []):
                for row in section.get("pv", []):
                    if os.path.realpath(row.get("pv_name", "").strip()) == os.path.realpath(mapper):
                        vg = row.get("vg_name", "").strip()
                        if vg:
                            run(["vgchange", "-an", vg], check=False)
        except (ValueError, OSError):
            pass


def normalize_mode(mode):
    """Map a caller supplied mode onto one of MODES, or raise."""
    if not isinstance(mode, str):
        raise ValueError("请选择格式化用途。")
    value = mode.strip()
    value = ALIASES.get(value, value)
    if value not in MODES:
        raise ValueError("请选择格式化用途。")
    return value


def _find_tool(name):
    bundled = Path(__file__).resolve().parents[1] / "compat" / "tools" / name
    if bundled.is_file() and os.access(bundled, os.X_OK):
        return str(bundled)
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


def _parse_version(text):
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())


def _tool_version(path, flags):
    for flag in flags:
        try:
            result = run([path, flag], check=False, timeout=15)
        except (OSError, subprocess.SubprocessError):
            continue
        version = _parse_version((result.stdout or "") + "\n" + (result.stderr or ""))
        if version:
            return version
    return None


def detect_tools():
    """Locate the formatting helpers and read their versions.

    Read-only: every probe is a --version style call, nothing is written.  A
    missing tool is reported instead of being installed or built: compiling
    xfsprogs 6.15 on a NAS is slow and easy to get wrong.
    """
    tools = {}
    for name, flags in TOOL_FLAGS.items():
        path = _find_tool(name)
        tools[name] = {"path": path,
                       "version": _tool_version(path, flags) if path else None}
    return tools


def _version_text(version):
    if not version:
        return ""
    return ".".join(str(part) for part in version)


def _dm_zoned_available():
    """True when the dm-zoned target can be loaded on this kernel.

    "Loaded right now" is not the same question: a box whose mappings were just
    torn down has no /sys/module/dm_zoned yet, and native formatting still
    works because dmzadm modprobes the module on demand. Ask the kernel module
    instead, and fall back to the .ko file when modinfo is unavailable.
    """
    if Path("/sys/module/dm_zoned").is_dir():
        return True
    try:
        if run(["modinfo", "dm-zoned"], check=False, timeout=15).returncode == 0:
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        release = os.uname().release
    except (AttributeError, OSError):
        return False
    for suffix in (".ko", ".ko.xz", ".ko.zst", ".ko.gz"):
        if (Path("/lib/modules") / release / "kernel/drivers/md" /
                ("dm-zoned" + suffix)).exists():
            return True
    return False


def format_options(tools=None, module_available=None):
    """Report every formatting mode: availability, trade-offs and warnings.

    tools / module_available exist so the unit tests can describe a machine
    without touching it (fake sysfs, fake version output).
    """
    if tools is None:
        tools = detect_tools()
    if module_available is None:
        module_available = _dm_zoned_available()

    modes = []
    for mode in MODES:
        info = MODE_INFO[mode]
        available, reason = True, ""
        tool_path, version_text = "", ""
        if mode == NATIVE:
            if not module_available:
                available = False
                reason = "内核没有 dm-zoned 模块，无法建立飞牛原生存储空间。"
        else:
            found = tools.get(info["tool"]) or {}
            tool_path = found.get("path") or ""
            version = found.get("version")
            version_text = _version_text(version)
            minimum = None if mode in PLAIN_TYPES else MIN_VERSIONS.get(info["tool"])
            if not tool_path:
                available = False
                reason = ("缺少 {}。可在设置页「一键补齐依赖」里自动安装，"
                          "或手动装好后重试。").format(info["tool"])
            elif minimum and (version is None or tuple(version) < minimum):
                available = False
                reason = "{} 版本过低（{}），需要 {} 及以上。".format(
                    info["tool"], version_text or "未知", _version_text(minimum))
            elif mode in FNOS_MODES and available:
                subscriber = _fnos_requirements()
                if subscriber:
                    available = False
                    reason = subscriber
        modes.append({
            "id": mode, "ordinary": mode in PLAIN_TYPES,
            "recommended": mode in (RECOMMENDED, "ext4"),
            "label": info["label"],
            "desc": info["desc"],
            "perf": info["perf"],
            "warning": info["warning"],
            "available": available,
            "reason": reason,
            "tool": info["tool"],
            "tool_path": tool_path,
            "tool_version": version_text,
        })
    return {"modes": modes, "recommended": RECOMMENDED}


def _assert_idle(device):
    """Refuse to format a device that is still mounted or held open."""
    mounted = _mountpoints(device)
    if mounted:
        raise RuntimeError("设备仍挂载在 {}，请先卸载后再格式化。".format(
            "、".join(mounted)))
    try:
        result = run(["fuser", "--mount", "--silent", device],
                     check=False, timeout=30)
    except (OSError, subprocess.SubprocessError):
        # fuser missing: the mount check above is still in force.
        return
    if result.returncode == 0:
        raise RuntimeError("设备仍被进程占用，请先停止使用再格式化"
                           "（fuser -m {}）。".format(device))


def _dm_mapped(dm):
    if Path("/dev/mapper", dm).exists():
        return True
    result = run(["dmsetup", "info", "--columns", "--noheadings",
                  "-o", "name", dm], check=False)
    return result.returncode == 0


def _label(model, serial):
    return re.sub(r"[^A-Za-z0-9_.+-]+", "_", model or "").strip("_.")[:64] or serial


def _read_uuid(target, mode):
    if mode == ZONEFS:
        # zonefs has no filesystem UUID; the device path is its identity.
        return ""
    result = run(["blkid", "-s", "UUID", "-o", "value", target], check=False)
    fs_uuid = (result.stdout or "").strip()
    if not fs_uuid:
        raise RuntimeError("已完成格式化，但未能读取文件系统 UUID。")
    return fs_uuid


def _format_native(device, serial, model, mode, dm, root):
    _assert_idle(device)
    _stop_old_volume(dm)
    dmzadm = str(Path(root) / "compat" / "dmzadm")
    run([dmzadm, "--stop", device], check=False)
    _assert_idle(device)
    run([dmzadm, "--format", device, "--force", f"--label={dm}"], timeout=1800)
    run([dmzadm, "--start", device], timeout=300)
    run(["udevadm", "settle", "--timeout=10"], check=False)

    mapper = f"/dev/mapper/{dm}"
    run(["wipefs", "--all", "--force", mapper])
    vg = ""
    target = mapper
    if mode == NATIVE:
        vg = "trim_" + str(uuid.uuid4()).replace("-", "_")
        run(["pvcreate", "--force", "--force", "--yes", mapper])
        run(["vgcreate", vg, mapper])
        run(["lvcreate", "--yes", "-l", "100%FREE", "-n", "0", vg])
        target = f"/dev/{vg}/0"
    run(_mkfs_command("btrfs", target, _label(model, serial)), timeout=1800)
    fs_uuid = _read_uuid(target, NATIVE)
    record = {"serial": serial, "id": _disk_id(device), "dm": dm,
              "uuid": fs_uuid, "mode": NATIVE}
    if vg:
        record["vg"] = vg
    return record, fs_uuid


def _mkfs_command(mode, target, label=""):
    """Only zoned layouts need special filesystem geometry or feature flags."""
    tool = MODE_INFO[mode]["tool"]
    args = ["-F" if mode == "ext4" else "-f"]
    if mode == F2FS_ZONED:
        args = ["-m", "-f", "-O", F2FS_FEATURES]
    elif mode == BTRFS_ZONED:
        args += ["-d", "single", "-m", "single"]
    if label and tool == "mkfs.btrfs":
        args += ["-L", label]
    return [_find_tool(tool) or tool, *args, target]


def _format_external(device, serial, model, mode, dm):
    target = _disk_id(device)
    record = {"serial": serial, "id": target, "mode": mode}
    label = _label(model, serial) if mode not in PLAIN_TYPES else ""
    run(_mkfs_command(mode, target, label), timeout=1800)
    run(["udevadm", "settle", "--timeout=10"], check=False)
    fs_uuid = _read_uuid(target, mode)
    record["uuid"] = fs_uuid or target
    if mode in PLAIN_TYPES:
        record["id"] = "/dev/disk/by-uuid/" + fs_uuid
    return record


# ---------------------------------------------------------------------------
# fnos-xfs: XFS on a plain dm-linear mapping, registered as a fnOS storage space
#
# fnOS recognises a storage space by three conditions only (all measured on the
# box): the block device name starts with "dm-", the device-mapper name starts
# with "trim_", and the trim database's mount table has a row whose uuid is that
# dm name.  The filesystem type is never checked.  So an XFS filesystem on one
# linear target is accepted exactly like the LVM volumes fnOS creates itself,
# and the host-managed zoned device keeps its zone semantics behind the mapping.
#
# Ownership rule.  This module only ever deletes or updates a mount row it can
# prove is its own: the row's uuid must equal the dm name recorded in
# volumes.json for that disk.  There is deliberately no "known id range" - the
# operator can add or delete storage spaces at any time, so an id means nothing
# on its own.  Refusing to act is always better than deleting a row we cannot
# prove we own.
# ---------------------------------------------------------------------------

VOL_PREFIX = "/vol"
MAPPER_DIR = Path("/dev/mapper")
DM_NAME_RE = re.compile(r"^trim_[0-9a-f_]+-0$")
# 必须带 prjquota。
#
# 飞牛会给每个用户目录（/volN/1000）设一个 project ID 来做配额，靠的是
# FS_IOC_FSSETXATTR。不挂 prjquota 时这个调用在 f2fs 上直接 EOPNOTSUPP，
# 日志里表现为 `chattr: Operation not supported while setting project`，
# 后果是用户目录建不出来、团队目录建不出来、应用用不了目录。
#
# f2fs 光挂 prjquota 还不够：文件系统本身要用 mkfs.f2fs -O extra_attr,project_quota
# 创建，否则内核认为它不支持项目配额，挂载时 prjquota 也会被忽略。
#
# max_open_zones 限制同时打开的区带数（盘只允许 128 个），只在区带设备上加；
# f2fs 没有这个参数，它在区带上靠 mode=lfs。
# f2fs 必须显式创建 project_quota 特性，否则内核不认 prjquota 挂载选项，
# 飞牛设 project ID 会失败（见下面 FNOS_MOUNT_OPTIONS 的说明）。
# extra_attr 用来存 project ID 需要的扩展属性，两者要一起开。
F2FS_FEATURES = "extra_attr,project_quota"

# 模式到内核文件系统的映射。需要显式 -t 的地方用它，避免把模式名当成 fstype。
FNOS_FSTYPES = {FNOS_XFS: "xfs", FNOS_F2FS: "f2fs", FNOS_BTRFS: "btrfs"}
# 反查表：重装系统后凭盘上的文件系统类型判断它原来是哪种飞牛空间。
FNOS_BY_FSTYPE = {fstype: mode for mode, fstype in FNOS_FSTYPES.items()}

FNOS_MOUNT_OPTIONS = {
    FNOS_XFS: "prjquota,max_open_zones=128",
    FNOS_F2FS: "mode=lfs,prjquota",
    # 与飞牛自己建的 btrfs 空间保持一致：trimacl 打开文件系统层的权限位支持，
    # space_cache=v2 是当前内核的默认空闲空间缓存。不加 ssd/discard：区带盘上
    # discard 会触发区带重置，得不偿失。btrfs 的配额走 qgroups，不需要 prjquota。
    FNOS_BTRFS: "trimacl,space_cache=v2",
}
MOUNT_BACKUP_DIR = Path("/tmp")
MOUNT_BACKUP_KEEP = 3


def _db_prefix():
    """Command prefix that reaches the trim database as the postgres user."""
    if shutil.which("sudo"):
        return ["sudo", "-n", "-u", "postgres"]
    return []


def _psql(sql, check=True, timeout=120):
    """Run one statement on the trim database; return unaligned tuple output."""
    result = run(_db_prefix() + ["psql", "-d", "trim", "-tAc", sql],
                 check=False, timeout=timeout)
    if check and result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError("飞牛存储空间数据库操作失败：{}".format(
            detail or "psql 返回码 {}".format(result.returncode)))
    return (result.stdout or "").strip()


def trim_db_available():
    """Read-only probe: can the trim mount table be queried at all?"""
    try:
        return _psql("select 1") == "1"
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return False


def dm_setup_available():
    if shutil.which("dmsetup"):
        return True
    for directory in ("/sbin", "/usr/sbin", "/bin", "/usr/bin"):
        if (Path(directory) / "dmsetup").exists():
            return True
    return False


def _fnos_requirements(tools=None):
    """Return "" when fnos-xfs can be created here, else the blocking reason."""
    if not dm_setup_available():
        return "缺少 dmsetup，无法建立 dm-linear 映射。"
    try:
        if _psql("select 1") != "1":
            return "无法访问飞牛存储空间数据库（psql -d trim 没有返回结果）。"
    except (OSError, subprocess.SubprocessError, RuntimeError) as error:
        return "无法访问飞牛存储空间数据库：{}。".format(error)
    return ""


def _read_text(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def _is_mounted(mountpoint):
    """True when mountpoint appears as a mount point in /proc/self/mounts."""
    try:
        text = Path("/proc/self/mounts").read_text()
    except OSError:
        return False
    for line in text.splitlines():
        fields = line.split()
        if len(fields) > 1 and fields[1] == mountpoint:
            return True
    return False


def _mount_source(mountpoint):
    """Source device of a mount point, or "" when it is not mounted."""
    try:
        text = Path("/proc/self/mounts").read_text()
    except OSError:
        return ""
    for line in text.splitlines():
        fields = line.split()
        if len(fields) > 2 and fields[1] == mountpoint:
            return fields[0]
    return ""


def _dm_kernel_name(dm):
    """dm-N for a device-mapper name, or "" when it is not mapped."""
    try:
        return os.path.basename(os.path.realpath(str(MAPPER_DIR / dm)))
    except OSError:
        return ""


def _mount_backup():
    """Dump the mount table before an INSERT/DELETE; keep the last three."""
    MOUNT_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = MOUNT_BACKUP_DIR / "smr-mount-backup-{}.sql".format(stamp)
    with open(path, "wb") as handle:
        result = subprocess.run(_db_prefix() + ["pg_dump", "-t", "mount", "trim"],
                                stdout=handle, stderr=subprocess.PIPE, timeout=300)
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    if result.returncode or not size:
        detail = (result.stderr or b"").decode("utf-8", "replace").strip()
        path.unlink(missing_ok=True)
        raise RuntimeError("备份 mount 表失败，已中止：{}".format(
            detail or "pg_dump 没有输出"))
    os.chmod(path, 0o600)
    for old in sorted(MOUNT_BACKUP_DIR.glob("smr-mount-backup-*.sql"))[:-MOUNT_BACKUP_KEEP]:
        old.unlink(missing_ok=True)
    return str(path)


def _mount_rows():
    """id -> uuid for every row in the trim mount table."""
    rows = {}
    for line in _psql("select id, coalesce(uuid, '') from mount order by id").splitlines():
        if "|" not in line:
            continue
        left, right = line.split("|", 1)
        try:
            rows[int(left.strip())] = right.strip()
        except ValueError:
            continue
    return rows


def _record_mode(entry):
    try:
        return normalize_mode(entry.get("mode")) if isinstance(entry, dict) else ""
    except ValueError:
        return ""


def _fnos_records(var):
    """serial -> volumes.json entry, restricted to fnOS space records.

    两种飞牛空间（XFS / F2FS）都算：只认 XFS 会让 f2fs 空间的归属、挂载点登记
    和拆除全部失效。

    Strict on purpose: a broken file must refuse the operation instead of
    silently reporting that no volume belongs to this app.
    """
    result = {}
    for serial, entry in _volumes_for_ownership(var).items():
        if _record_mode(entry) in FNOS_MODES:
            result[str(serial)] = entry
    return result


def _claim_mount_row(var, serial, entry):
    """Locate the mount row this volumes.json record owns, or prove there is none.

    Returns {"id", "uuid", "drift", "message"} where id is None when no row of
    ours exists any more.  Raises when the table contradicts the record: a
    different uuid sits on the recorded id, or two rows carry our dm name.
    """
    dm = str(entry.get("dm") or "").strip()
    if not DM_NAME_RE.match(dm):
        raise RuntimeError("记录里的 dm 名无效（{}），拒绝修改挂载表。".format(dm or "(空)"))
    rows = _mount_rows()
    claimed_elsewhere = set()
    for other_serial, other in _fnos_records(var).items():
        if other_serial == serial:
            continue
        try:
            claimed_elsewhere.add(int(other.get("mount_id")))
        except (TypeError, ValueError):
            continue
    recorded = entry.get("mount_id")
    try:
        recorded = int(recorded)
    except (TypeError, ValueError):
        recorded = None

    # The uuid is the only real identity: it is a random 128-bit name this app
    # generated, so a row carrying it is ours no matter which id it sits on.
    # The recorded id may have been reused by another storage space after our
    # row was deleted, and that must not deadlock cleanup or re-formatting.
    matches = [row_id for row_id, value in rows.items() if value == dm]
    if len(matches) > 1:
        raise RuntimeError(
            "拒绝修改：mount 表有 {} 行的 uuid 都是 {}，无法确定归属。".format(
                len(matches), dm))
    if len(matches) == 1:
        row_id = matches[0]
        if row_id in claimed_elsewhere:
            raise RuntimeError(
                "拒绝修改：mount 表 id={} 的 uuid 是本应用的 {}，但这个 id 同时被"
                "另一个盘的记录占用，无法确定归属。".format(row_id, dm))
        if recorded is not None and row_id == recorded:
            return {"id": recorded, "uuid": dm, "drift": False, "message": ""}
        return {"id": row_id, "uuid": dm, "drift": True,
                "message": "挂载表的 id 与记录不一致（记录 {}，实际 {}），已按 uuid 认定归属。"
                           .format(recorded, row_id)}

    if recorded is not None and recorded in rows:
        note = ("记录里的 id={} 现在属于另一个存储空间（uuid={}）；本应用为这块盘"
                "登记的行已不在表里，不做任何数据库改动。").format(
                    recorded, rows[recorded] or "(空)")
    else:
        note = "挂载表里已经没有本应用的记录行（可能已手动删除），跳过数据库改动。"
    return {"id": None, "uuid": dm, "drift": False, "message": note}


def _delete_mount_row(var, serial, entry):
    """Delete exactly the row this record owns, after a backup and a re-read."""
    claim = _claim_mount_row(var, serial, entry)
    if claim["id"] is None:
        return {"deleted": 0, "backup": "", "message": claim["message"]}
    backup = _mount_backup()
    # psql with -tA prints the RETURNING rows AND the command tag ("DELETE 1"),
    # so counting output lines reports 2 for a single-row delete.  A CTE keeps
    # the answer to exactly one unambiguous number.
    output = _psql("with deleted as (delete from mount where id = {} and uuid = '{}' "
                   "returning id) select count(*) from deleted".format(
                       int(claim["id"]), claim["uuid"]))
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    try:
        deleted = int(lines[-1]) if lines else 0
    except ValueError:
        deleted = -1
    if deleted != 1:
        raise RuntimeError(
            "删除 mount 行失败：影响 {} 行（id={}, uuid={}）；备份在 {}。".format(
                deleted, claim["id"], claim["uuid"], backup))
    return {"deleted": deleted, "backup": backup, "message": claim["message"]}


class MountRowConflict(RuntimeError):
    """The mount table changed between our SELECT and our INSERT.

    MAX(id)+1 is not atomic, so another writer can take the id first.  The
    caller changes the mount point and tries again rather than leaving the
    volume unregistered.
    """


def _is_conflict(text):
    lowered = str(text or "").lower()
    return ("duplicate key" in lowered or "unique constraint" in lowered
            or "重复键" in lowered or "唯一约束" in lowered)


def _insert_mount_row(vol_id, dm, comment):
    """Insert one mount row after proving neither the id nor the uuid is taken."""
    rows = _mount_rows()
    if vol_id in rows:
        raise MountRowConflict("拒绝插入：mount 表 id={} 已被占用（uuid={}）。".format(
            vol_id, rows[vol_id] or "(空)"))
    for row_id, value in rows.items():
        if value == dm:
            raise MountRowConflict("拒绝插入：mount 表已有 uuid={} 的行（id={}）。".format(
                dm, row_id))
    backup = _mount_backup()
    text = str(comment or "").replace("'", "''")[:128]
    try:
        _psql("insert into mount (id, uuid, comment, warn_frsize, stripe_cache_size, "
              "pool_type) values ({}, '{}', '{}', 10, 4096, 0)".format(
                  int(vol_id), dm, text))
    except RuntimeError as error:
        if _is_conflict(error):
            raise MountRowConflict("插入 mount 行时被抢占（id={}）：{}".format(
                vol_id, error))
        raise
    check = _mount_rows()
    if check.get(vol_id) != dm:
        raise RuntimeError("插入后复核失败：id={} 的 uuid 是 {}，不是 {}。".format(
            vol_id, check.get(vol_id) or "(空)", dm))
    return {"backup": backup}


def _next_vol_id(rows):
    """Smallest id above the current maximum whose /vol<id> does not exist."""
    candidate = (max(rows) if rows else 0) + 1
    for _ in range(4096):
        if candidate not in rows and not Path("{}{}".format(VOL_PREFIX, candidate)).exists():
            return candidate
        candidate += 1
    raise RuntimeError("找不到可用的存储空间 id：mount 表与 /vol* 目录都没有空位。")


def _dm_name():
    """Build a dm name in the shape LVM uses for fnOS volumes."""
    return "trim_" + str(uuid.uuid4()).replace("-", "_") + "-0"


def _disk_devno(device):
    """"major:minor" of a whole disk, as dmsetup prints its targets."""
    try:
        name = os.path.basename(os.path.realpath(device))
    except OSError:
        return ""
    return _read_text("/sys/class/block/{}/dev".format(name))


def _same_device(token, target, devno):
    """True when one dmsetup table device (path or major:minor) is our disk."""
    if not token:
        return False
    if token[0] == "/":
        try:
            return os.path.realpath(token) == target
        except OSError:
            return False
    return bool(devno) and token == devno


def _fnos_stale_mappings(device):
    """dm names whose whole table is a linear map of this disk.

    A crashed run can leave a trim_* mapping behind.  It would keep the disk
    busy and leak a device, so it is removed before formatting.  Only mappings
    named trim_* whose every target is a linear map of this very disk qualify,
    which cannot match an unrelated device.

    dmsetup table prints "<name>: <start> <len> <target> <args...>" with the
    device as a path or as major:minor, hence the trailing colon and the devno
    comparison.
    """
    target = os.path.realpath(device)
    devno = _disk_devno(device)
    found = []
    result = run(["dmsetup", "table"], check=False)
    if result.returncode:
        return found
    for line in (result.stdout or "").splitlines():
        fields = line.split()
        if len(fields) < 6:
            continue
        name = fields[0].rstrip(":")
        if not name.startswith("trim_") or name == "trim_":
            continue
        tokens = fields[1:]
        devices = []
        index = 0
        while index < len(tokens):
            # segment: <start> <length> <target> <dev> <offset>
            if index + 5 > len(tokens) or tokens[index + 2] != "linear":
                devices = []
                break
            devices.append(tokens[index + 3])
            index += 5
        if not devices or index != len(tokens):
            continue
        if all(_same_device(item, target, devno) for item in devices):
            found.append(name)
    return found


def _fnos_teardown(var, serial):
    """Remove this disk's previous fnOS space (XFS or F2FS), if there is one.

    必须两种都拆：只认 XFS 的话，重新格式化一块 f2fs 空间不会先清理旧记录，
    挂载表里就会多出一行指向已废弃 dm 的僵尸登记。
    """
    entry = _volumes_for_ownership(var).get(serial)
    if _record_mode(entry) not in FNOS_MODES:
        return None
    return _fnos_release(var, serial, entry)


def _fnos_release(var, serial, entry, dm_override=""):
    """Delete our row, unmount lazily, drop the mapping, remove the directory.

    The order matters: fnOS's monitor holds a handle on the /vol directory, so
    the mount table row has to go first, then the lazy unmount, then the dm
    device - otherwise umount reports EBUSY forever.
    """
    dm = str(entry.get("dm") or dm_override or "")
    mountpoint = str(entry.get("mountpoint") or "")
    detail = {"serial": serial, "dm": dm, "mount_id": entry.get("mount_id"),
              "mountpoint": mountpoint, "warnings": [], "row": {},
              "dm_removed": False, "unmounted": []}

    detail["row"] = _delete_mount_row(var, serial, entry)
    if detail["row"].get("message"):
        detail["warnings"].append(detail["row"]["message"])

    mapper = str(MAPPER_DIR / dm) if dm else ""
    mapper_real = ""
    if mapper and os.path.exists(mapper):
        try:
            mapper_real = os.path.realpath(mapper)
        except OSError:
            mapper_real = ""
    targets = []
    if mapper_real:
        targets.extend(_mountpoints(mapper))
    if mountpoint and mountpoint not in targets:
        # Only unmount a path that is actually backed by OUR mapping.  A stale
        # record (its row was deleted elsewhere and the id was reused) must
        # never unmount somebody else's storage space that happens to sit on
        # the same path.
        source = _mount_source(mountpoint)
        ours = False
        if source and mapper_real:
            try:
                ours = os.path.realpath(source) == mapper_real
            except OSError:
                ours = False
        if ours:
            targets.append(mountpoint)
        elif source:
            detail["warnings"].append(
                "{} 上挂的是 {}，不是本应用的映射 {}，未卸载。".format(
                    mountpoint, source, dm or "(空)"))
    for target in targets:
        result = run(["umount", "--", target], check=False)
        if result.returncode:
            run(["umount", "--lazy", "--", target], check=False)
        detail["unmounted"].append(target)
    if targets:
        # A lazy unmount detaches at once but the kernel needs a moment before
        # the dm device is released; fnOS also has to notice the row is gone.
        time.sleep(2.0)
    still = [target for target in targets if _is_mounted(target)]
    if still:
        detail["warnings"].append("仍然挂载：{}".format("、".join(still)))

    if dm and _dm_mapped(dm):
        for _ in range(10):
            result = run(["dmsetup", "remove", dm], check=False)
            if result.returncode == 0:
                detail["dm_removed"] = True
                break
            time.sleep(1.0)
        if not detail["dm_removed"]:
            detail["warnings"].append("dmsetup remove {} 失败（设备仍忙）。".format(dm))

    if mountpoint and Path(mountpoint).is_dir():
        removed = False
        for _ in range(5):
            try:
                os.rmdir(mountpoint)
                removed = True
                break
            except OSError:
                time.sleep(1.0)
        if not removed and Path(mountpoint).is_dir():
            detail["warnings"].append("无法删除目录 {}（非空或仍被占用）。".format(mountpoint))

    detail["forgotten"] = _forget_volume(var, serial)
    return detail


def release_fnos_xfs(var, serial):
    """Turn one fnOS storage space (XFS or F2FS) back into a plain disk.

    名字里的 xfs 是历史原因（最初只支持 XFS），实际两种飞牛空间都要能拆。
    早先这里只认 FNOS_XFS，导致 f2fs 空间在界面上根本拆不掉：拆除被拒，用户
    再格式化时只能新建一个空间，于是同一块盘在挂载表里留下两行。
    """
    if not isinstance(serial, str) or not serial:
        raise ValueError("请选择要拆回裸盘的硬盘。")
    var = Path(var)
    with open(LOCK_PATH, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entry = _volumes_for_ownership(var).get(serial)
        mode = _record_mode(entry)
        if mode not in FNOS_MODES:
            raise ValueError("这块盘没有本应用创建的飞牛空间记录，拒绝改动挂载表。")
        detail = _fnos_release(var, serial, entry)
    message = "已把 {} 的飞牛原生空间拆回裸盘。".format(serial)
    if detail["warnings"]:
        message += "（{}）".format("；".join(detail["warnings"]))
    detail["message"] = message
    return detail


def _format_fnos_space(device, serial, model, var, mode=FNOS_XFS):
    """dm-linear over the whole disk, XFS on it, one row in fnOS's mount table.

    Returns (record, fs_uuid, rollback).  On failure everything this call did
    is undone before the exception leaves; the returned rollback exists so the
    caller can also undo the work if writing volumes.json fails afterwards.
    """
    _assert_idle(device)
    for name in _fnos_stale_mappings(device):
        run(["dmsetup", "remove", name], check=False)
    _fnos_teardown(var, serial)
    # Teardown can leave the disk busy for a moment.
    for _ in range(10):
        try:
            _assert_idle(device)
            break
        except RuntimeError:
            time.sleep(1.0)
    else:
        _assert_idle(device)

    disk_id = _disk_id(device)
    result = run(["blockdev", "--getsz", disk_id], check=False)
    try:
        sectors = int((result.stdout or "").strip())
    except ValueError:
        sectors = 0
    if sectors <= 0:
        raise RuntimeError("读取磁盘扇区数失败：blockdev 返回 {!r}。".format(
            (result.stdout or "").strip()))

    rows = _mount_rows()
    vol_id = _next_vol_id(rows)
    dm = _dm_name()
    mapper = str(MAPPER_DIR / dm)
    mountpoint = "{}{}".format(VOL_PREFIX, vol_id)
    comment = "SMR-{}".format(serial)

    created = {"dm": False, "vol": False, "mounted": False, "row": False}

    def rollback():
        """Undo every completed step; safe to call more than once."""
        problems = []
        if created["row"]:
            try:
                _psql("delete from mount where id = {} and uuid = '{}' returning id"
                      .format(int(vol_id), dm))
                created["row"] = False
            except Exception as error:  # rollback must never raise
                problems.append("回滚删除 mount 行失败：{}".format(error))
        if created["mounted"]:
            run(["umount", "--lazy", "--", mountpoint], check=False)
            created["mounted"] = False
        if created["vol"]:
            for _ in range(5):
                try:
                    os.rmdir(mountpoint)
                    created["vol"] = False
                    break
                except OSError:
                    time.sleep(1.0)
            if created["vol"]:
                problems.append("回滚未能删除目录 {}".format(mountpoint))
        if created["dm"]:
            for _ in range(10):
                check = run(["dmsetup", "remove", dm], check=False)
                if check.returncode == 0:
                    created["dm"] = False
                    break
                time.sleep(1.0)
            if created["dm"]:
                problems.append("回滚未能移除 dm 映射 {}".format(dm))
        return problems

    try:
        run(["dmsetup", "create", dm, "--table",
             "0 {} linear {} 0".format(sectors, disk_id)])
        created["dm"] = True
        run(["udevadm", "settle", "--timeout=10"], check=False)
        if not os.path.exists(mapper):
            raise RuntimeError("dmsetup create 已返回，但 {} 不存在。".format(mapper))
        kernel_name = _dm_kernel_name(dm)
        zoned = _read_text("/sys/block/{}/queue/zoned".format(kernel_name)) if kernel_name else ""
        if zoned and zoned != "host-managed":
            raise RuntimeError(
                "dm 映射建好后区带信息不对（/sys/block/{}/queue/zoned = {}），已回滚。"
                .format(kernel_name, zoned))

        layout = BARE_FSTYPES[FNOS_FSTYPES[mode]]
        run(_mkfs_command(layout, mapper), timeout=1800)
        run(["udevadm", "settle", "--timeout=10"], check=False)
        fstype = (run(["blkid", "-o", "value", "-s", "TYPE", mapper],
                      check=False).stdout or "").strip()
        expected = FNOS_FSTYPES.get(mode, "xfs")
        if fstype != expected:
            raise RuntimeError("格式化后 blkid 报告的类型是 {!r}，不是 {}，已回滚。"
                               .format(fstype, expected))
        fs_uuid = _read_uuid(mapper, mode)

        # The INSERT is the last step on purpose: an operator killing the run
        # (SIGKILL cannot be caught) leaves at most an unmapped device and a
        # directory, never a mount-table row pointing at a half-made volume.
        # MAX(id)+1 is not atomic, so a lost race is retried with a new id: the
        # filesystem lives on the mapping, not on the directory.
        for attempt in range(3):
            Path(mountpoint).mkdir(mode=0o755, parents=True, exist_ok=True)
            created["vol"] = True
            run(["mount", "-t", expected, "-o", FNOS_MOUNT_OPTIONS[mode],
                 mapper, mountpoint])
            created["mounted"] = True
            if not _is_mounted(mountpoint):
                raise RuntimeError("挂载命令已返回，但 {} 不在挂载表里。".format(
                    mountpoint))
            try:
                _insert_mount_row(vol_id, dm, comment)
            except MountRowConflict as conflict:
                if attempt >= 2:
                    raise RuntimeError(
                        "挂载表 id 连续 3 次被抢占，已回滚：{}".format(conflict))
                run(["umount", "--lazy", "--", mountpoint], check=False)
                created["mounted"] = False
                try:
                    os.rmdir(mountpoint)
                    created["vol"] = False
                except OSError:
                    pass
                vol_id = _next_vol_id(_mount_rows())
                mountpoint = "{}{}".format(VOL_PREFIX, vol_id)
                continue
            created["row"] = True
            break

        record = {"mode": mode, "dm": dm, "mount_id": vol_id,
                  "mountpoint": mountpoint, "uuid": fs_uuid,
                  "disk": disk_id, "sectors": sectors, "zoned": zoned or ""}
        return record, fs_uuid, rollback
    except Exception:
        rollback()
        raise


def _mount_external(record, model, serial, requested=None):
    mode = record["mode"]
    fstype = MOUNT_TYPES.get(mode)
    if not fstype:
        return None
    mountpoint = Path(VOL00) / _mount_name(model, serial, requested)
    mountpoint.mkdir(mode=0o755, parents=True, exist_ok=True)
    options = BARE_MOUNT_OPTIONS.get(mode, "")
    extra = ["-o", options] if options else []
    if mode == ZONEFS:
        run(["mount", "-t", fstype] + extra + [record["id"], str(mountpoint)])
    else:
        run(["mount", "-t", fstype] + extra +
            ["-U", record["uuid"], str(mountpoint)])
    record["mountpoint"] = str(mountpoint)
    return mountpoint


def _volume_path(var):
    return Path(var) / "volumes.json"


def _write_volumes(var, data):
    path = _volume_path(var)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    return path


def _save_volume_entry(var, serial, fields):
    """Write one volumes.json entry, keeping every key the caller supplies.

    Deliberately not in config.json: the compiled backend round-trips that file
    through its own struct, so an unknown key would be dropped on its next
    write. This sidecar is only read by this module and by automount.py.
    """
    path = _volume_path(var)
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[str(serial)] = fields
    return _write_volumes(var, data)


def _save_volume(var, record, mountpoint):
    """Remember where an app-managed /vol00 volume is mounted."""
    return _save_volume_entry(var, record["serial"],
                              {"mountpoint": str(mountpoint),
                               "mode": record["mode"],
                               "id": record["id"],
                               "uuid": record["uuid"]})


def _forget_volume(var, serial):
    """Drop this disk's volumes.json entry; returns False when there was none."""
    path = _volume_path(var)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or serial not in data:
        return False
    data.pop(serial, None)
    _write_volumes(var, data)
    return True


def _forget_record(var, serial):
    """Drop a stale config.json registration for one disk.

    The compiled backend keeps its own disk list there.  A previous native or
    xfs-zoned registration for the same disk would make the page show two
    different modes for one disk, so fnos-xfs removes it.  Unrelated fields of
    config.json are preserved.
    """
    path = Path(var) / "config.json"
    try:
        config = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(config, dict):
        return False
    disks = config.get("disks")
    if not isinstance(disks, list):
        return False
    kept = [item for item in disks
            if not (isinstance(item, dict) and item.get("serial") == serial)]
    if len(kept) == len(disks):
        return False
    config["disks"] = kept
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    return True


def _refresh_volume_uuid(var, serial, device, entry):
    """Keep the recorded filesystem UUID in step with the disk.

    Re-formatting changes the UUID, so a stale record would make every later
    mount-by-UUID fail. After a successful mount the disk is authoritative;
    write back what blkid reports, ignoring failures (the mount already works).
    """
    try:
        result = run(["blkid", "-s", "UUID", "-o", "value", device], check=False)
        fresh = (result.stdout or "").strip()
    except Exception:
        return
    if not fresh or fresh == entry.get("uuid"):
        return
    # Two records pointing at one filesystem would mount the same disk twice under
    # different mount points, so never let a refresh steal another record's UUID.
    try:
        for other_serial, other in volumes(var).items():
            if other_serial == serial or not isinstance(other, dict):
                continue
            if other.get("uuid") == fresh:
                print("Refusing to point {} at {}: already recorded for {}."
                      .format(serial, fresh, other_serial), flush=True)
                return
    except Exception as error:
        print("Could not check {} UUID ownership: {!r}".format(serial, error), flush=True)
    try:
        record = dict(entry)
        record["serial"] = serial
        record["uuid"] = fresh
        _save_volume(var, record, str(entry.get("mountpoint") or ""))
        print("Updated {} filesystem UUID to {}.".format(serial, fresh), flush=True)
    except Exception as error:
        print("Could not refresh {} UUID: {!r}".format(serial, error), flush=True)


class VolumeRecordError(RuntimeError):
    """volumes.json exists but cannot be read; that is not "no records"."""


def volumes_strict(var):
    """Read volumes.json and say whether the read worked: (records, error).

    Three outcomes the caller must be able to tell apart:
      * (dict, "")      - read fine (possibly empty: no records at all)
      * ({}, "")        - the file does not exist yet
      * ({}, "...")     - the file exists but cannot be read or parsed

    Only the last one is an error, and it must not be folded into "no records":
    a corrupt file that reads as empty would make the app claim nothing is its
    own, which leaves the operator unable to clean up or re-format - and
    guessing is worse, because the same table may hold other people's storage
    spaces.
    """
    path = _volume_path(var)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}, ""
    except OSError as error:
        return {}, "无法读取 {}：{}".format(path, error)
    try:
        data = json.loads(text)
    except ValueError as error:
        return {}, "{} 无法解析：{}".format(path, error)
    if not isinstance(data, dict):
        return {}, "{} 的结构不是对象".format(path)
    return data, ""


def _volumes_for_ownership(var):
    """volumes.json for ownership decisions: a broken file is fatal, not empty.

    Refusing is the only safe answer.  Both branches carry a fix, so the dead
    end is one edit away from being resolved instead of being a trap.
    """
    records, error = volumes_strict(var)
    if error:
        raise VolumeRecordError(
            "{}。为避免误删不属于本应用的存储空间，已停止操作；"
            "备份后删除该文件即可按物理事实重建登记。".format(error))
    return records


def volumes(var):
    """Best-effort read for display paths; ownership paths use volumes_strict."""
    records, error = volumes_strict(var)
    return records


def _device_from_serial(serial):
    """Find /dev/disk/by-id/ata-*<serial>; the serial is what survives reboots."""
    by_id = Path("/dev/disk/by-id")
    try:
        candidates = sorted(os.listdir(str(by_id)))
    except OSError:
        return ""
    for name in candidates:
        if not name.startswith("ata-") or not name.endswith(serial):
            continue
        if len(name) > len(serial) and name[-len(serial) - 1] not in "-_":
            continue
        path = by_id / name
        try:
            if path.exists():
                return str(path)
        except OSError:
            continue
    return ""


def _mount_fnos_locked(var, serial, entry, action):
    """Re-attach one fnos-xfs volume: rebuild the mapping, then mount it.

    Called with the record already read.  The dm mapping is not LVM, so nothing
    else recreates it after a reboot; this is the same step automount.py runs at
    boot, made available from the page so a failed boot mount can be retried
    without rebooting.
    """
    with open(LOCK_PATH, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        dm = str(entry.get("dm") or "")
        mountpoint = str(entry.get("mountpoint") or "")
        if not DM_NAME_RE.match(dm):
            raise ValueError("这块盘的飞牛原生空间记录里没有有效的 dm 名，拒绝挂载。")
        if not mountpoint.startswith(VOL_PREFIX):
            raise ValueError("这块盘的记录里没有有效的 /vol<id> 挂载点，拒绝挂载。")
        if action != "mount":
            raise ValueError("飞牛原生空间的挂载点由飞牛管理；"
                             "要释放请用「拆回裸盘」。")
        mapper = str(MAPPER_DIR / dm)
        if _is_mounted(mountpoint):
            return {"serial": serial, "action": "mount", "mountpoint": mountpoint,
                    "message": "已经挂载在 {}。".format(mountpoint)}
        if not _dm_mapped(dm):
            disk = str(entry.get("disk") or "")
            if not disk or not os.path.exists(disk):
                disk = _device_from_serial(serial)
            if not disk:
                raise RuntimeError("找不到序列号为 {} 的磁盘，无法重建 dm 映射。".format(serial))
            try:
                sectors = int(entry.get("sectors") or 0)
            except (TypeError, ValueError):
                sectors = 0
            if sectors <= 0:
                probe = run(["blockdev", "--getsz", disk], check=False)
                try:
                    sectors = int((probe.stdout or "").strip())
                except ValueError:
                    sectors = 0
            if sectors <= 0:
                raise RuntimeError("读不到磁盘扇区数，无法重建 dm 映射。")
            run(["dmsetup", "create", dm, "--table",
                 "0 {} linear {} 0".format(sectors, disk)])
            run(["udevadm", "settle", "--timeout=10"], check=False)
            if not os.path.exists(mapper):
                raise RuntimeError("dmsetup create 已返回，但 {} 不存在。".format(mapper))
        Path(mountpoint).mkdir(mode=0o755, parents=True, exist_ok=True)
        # FNOS_MOUNT_OPTIONS 是按模式分的 dict，早先这里直接把整个 dict 当选项
        # 字符串传给了 mount，导致「恢复映射」必然失败。按记录里的模式取对应选项。
        mode = entry.get("mode") or FNOS_XFS
        result = run(["mount", "-t", FNOS_FSTYPES.get(mode, "xfs"),
                      "-o", FNOS_MOUNT_OPTIONS.get(mode, "prjquota"),
                      mapper, mountpoint],
                     check=False)
        if result.returncode:
            raise RuntimeError("挂载失败：{}".format(
                (result.stderr or result.stdout or "").strip()))
        if not _is_mounted(mountpoint):
            raise RuntimeError("挂载命令已返回，但没有在挂载表里看到 {}。".format(mountpoint))
        return {"serial": serial, "action": "mount", "mountpoint": mountpoint,
                "message": "已挂载到 {}。".format(mountpoint)}


def mount_external(var, serial, action="mount"):
    """Mount or unmount an app-managed bare-zoned volume.

    The compiled backend only mounts dm-zoned + Btrfs, so an xfs-zoned, zonefs
    or btrfs-zoned volume has to be handled here: its record has no dm mapping
    at all. The mount point written at format time lives in volumes.json.
    """
    if not isinstance(serial, str) or not serial:
        raise ValueError("请选择要挂载的硬盘。")
    if action not in {"mount", "unmount"}:
        raise ValueError("挂载动作无效。")
    entry = volumes(var).get(serial)
    if not isinstance(entry, dict):
        # A disk that fnOS mounted by itself has no record here.  Unmounting it
        # is still a legitimate request (the page offers it), so do that by
        # looking the mount points up from the serial instead of refusing.
        if action == "unmount":
            return _unmount_unrecorded(var, serial)
        raise ValueError("没有这块盘的外置卷记录，请先格式化或登记此挂载。")
    mode = normalize_mode(entry.get("mode"))
    # 两种飞牛空间都由 _mount_fnos_locked 处理（重建 dm 映射再挂载）。
    # 这里只认 FNOS_XFS 的话，fnos-f2fs 会落到下面的外置卷分支然后报错，
    # 表现为「飞牛空间（F2FS）在应用里点挂载没反应」。
    if mode in FNOS_MODES:
        return _mount_fnos_locked(var, serial, entry, action)
    fstype = MOUNT_TYPES.get(mode)
    if not fstype:
        raise ValueError("只有外置盘格式（btrfs-zoned / zonefs / xfs-zoned / "
                         "f2fs-zoned）可以在本应用里挂载。")
    device = str(entry.get("id") or "")
    if not device:
        raise ValueError("登记里没有设备路径，请重新格式化。")

    with open(LOCK_PATH, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        mounted = _mountpoints(device)
        if action == "unmount":
            for mountpoint in mounted:
                result = run(["umount", "--", mountpoint], check=False)
                if result.returncode:
                    run(["umount", "--lazy", "--", mountpoint])
            left = _mountpoints(device)
            if left:
                raise RuntimeError("卸载失败：{} 仍在挂载。".format("、".join(left)))
            return {"serial": serial, "action": "unmount", "mountpoint": "",
                    "message": "已卸载 {} 的外置卷。".format(serial)}
        if mounted:
            return {"serial": serial, "action": "mount",
                    "mountpoint": mounted[0],
                    "message": "已经挂载在 {}。".format(mounted[0])}
        mountpoint = str(entry.get("mountpoint") or (Path(VOL00) / serial))
        target = Path(mountpoint)
        target.mkdir(mode=0o755, parents=True, exist_ok=True)
        if mode == ZONEFS:
            options = BARE_MOUNT_OPTIONS.get(mode, "")
            extra = ["-o", options] if options else []
            result = run(["mount", "-t", fstype] + extra +
                         [device, str(target)], check=False)
        else:
            # 优先用登记里的文件系统 UUID：by-id 路径会随设备名漂移，UUID 更稳。
            # 但 UUID 会因为重新格式化而变化，登记过期时不能就此失败——回退到
            # 直接按设备路径挂，并把新 UUID 写回登记，避免用户卡在"登记永远对不上"。
            fs_uuid = str(entry.get("uuid") or "")
            options = BARE_MOUNT_OPTIONS.get(mode, "")
            extra = ["-o", options] if options else []
            result = None
            if fs_uuid:
                result = run(["mount", "-t", fstype] + extra +
                             ["-U", fs_uuid, str(target)], check=False)
            if result is None or result.returncode:
                if fs_uuid:
                    print("Mount by UUID {} failed, falling back to {}."
                          .format(fs_uuid, device), flush=True)
                result = run(["mount", "-t", fstype] + extra +
                             [device, str(target)], check=False)
        if result.returncode:
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError("挂载失败：{}。{}".format(
                mountpoint, detail or "mount 返回码 {}".format(result.returncode)))
        # 挂载后按实际挂载表复核，避免"命令返回成功但没挂上"被当成成功。
        if not _mountpoints(device):
            raise RuntimeError("挂载命令已返回，但没有在挂载表里看到 {}。"
                               .format(mountpoint))
        _refresh_volume_uuid(var, serial, device, entry)
        return {"serial": serial, "action": "mount", "mountpoint": mountpoint,
                "message": "已挂载到 {}。".format(mountpoint)}


def _by_id_for_serial(serial):
    """Path of /dev/disk/by-id/ata-*_<serial>, or "" when the disk is absent."""
    if not isinstance(serial, str) or not serial:
        return ""
    try:
        entries = sorted(Path("/dev/disk/by-id").iterdir())
    except OSError:
        return ""
    for entry in entries:
        name = entry.name
        if not name.startswith("ata-") or "-part" in name:
            continue
        if name.rsplit("_", 1)[-1] == serial:
            return str(entry)
    return ""


def _unmount_unrecorded(var, serial):
    """Unmount a volume that has no record of its own.

    Only touch mount points that really belong to this serial: the device is
    resolved through /dev/disk/by-id, and the mount list is read from the
    kernel rather than from memory.
    """
    by_id = _by_id_for_serial(serial)
    if not by_id:
        raise ValueError("找不到序列号为 {} 的硬盘。".format(serial))
    with open(LOCK_PATH, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        mountpoints = _mountpoints(by_id)
        if not mountpoints:
            return {"serial": serial, "action": "unmount", "mountpoint": "",
                    "message": "{} 本来就没有挂载。".format(serial)}
        for mountpoint in mountpoints:
            result = run(["umount", "--", mountpoint], check=False)
            if result.returncode:
                run(["umount", "--lazy", "--", mountpoint])
        left = _mountpoints(by_id)
        if left:
            raise RuntimeError("卸载失败：{} 仍在挂载。".format("、".join(left)))
        return {"serial": serial, "action": "unmount", "mountpoint": "",
                "message": "已卸载 {}（未登记的外置卷）。".format(serial)}


def adopt_external(var, serial):
    """Register a volume that is already mounted but has no record of its own.

    fnOS mounts disks it discovers by itself under /vol00/<model>, and nothing
    writes a record for those, so the page can only show them and offer no
    action.  Adopting reads the facts back from the machine - filesystem type,
    filesystem UUID and the current mount point - and writes exactly the record
    a format would have written, which makes the volume manageable afterwards.

    Nothing is mounted, formatted or unmounted here: the volume is already in
    the state being recorded.
    """
    if not isinstance(serial, str) or not serial:
        raise ValueError("请选择要登记的硬盘。")

    by_id = _by_id_for_serial(serial)
    if not by_id:
        raise ValueError("找不到序列号为 {} 的硬盘。".format(serial))

    known = volumes(var)
    if isinstance(known.get(serial), dict):
        raise ValueError("这块盘已经有登记了，无需重复登记。")

    fstype = (run(["blkid", "-s", "TYPE", "-o", "value", by_id],
                  check=False).stdout or "").strip()
    mode = BARE_FSTYPES.get(fstype)
    if not mode:
        raise ValueError("{} 上的文件系统是 {!r}，只支持 {}，无法登记。".format(
            serial, fstype or "未知",
            "、".join(sorted(BARE_FSTYPES))))

    with open(LOCK_PATH, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        mountpoints = _mountpoints(by_id)
        prefix = str(VOL00) + "/"
        usable = [path for path in mountpoints if path.startswith(prefix)]
        if not usable:
            raise ValueError(
                "{} 当前没有挂在 {} 下的挂载点，无法登记。".format(serial, VOL00))
        if len(usable) > 1:
            raise ValueError("{} 有多个挂载点（{}），请先清理到只剩一个。".format(
                serial, "、".join(usable)))
        fs_uuid = (run(["blkid", "-s", "UUID", "-o", "value", by_id],
                       check=False).stdout or "").strip()
        record = {"serial": serial, "id": by_id, "mode": mode, "uuid": fs_uuid}
        _save_volume(var, record, usable[0])
        return {"serial": serial, "action": "adopt", "mountpoint": usable[0],
                "mode": mode,
                "message": "已登记 {}（{}，挂在 {}）。".format(
                    serial, mode, usable[0])}


def adopt_candidates(var):
    """列出可以「恢复为飞牛空间」的盘：盘上有文件系统，但本应用没有记录。

    重装系统后就是这个状态 —— 数据盘完好，记录全没了。界面需要知道哪些盘
    能恢复，否则只能把所有没有记录的盘都显示成「未格式化」，用户面对一块
    装着 12 TB 数据盘的界面只看到「格式化」按钮，那是灾难。

    只读：只跑 blkid 看类型，不建映射、不挂载、不写任何东西。
    """
    known = volumes(var)
    found, warnings = [], []
    try:
        entries = sorted(Path("/dev/disk/by-id").iterdir())
    except OSError as error:
        return {"candidates": [], "warnings": ["读不到 /dev/disk/by-id：{}".format(error)]}

    for entry in entries:
        name = entry.name
        if not name.startswith("ata-") or "-part" in name:
            continue
        serial = name.rsplit("_", 1)[-1]
        if not serial or isinstance(known.get(serial), dict):
            continue                      # 已经有记录，不属于待恢复
        by_id = str(entry)
        fstype = (run(["blkid", "-s", "TYPE", "-o", "value", by_id],
                      check=False).stdout or "").strip()
        if not fstype:
            continue                      # 空盘，本来就是要格式化的
        if fstype in ("LVM2_member", "linux_raid_member"):
            warnings.append("{} 上是 {}，那是飞牛自己建的存储空间，"
                            "请用飞牛「存储空间管理」恢复。".format(serial, fstype))
            continue
        mode = FNOS_BY_FSTYPE.get(fstype)
        if not mode:
            warnings.append("{} 上是 {}，不是飞牛空间的文件系统，"
                            "可以在硬盘页「登记」成外置卷。".format(serial, fstype))
            continue
        device = str(Path(by_id).resolve())
        if _fnos_stale_mappings(_disk_id(device)):
            continue                      # 映射还在，该走「恢复映射」
        fs_uuid = (run(["blkid", "-s", "UUID", "-o", "value", by_id],
                       check=False).stdout or "").strip()
        found.append({"serial": serial, "fstype": fstype, "mode": mode,
                      "uuid": fs_uuid, "disk": by_id})

    return {"candidates": found, "warnings": warnings}


def adopt_fnos_space(var, serial, mode=""):
    """把盘上已经存在的文件系统重新登记成飞牛空间。

    用途是重装系统之后恢复：dm-linear 是 1:1 直通映射，所以文件系统其实就
    在裸盘的偏移 0 上，blkid 直接读盘就能认出类型和 UUID。重装后 volumes.json
    和飞牛的 mount 表都没了，但盘上的数据完好，这个函数把中间那层映射和登记
    重新建起来。

    **不格式化、不写盘上任何数据。** 只做三件事：建 dm 映射、插 mount 行、挂载。
    所以它不会毁掉任何东西；映射或挂载失败会回滚，盘回到原样。

    注意：新的 /vol 编号可能和重装前不一样（mount 表是空的，从空位重新分配）。
    飞牛的共享、用户是系统盘上的数据，重装后本来就要重建，盘上的 ACL 数据
    （user.smr_trim_acl）不受影响。
    """
    if not isinstance(serial, str) or not serial:
        raise ValueError("请选择要恢复的硬盘。")

    by_id = _by_id_for_serial(serial)
    if not by_id:
        raise ValueError("找不到序列号为 {} 的硬盘。".format(serial))
    if isinstance(volumes(var).get(serial), dict):
        raise ValueError("这块盘已经有登记了，不需要恢复。如果空间挂不上，"
                         "请用「恢复映射」。")
    if not trim_db_available():
        raise ValueError("读不到飞牛的存储空间表（trim 库），无法登记。")

    fstype = (run(["blkid", "-s", "TYPE", "-o", "value", by_id],
                  check=False).stdout or "").strip()
    if fstype in ("LVM2_member", "linux_raid_member"):
        raise ValueError("{} 上是 {}，这是飞牛自己建的存储空间（带 LVM/RAID），"
                         "请用飞牛的「存储空间管理」恢复，不要用本功能。"
                         .format(serial, fstype))
    detected = FNOS_BY_FSTYPE.get(fstype)
    if not detected:
        raise ValueError("{} 上的文件系统是 {!r}，认不出是哪种飞牛空间"
                         "（支持 xfs / f2fs / btrfs）。".format(
                             serial, fstype or "未知"))
    if mode and normalize_mode(mode) != detected:
        raise ValueError("这块盘上实际是 {}，和指定的 {} 不符，已拒绝。"
                         .format(detected, mode))
    mode = detected

    fs_uuid = (run(["blkid", "-s", "UUID", "-o", "value", by_id],
                   check=False).stdout or "").strip()
    probe = run(["blockdev", "--getsz", by_id], check=False)
    try:
        sectors = int((probe.stdout or "").strip())
    except ValueError:
        sectors = 0
    if sectors <= 0:
        raise RuntimeError("读不到磁盘扇区数，无法建立映射。")

    with open(LOCK_PATH, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # 这块盘上如果已经有本应用的映射，说明是在恢复一个「映射还在」的场景，
        # 那就该走「恢复映射」而不是这里。
        for name in _fnos_stale_mappings(_disk_id(by_id)):
            raise ValueError("{} 上已经有映射 {} 了，请用「恢复映射」。"
                             .format(serial, name))

        rows = _mount_rows()
        vol_id = _next_vol_id(rows)
        dm = _dm_name()
        mapper = str(MAPPER_DIR / dm)
        mountpoint = "{}{}".format(VOL_PREFIX, vol_id)
        created = {"dm": False, "mounted": False, "row": False}

        def rollback():
            problems = []
            if created["row"]:
                try:
                    _psql("delete from mount where id = {} and uuid = '{}'"
                          .format(int(vol_id), dm))
                except Exception as error:
                    problems.append(str(error))
            if created["mounted"]:
                run(["umount", "--lazy", "--", mountpoint], check=False)
            if created["dm"]:
                run(["dmsetup", "remove", dm], check=False)
            try:
                os.rmdir(mountpoint)
            except OSError:
                pass
            return problems

        try:
            run(["dmsetup", "create", dm, "--table",
                 "0 {} linear {} 0".format(sectors, _disk_id(by_id))])
            created["dm"] = True
            run(["udevadm", "settle", "--timeout=10"], check=False)
            if not os.path.exists(mapper):
                raise RuntimeError("映射已建立，但 {} 不存在。".format(mapper))
            Path(mountpoint).mkdir(mode=0o755, parents=True, exist_ok=True)
            run(["mount", "-t", FNOS_FSTYPES[mode], "-o",
                 FNOS_MOUNT_OPTIONS[mode], mapper, mountpoint])
            created["mounted"] = True
            if not _is_mounted(mountpoint):
                raise RuntimeError("挂载命令已返回，但 {} 不在挂载表里。".format(
                    mountpoint))
            _insert_mount_row(vol_id, dm, "SMR-{}".format(serial))
            created["row"] = True
        except Exception:
            rollback()
            raise

        try:
            _save_volume_entry(var, serial, {
                "mode": mode, "dm": dm, "mount_id": vol_id,
                "mountpoint": mountpoint, "uuid": fs_uuid,
                "disk": by_id, "sectors": sectors, "zoned": ""})
        except Exception:
            rollback()
            raise

        return {"serial": serial, "mode": mode, "dm": dm,
                "mount_id": vol_id, "mountpoint": mountpoint,
                "message": "已把 {} 恢复成飞牛空间 {}（{}）。盘上数据未改动。"
                           .format(serial, mountpoint, mode)}


def _mount_name(model, serial, requested=None):
    """Pick the directory under /vol00 for an external volume.

    The model alone is not unique: two HC620 drives of the same part number
    would fight over one directory, and the second mount would either fail or
    shadow the first. The serial number is the only stable identity, so it is
    always part of the name. A caller supplied name wins when it is usable.
    """
    if requested:
        cleaned = re.sub(r"[^A-Za-z0-9_.+-]+", "_", requested).strip("_.")
        if cleaned:
            return cleaned
    stem = re.sub(r"[^A-Za-z0-9_.+-]+", "_", model or "").strip("_.")
    return "{}_{}".format(stem, serial) if stem else serial


def remount_volume(var, serial, requested=None):
    """把一个外置卷挂到 /vol00 下另一个目录名。

    用户可能不满意自动起的名字（型号_序列号），也可能想把盘挪到自己习惯的路径。
    只对 /vol00 外置卷有意义：飞牛原生空间挂在 /vol<n>，名字由飞牛决定。

    步骤：卸下当前挂载点 -> 按新名字重新挂载 -> 更新 volumes.json。
    任一步失败都会把记录恢复成原样，不会留下“记录说在某处、实际没挂”的状态。
    """
    if not isinstance(serial, str) or not serial:
        raise ValueError("缺少硬盘序列号。")
    records, error = volumes_strict(var)
    if error:
        raise ValueError(error)
    record = records.get(serial)
    if not isinstance(record, dict):
        raise ValueError("这块盘没有卷记录，无法修改挂载点。")
    mode = normalize_mode(record.get("mode"))
    if mode not in MOUNT_TYPES:
        raise ValueError("只有外置卷（btrfs/zonefs/xfs/f2fs）可以修改挂载点；"
                         "飞牛空间挂载点由飞牛决定。")
    original = str(record.get("mountpoint") or "")

    model = ""
    device = record.get("id") or record.get("disk") or ""
    if device:
        try:
            name = os.path.basename(os.path.realpath(device))
            model = Path("/sys/block/{}/device/model".format(name)).read_text().strip()
        except OSError:
            model = ""

    if original and os.path.ismount(original):
        result = run(["umount", original], check=False)
        if result.returncode:
            raise RuntimeError("卸载 {} 失败：{}".format(
                original, (result.stderr or "").strip() or result.returncode))

    try:
        mountpoint = _mount_external(record, model, serial, requested)
        if mountpoint is None:
            raise RuntimeError("该卷类型不支持外置挂载。")
    except Exception:
        if original:
            try:
                _mount_external(dict(record, mode=mode), model, serial,
                                Path(original).name)
            except Exception:
                pass
        raise

    record["mountpoint"] = str(mountpoint)
    records[serial] = record
    _write_volumes(var, records)
    # 旧的挂载点目录可能只剩一个空壳，留着会让 /vol00 里出现一批看不出归属的
    # 目录。只删空目录：里面还有东西就说明不是我们该动的。
    if original and original != str(mountpoint):
        try:
            os.rmdir(original)
        except OSError:
            pass
    return {"serial": serial, "mountpoint": str(mountpoint),
            "message": "已把 {} 挂到 {}".format(serial, mountpoint)}


def initialize(var, root, serial, device_name, model, mode, confirm,
               mount_name=None, confirmed_mounts=None):
    if not isinstance(serial, str) or not serial or confirm != serial:
        raise ValueError("请准确输入所选硬盘的完整序列号。")
    if "/" in serial or serial in (".", ".."):
        raise ValueError("当前序列号无法用作挂载目录名。")
    mode = normalize_mode(mode)
    choice = {item["id"]: item for item in format_options()["modes"]}.get(mode)
    if choice is None:
        raise ValueError("请选择格式化用途。")
    if not choice["available"]:
        raise ValueError(choice["reason"] or "所选格式化方式当前不可用。")
    dm = f"SMR_{serial}"
    var, root = Path(var), Path(root)

    with open(lock_path(var), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        selected = prepare_format(device_name, serial, mode, confirmed_mounts)
        device, model = selected["id"], selected["model"]
        if mode in HM_MODES and mode not in FNOS_MODES:
            entry = _volumes_for_ownership(var).get(serial)
            if _record_mode(entry) in FNOS_MODES:
                _delete_mount_row(var, serial, entry)
                _forget_volume(var, serial)
        journal_path = _journal(var, serial, "running", "按页面选中的设备重建存储")
        rollback = None
        try:
            if mode == NATIVE:
                record, fs_uuid = _format_native(device, serial, model, mode, dm, root)
            elif mode in FNOS_MODES:
                record, fs_uuid, rollback = _format_fnos_space(
                    device, serial, model, var, mode)
            else:
                record = _format_external(device, serial, model, mode, dm)
            if mode in FNOS_MODES:
                # A fnOS storage space is not a /vol00 volume, and the compiled
                # backend must not keep its own registration for this disk.
                _forget_record(var, serial)
                _save_volume_entry(var, serial, {
                    "mountpoint": record["mountpoint"],
                    "mode": record["mode"],
                    "mount_id": record["mount_id"],
                    "dm": record["dm"],
                    "uuid": record["uuid"],
                    "disk": record["disk"],
                    "sectors": record["sectors"]})
                message = ("已按所选设备重建 {} 的存储，并登记为飞牛存储空间 {}"
                           "（映射 {}）。").format(
                               serial, record["mountpoint"], record["dm"])
            else:
                if mode in HM_MODES:
                    _save_record(var, record)
                message = f"已按所选设备重建 {serial} 的存储。"
                if mode != NATIVE:
                    mountpoint = _mount_external(record, model, serial, mount_name)
                    if mountpoint is not None:
                        _save_volume(var, record, mountpoint)
                        message = "已按所选设备重建 {} 的存储，并挂载到 {}。".format(
                            serial, mountpoint)
            _archive_failed(var, serial)
            journal_path.unlink(missing_ok=True)
            return {"serial": serial, "mode": mode,
                    "mountpoint": record.get("mountpoint", ""),
                    "message": message}
        except Exception as error:
            if rollback is not None:
                try:
                    problems = rollback()
                except Exception as rollback_error:  # never hide the real error
                    problems = ["回滚本身失败：{}".format(rollback_error)]
                detail = "{}（回滚：{}）".format(error, "；".join(problems)) if problems \
                    else "{}（已回滚本次操作）".format(error)
                journal_path.unlink(missing_ok=True)
                _journal(var, serial, "failed", "初始化中断", detail)
                raise RuntimeError(detail) from error
            journal_path.unlink(missing_ok=True)
            _journal(var, serial, "failed", "初始化中断", str(error))
            raise
