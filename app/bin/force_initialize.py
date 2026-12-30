"""Initialize the exact physical device selected and confirmed in the UI."""

import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time


BTRFS_ZONED = "btrfs-zoned"
ZONEFS = "zonefs"
XFS_ZONED = "xfs-zoned"
F2FS_ZONED = "f2fs-zoned"
DM_BTRFS = "btrfs-dmz"
COMPAT = Path(__file__).resolve().parents[1] / "compat"
DMZADM = str(COMPAT / "dmzadm")
ALIASES = {"external": BTRFS_ZONED}
RECOMMENDED = XFS_ZONED

MOUNT_TYPES = {BTRFS_ZONED: "btrfs", ZONEFS: "zonefs", XFS_ZONED: "xfs",
               F2FS_ZONED: "f2fs"}
# 外置卷的挂载选项。区带盘有两个必须显式给的东西：
#   XFS  max_open_zones=128 —— 盘只允许同时打开 128 个区带，不给这个上限时
#        多个文件并发写入会报 too many open zones；
#   F2FS mode=lfs            —— 区带设备上必须用 LFS 模式，否则 mkfs 的区带
BARE_MOUNT_OPTIONS = {XFS_ZONED: "max_open_zones=128",
                      F2FS_ZONED: "mode=lfs"}
# Reverse map used when a volume already exists on disk and has to be adopted
# rather than formatted: the probed filesystem says which mode it must be.
BARE_FSTYPES = {fstype: mode for mode, fstype in MOUNT_TYPES.items()}


# External volumes are mounted under /vol00/<model>_<serial>. Module level
# paths keep the mount point and the lock testable without a real /vol00.
VOL00 = Path("/vol00")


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
    DM_BTRFS: {
        "label": "Btrfs（dm-zoned）",
        "tool": "mkfs.btrfs",
        "desc": "通过 dm-zoned 映射后创建普通 Btrfs，挂到 /vol00。",
        "perf": "适合经常增删和覆盖文件的外置卷。",
        "warning": "回收区带会增加写入量，持续写入可能降速。",
    },
    BTRFS_ZONED: {
        "label": "Btrfs（zoned）",
        "tool": "mkfs.btrfs",
        "desc": "裸盘 btrfs，挂到 /vol00。",
        "perf": "只写不删的长期归档，比如监控录像、素材入库。",
        "warning": "空间紧张时可能出现回收困难。",
    },
    ZONEFS: {
        "label": "zonefs",
        "tool": "mkzonefs",
        "desc": "每个区带是一个只能追加写的文件。",
        "perf": "写一次、读很多的固定归档。",
        "warning": "文件与区带一一对应。不适合日常使用。",
    },
    XFS_ZONED: {
        "label": "XFS（zoned）",
        "tool": "mkfs.xfs",
        "desc": "裸盘 XFS，挂到 /vol00。",
        "perf": "适合影视库、备份等大文件存储。",
        "warning": "需要内核支持 XFS Zoned。",
    },
    F2FS_ZONED: {
        "label": "F2FS（zoned）",
        "tool": "mkfs.f2fs",
        "desc": "裸盘 F2FS，LFS 模式，挂到 /vol00。",
        "perf": "照片、文档、代码这类大量小文件。",
        "warning": "F2FS 会预留部分空间用于垃圾回收。",
    },
}

PLAIN_TYPES = tuple(mode for mode, info in MODE_INFO.items() if info.get("ordinary"))
HM_MODES = tuple(mode for mode in MODE_INFO if mode not in PLAIN_TYPES)
MODES = HM_MODES + PLAIN_TYPES
MOUNT_TYPES.update({fs: fs for fs in PLAIN_TYPES})
MOUNT_TYPES[DM_BTRFS] = "btrfs"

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
    if args[0] in TOOL_FLAGS:
        args = [_find_tool(args[0]) or args[0], *args[1:]]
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
    return Path(var) / "smr-manager.lock"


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
    bundled = COMPAT / "tools" / name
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


def format_options(tools=None, module_available=None):
    """Report every formatting mode: availability, trade-offs and warnings.

    tools / module_available exist so the unit tests can describe a machine
    without touching it (fake sysfs, fake version output).
    """
    if tools is None:
        tools = detect_tools()

    modes = []
    for mode in MODES:
        info = MODE_INFO[mode]
        available, reason = True, ""
        tool_path, version_text = "", ""
        found = tools.get(info["tool"]) or {}
        tool_path = found.get("path") or ""
        version = found.get("version")
        version_text = _version_text(version)
        minimum = None if mode in PLAIN_TYPES else MIN_VERSIONS.get(info["tool"])
        if not tool_path:
            available = False
            reason = "缺少 {}。".format(info["tool"])
        elif minimum and (version is None or tuple(version) < minimum):
            available = False
            reason = "{} 版本过低（{}），需要 {} 及以上。".format(
                info["tool"], version_text or "未知", _version_text(minimum))
        if mode == DM_BTRFS:
            if module_available is None:
                module_available = dm_supported()
            if not module_available:
                available, reason = False, "需要 dm-zoned 内核模块和可用的 dmzadm。"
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


def dm_supported():
    try:
        run([DMZADM, "--version"], timeout=5)
        if Path("/sys/module/dm_zoned").exists():
            return True
        return run(["modinfo", "dm-zoned"], check=False, timeout=5).returncode == 0
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False


def _mapper(dm):
    return Path("/dev/mapper") / dm


def _activate(device, dm):
    mapper = _mapper(dm)
    if not mapper.exists():
        run([DMZADM, "--start", device], timeout=300)
        run(["udevadm", "settle", "--timeout=10"], check=False)
    if not mapper.exists():
        raise RuntimeError("映射未出现：" + str(mapper))
    return str(mapper)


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
    if mode == DM_BTRFS:
        run([DMZADM, "--format", target, "--force", "--label=" + dm], timeout=1800)
        target = _activate(target, dm)
        record["dm"] = dm
    label = _label(model, serial) if mode not in PLAIN_TYPES else ""
    run(_mkfs_command(mode, target, label), timeout=1800)
    run(["udevadm", "settle", "--timeout=10"], check=False)
    fs_uuid = _read_uuid(target, mode)
    record["uuid"] = fs_uuid or target
    if mode in PLAIN_TYPES:
        record["id"] = "/dev/disk/by-uuid/" + fs_uuid
    return record


F2FS_FEATURES = "extra_attr,project_quota"


def _mount_external(record, model, serial, requested=None):
    mode = record["mode"]
    fstype = MOUNT_TYPES.get(mode)
    if not fstype:
        return None
    mountpoint = Path(VOL00) / _mount_name(model, serial, requested)
    mountpoint.mkdir(mode=0o755, parents=True, exist_ok=True)
    options = BARE_MOUNT_OPTIONS.get(mode, "")
    extra = ["-o", options] if options else []
    if mode == DM_BTRFS:
        run(["mount", "-t", "btrfs", str(_mapper(record["dm"])), str(mountpoint)])
    elif mode == ZONEFS:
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
                               "uuid": record["uuid"],
                               **({"dm": record["dm"]} if record.get("dm") else {})})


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


def mount_external(var, serial, action="mount"):
    """Mount, unmount or release an external volume.

    """
    if not isinstance(serial, str) or not serial:
        raise ValueError("请选择要挂载的硬盘。")
    if action not in {"mount", "unmount", "release"}:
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
    if action == "release" and mode != DM_BTRFS:
        raise ValueError("只有 dm-zoned 外置卷有映射。")
    fstype = MOUNT_TYPES.get(mode)
    if not fstype:
        raise ValueError("只有外置盘格式（btrfs-zoned / btrfs-dmz / zonefs / xfs-zoned / "
                         "f2fs-zoned）可以在本应用里挂载。")
    device = str(entry.get("id") or "")
    if not device:
        raise ValueError("登记里没有设备路径，请重新格式化。")

    with open(Path(var) / "smr-manager.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if mode == DM_BTRFS:
            dm = entry["dm"]
            device = _device_from_serial(serial) or device
            if action == "release":
                if _mapper(dm).exists():
                    if _mountpoints(str(_mapper(dm))):
                        raise ValueError("请先卸载外置卷。")
                    run([DMZADM, "--stop", device])
                return {"serial": serial, "action": action, "message": "已解除映射，卷记录已保留。"}
            if action == "unmount" and not _mapper(dm).exists():
                return {"serial": serial, "action": action, "mountpoint": "", "message": "已卸载。"}
            device = _activate(device, dm)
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
        if mode in (ZONEFS, DM_BTRFS):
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
    with open(Path(var) / "smr-manager.lock", "a") as lock:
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

    with open(Path(var) / "smr-manager.lock", "a") as lock:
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
        raise ValueError("只有外置卷可以修改挂载点。"
                         "")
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
    dm = "SMR_" + serial
    if mode == DM_BTRFS and len(dm.encode()) >= 32:
        raise ValueError("dm-zoned 映射名最长 31 字节，当前序列号过长。")
    var, root = Path(var), Path(root)

    with open(lock_path(var), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        selected = prepare_format(device_name, serial, mode, confirmed_mounts)
        device, model = selected["id"], selected["model"]
        journal_path = _journal(var, serial, "running", "按页面选中的设备重建存储")
        try:
            record = _format_external(device, serial, model, mode, dm)
            message = f"已按所选设备重建 {serial} 的存储。"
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
            journal_path.unlink(missing_ok=True)
            _journal(var, serial, "failed", "初始化中断", str(error))
            raise
