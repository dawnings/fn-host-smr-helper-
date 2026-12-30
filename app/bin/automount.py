#!/usr/bin/env python3
"""Mount app-managed volumes again after a reboot.

fnOS mounts its own storage pools itself: those records carry a "dm" field and
the compiled backend owns the dm-zoned + LVM + Btrfs path.  The three bare
zoned modes (btrfs-zoned / zonefs / xfs-zoned) deliberately have no dm mapping,
so the backend ignores them on boot and a volume stays unmounted until someone
presses 挂载使用 in the page.  This script is the missing boot step: it reads
the sidecar written at format time (volumes.json, next to config.json) and
mounts every recorded volume back to its recorded mount point.

fnos-xfs needs one more step, and needs it early.  Its volume looks like a
native fnOS storage space (a dm device named trim_*, a row in the trim mount
table, mounted on /vol<id>), but the mapping is not LVM: nothing rebuilds it at
boot, and fnOS would find a mount-table row whose device does not exist and try
to mount Btrfs on it.  So for those records this script rebuilds the dm-linear
mapping from the disk that carries the serial, mounts the XFS filesystem, and
the unit is ordered Before=trim_main.service: by the time fnOS starts, the
volume is already mounted exactly as it left it.

Command line (used by cmd/install_callback, cmd/uninstall_init and the unit):

  automount.py --apply [--wait 30]      mount every recorded volume
  automount.py --status                 JSON state, read-only
  automount.py --install-service        write + enable the unit (no start)
  automount.py --uninstall-service      disable + remove the unit

Safety rules:

  * devices are resolved by serial through /dev/disk/by-id/ata-*, never
    /dev/sdX, because a reboot renumbers them;
  * the "already mounted" check runs first, so a second run is a no-op;
  * blkid must report the filesystem type the record claims, otherwise the
    record is skipped instead of mounted somewhere wrong;
  * one bad record never aborts the others, and a mount failure only changes
    the exit code: the systemd unit has TimeoutStartSec=60 and must never
    block boot.

volumes.json is deliberately not config.json: the compiled backend round-trips
config.json through its own struct and would drop fields it does not know.
app/bin/force_initialize.py owns the writer; this module only reads it.  The
shape is {serial: {"mountpoint", "mode", "id", "uuid"}}.
"""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

BY_ID = Path("/dev/disk/by-id")
MOUNTS = Path("/proc/self/mounts")
UNIT = Path("/etc/systemd/system/smr-manager-automount.service")
UNIT_NAME = "smr-manager-automount"
# 开机兜底单元：automount 跑完、飞牛起来之后再检查一次重复挂载。
DEDUPE_UNIT = Path("/etc/systemd/system/smr-manager-dedupe.service")
DEDUPE_NAME = "smr-manager-dedupe"
DEFAULT_VAR = Path("/usr/local/apps/@appdata/com-dawnings-hm-smr-helper")
# Same lock force_initialize.py takes around format/mount, so an automatic
# mount cannot race a manual one.
LOCK_PATH = "/run/smr-manager.lock"

# Expectation table for the bare zoned modes.  Kept separate from
# force_initialize.MOUNT_TYPES on purpose: this file is the unit's ExecStart and
# stays a standalone script, so a future refactor there cannot silently break
# boot mounting.
PLAIN_TYPES = ("ext4", "xfs", "btrfs", "f2fs")
MOUNT_TYPES = {**{fs: fs for fs in PLAIN_TYPES}, "xfs-zoned": "xfs", "btrfs-zoned": "btrfs", "zonefs": "zonefs",
              "f2fs-zoned": "f2fs"}
ALIASES = {"external": "btrfs-zoned"}
NATIVE = "native"

# A fnOS storage space backed by our own dm-linear mapping.  It is mounted on
# /vol<id> (not /vol00) and its device-mapper name must equal the trim mount
# table's uuid, so it is handled separately from the /vol00 modes above.
FNOS_XFS = "fnos-xfs"
FNOS_F2FS = "fnos-f2fs"
# dm-linear + btrfs 直接建在区带上：飞牛的原生文件系统，不需要兼容层。
FNOS_BTRFS = "fnos-btrfs"
FNOS_MODES = (FNOS_XFS, FNOS_F2FS, FNOS_BTRFS)
FNOS_FSTYPES = {FNOS_XFS: "xfs", FNOS_F2FS: "f2fs", FNOS_BTRFS: "btrfs"}
# 与 force_initialize.FNOS_MOUNT_OPTIONS 保持一致：prjquota 是必需的。
# 飞牛给用户目录设 project ID 做配额，不挂 prjquota 时 f2fs 会 EOPNOTSUPP，
# 用户目录和团队目录都建不出来。
# 外置区带卷的挂载选项，与 force_initialize.BARE_MOUNT_OPTIONS 保持一致。
# XFS 需要 max_open_zones（盘只允许同时打开 128 个区带），
# F2FS 在区带上必须 mode=lfs。btrfs / zonefs 不需要额外选项。
BARE_MOUNT_OPTIONS = {"xfs-zoned": "max_open_zones=128",
                      "f2fs-zoned": "mode=lfs"}

FNOS_MOUNT_OPTIONS = {
    FNOS_XFS: "prjquota,max_open_zones=128",
    FNOS_F2FS: "mode=lfs,prjquota",
    # 与 force_initialize 保持一致：btrfs 走飞牛原生路径，只开 trimacl。
    FNOS_BTRFS: "trimacl,space_cache=v2",
}
DM_DIR = Path("/dev/mapper")
DM_NAME_RE = re.compile(r"^trim_[0-9a-f_]+-0$")

DEFAULT_WAIT = 30.0
POLL_SECONDS = 0.5
PROBE_TIMEOUT = 10
MOUNT_TIMEOUT = 20

MOUNTED = "mounted"
READY = "ready"
MISSING = "missing"
MISMATCH = "type-mismatch"
UNKNOWN = "unknown-fstype"
INVALID = "invalid"
IGNORED = "ignored"


class AutomountError(RuntimeError):
    """A rejected install/uninstall step, or an unusable volumes file."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _run(command, timeout=120):
    """Run one command and return (returncode, combined output)."""
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=timeout)
    except (OSError, subprocess.SubprocessError) as error:
        return 1, str(error)
    output = (result.stdout or "") + (result.stderr or "")
    return result.returncode, output.strip()


def _unescape(field):
    """Undo the octal escapes /proc/self/mounts uses for space and friends."""
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)),
                  field)


def mount_table(path=None):
    """Map mount point -> {source, fstype} from /proc/self/mounts."""
    path = Path(path) if path else MOUNTS
    table = {}
    try:
        text = path.read_text()
    except (OSError, ValueError):
        return table
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        mountpoint = _unescape(fields[1])
        if not mountpoint.startswith("/"):
            continue
        # 选项也带上：「详情」里要显示这块盘实际是用什么参数挂的。挂载参数
        # 不出现在别处，不在这里收集的话界面只能猜。
        table[mountpoint] = {"source": _unescape(fields[0]),
                             "fstype": fields[2],
                             "options": fields[3] if len(fields) > 3 else ""}
    return table


def normalize_mode(value):
    """Accept the legacy "external" alias, like force_initialize does."""
    mode = str(value or "").strip().lower()
    return ALIASES.get(mode, mode)


def load_volumes(var):
    """Read the sidecar.  A missing or broken file is an empty record set."""
    path = Path(var) / "volumes.json"
    try:
        data = json.loads(path.read_text())
    except OSError:
        return {}, ""
    except ValueError as error:
        return {}, "volumes.json 无法解析：{}".format(error)
    if not isinstance(data, dict):
        return {}, "volumes.json 结构不是对象，已忽略。"
    return data, ""


def _unrecorded_mounts():
    """Mount points under /vol00 that no record claims.  Only used for warnings."""
    found = []
    try:
        lines = Path("/proc/self/mounts").read_text().splitlines()
    except OSError:
        return found
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        mountpoint = parts[1].replace("\\040", " ")
        if mountpoint.startswith("/vol00/"):
            found.append(mountpoint)
    return sorted(set(found))


def records(var):
    """Normalise volumes.json into a stable, sorted list of record items."""
    data, error = load_volumes(var)
    items = []
    for serial in sorted(data):
        entry = data[serial]
        if not isinstance(entry, dict):
            entry = {}
        items.append({"serial": str(serial), "entry": entry})
    return items, error


# ---------------------------------------------------------------------------
# Device and filesystem probing
# ---------------------------------------------------------------------------

def resolve_record(entry, serial, by_id):
    if entry.get("mode") not in PLAIN_TYPES:
        return resolve_device(serial, by_id)
    link = Path(by_id or BY_ID).parent / "by-uuid" / str(entry.get("uuid", ""))
    return {"serial": serial, "link": str(link), "device": os.path.realpath(link),
            "present": bool(entry.get("uuid")) and link.exists()}


def resolve_device(serial, by_id=None):
    """Find the stable by-id link for one serial number.

    The serial is the only identity that survives a reboot: /dev/sdX moves.
    Partitions ("...-part1") and WWN/SCSI aliases never match because the
    serial has to end the link name after a - or _ separator.
    """
    by_id = Path(by_id) if by_id else BY_ID
    name = str(serial or "").strip()
    result = {"serial": name, "link": "", "device": "", "present": False}
    if not name:
        return result
    try:
        candidates = sorted(os.listdir(str(by_id)))
    except OSError:
        return result
    for candidate in candidates:
        if not candidate.startswith("ata-") or not candidate.endswith(name):
            continue
        if len(candidate) > len(name) and candidate[-len(name) - 1] not in "-_":
            continue
        link = by_id / candidate
        try:
            if not os.path.exists(str(link)):
                continue
        except OSError:
            continue
        result["link"] = str(link)
        result["device"] = os.path.realpath(str(link))
        result["present"] = True
        return result
    return result


def device_fstype(device, run=None):
    """Read the filesystem type with blkid, falling back to lsblk.

    An empty answer means "could not determine", which is not the same as a
    mismatch: some util-linux builds do not know zonefs.
    """
    run = run or _run
    code, output = run(["blkid", "-o", "value", "-s", "TYPE", device],
                       PROBE_TIMEOUT)
    value = output.strip().splitlines()[0].strip().lower() if (
        code == 0 and output.strip()) else ""
    if value:
        return value
    code, output = run(["lsblk", "-no", "FSTYPE", device], PROBE_TIMEOUT)
    if code == 0 and output.strip():
        return output.strip().splitlines()[0].strip().lower()
    return ""


def wait_for_devices(items, timeout=DEFAULT_WAIT, poll=POLL_SECONDS,
                     by_id=None):
    """Wait until every mountable record's device exists, at most timeout.

    Returns the serials that never appeared.  Waiting early is what makes the
    unit reliable without a fixed sleep: udev usually wins the race in under a
    second, and a box whose disks are late still gets the remaining 30 seconds.
    """
    by_id = Path(by_id) if by_id else BY_ID
    mountable = [item for item in items
                 if normalize_mode(item["entry"].get("mode")) in MOUNT_TYPES
                 or normalize_mode(item["entry"].get("mode")) in FNOS_MODES]
    if not mountable:
        return []
    deadline = time.monotonic() + max(0.0, float(timeout or 0.0))
    while True:
        pending = [item["serial"] for item in mountable
                   if not resolve_record(item["entry"], item["serial"], by_id)["present"]]
        if not pending:
            return []
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return pending
        time.sleep(min(float(poll or 0.0) or POLL_SECONDS, remaining))


# ---------------------------------------------------------------------------
# Read-only evaluation of one record
# ---------------------------------------------------------------------------

def inspect(entry, serial, by_id=None, mounts_path=None, run=None):
    """Describe what would happen to one record, without changing anything."""
    run = run or _run
    entry = entry if isinstance(entry, dict) else {}
    mode = normalize_mode(entry.get("mode"))
    mountpoint = entry.get("mountpoint")
    result = {
        "serial": str(serial), "mode": mode, "mountpoint":
        mountpoint if isinstance(mountpoint, str) else "",
        "expected_fstype": MOUNT_TYPES.get(mode, ""),
        "fstype": "", "link": "", "device": "", "device_exists": False,
        "mountpoint_exists": False, "mounted": False, "source": "",
        "options": "", "state": "", "message": "",
    }

    if mode in FNOS_MODES:
        return fnos_inspect(entry, serial, by_id, mounts_path, run)

    if mode not in MOUNT_TYPES:
        if mode == NATIVE:
            result["state"] = IGNORED
            result["message"] = "飞牛原生存储空间，由飞牛自己挂载。"
        else:
            result["state"] = INVALID
            result["message"] = ("记录里的格式化模式无法识别，已跳过：{}"
                                 .format(mode or "(空)"))
        return result

    if (not isinstance(mountpoint, str) or not mountpoint.startswith("/")
            or mountpoint == "/"):
        result["state"] = INVALID
        result["message"] = "记录里没有可用的挂载点，已跳过。"
        return result

    result["mountpoint_exists"] = os.path.isdir(mountpoint)
    # Resolve the by-id link even when the volume is already mounted, so the
    # status view can say which device backs the mount point.  blkid is left
    # out on that path: it is the expensive probe.
    resolved = resolve_record(entry, serial, by_id)
    result["link"] = resolved["link"]
    result["device"] = resolved["device"]
    result["device_exists"] = resolved["present"]
    table = mount_table(mounts_path)
    existing = table.get(mountpoint)
    if existing:
        result["mounted"] = True
        result["source"] = existing["source"]
        result["options"] = existing.get("options", "")
        result["state"] = MOUNTED
        other = existing["source"]
        if (resolved["present"] and other.startswith("/")
                and os.path.realpath(other) != resolved["device"]):
            # Mounted, but not by the disk the record names.  Never unmount
            # here: just say so, the operator decides.
            result["message"] = (
                "已挂载在 {}，但来源是 {}，不是记录里的设备，未做改动。"
                .format(mountpoint, other))
        else:
            result["message"] = "已挂载在 {}".format(mountpoint)
        return result

    if not resolved["present"]:
        result["state"] = MISSING
        result["message"] = ("设备未找到：/dev/disk/by-id/ata-*{} 不存在，"
                             "已跳过。".format(serial))
        return result

    fstype = device_fstype(resolved["device"], run)
    result["fstype"] = fstype
    if fstype and fstype != result["expected_fstype"]:
        result["state"] = MISMATCH
        result["message"] = ("文件系统类型不匹配：设备是 {}，记录要求 {}，"
                             "为防止挂错已跳过。".format(
                                 fstype, result["expected_fstype"]))
        return result
    if not fstype:
        if mode == "zonefs":
            # zonefs has no ordinary superblock that every util-linux build
            # recognises.  The mount below still carries -t zonefs, so the
            # kernel refuses a device that is not zonefs: trying is safe.
            result["state"] = READY
            result["message"] = ("blkid 未识别出文件系统类型，按记录的模式 "
                                 "zonefs 挂载。")
            return result
        result["state"] = UNKNOWN
        result["message"] = ("无法识别设备上的文件系统类型，无法确认是 {}，"
                             "已跳过。".format(result["expected_fstype"]))
        return result

    result["state"] = READY
    result["message"] = "待挂载到 {}".format(mountpoint)
    return result


def evaluate(items, by_id=None, mounts_path=None, run=None):
    """Evaluate every record; one broken record never hides the others."""
    results = []
    for item in items:
        try:
            results.append(inspect(item["entry"], item["serial"], by_id,
                                   mounts_path, run))
        except Exception as error:  # never let one record break the run
            results.append({
                "serial": item.get("serial", ""), "mode": "", "mountpoint": "",
                "expected_fstype": "", "fstype": "", "link": "", "device": "",
                "device_exists": False, "mountpoint_exists": False,
                "mounted": False, "source": "", "options": "",
                "state": INVALID,
                "message": "检查记录失败，已跳过：{}".format(error),
            })
    return results


# ---------------------------------------------------------------------------
# fnos-xfs: dm-linear mapping + XFS on /vol<id>
# ---------------------------------------------------------------------------

def fnos_inspect(entry, serial, by_id=None, mounts_path=None, run=None):
    """Evaluate one fnos-xfs record: dm-linear mapping, XFS, fnOS mount row.

    The filesystem UUID is not used to find the device: the recorded dm name is
    the identity fnOS itself uses (the mount table's uuid column), and the XFS
    lives directly on that mapping, so the mapping has to be rebuilt from the
    disk that carries the serial.
    """
    run = run or _run
    mountpoint = entry.get("mountpoint")
    dm = str(entry.get("dm") or "")
    mode = normalize_mode(entry.get("mode"))
    if mode not in FNOS_MODES:
        mode = FNOS_XFS
    expected = FNOS_FSTYPES.get(mode, "xfs")
    result = {
        "serial": str(serial), "mode": mode,
        "mountpoint": mountpoint if isinstance(mountpoint, str) else "",
        "expected_fstype": expected, "fstype": "",
        "link": "", "device": "", "device_exists": False,
        "mountpoint_exists": False, "mounted": False, "source": "",
        "state": "", "message": "",
        "dm": dm, "mapper": "", "dm_exists": False, "sectors": 0,
    }
    if not DM_NAME_RE.match(dm):
        result["state"] = INVALID
        result["message"] = "记录里的 dm 名无效，已跳过：{}".format(dm or "(空)")
        return result
    result["mapper"] = str(DM_DIR / dm)
    if (not isinstance(mountpoint, str) or not mountpoint.startswith("/vol")
            or mountpoint == "/"):
        result["state"] = INVALID
        result["message"] = "记录里的挂载点无效（应形如 /vol5），已跳过。"
        return result
    try:
        result["sectors"] = int(entry.get("sectors") or 0)
    except (TypeError, ValueError):
        result["sectors"] = 0

    # Prefer the by-id path recorded at format time, fall back to the serial.
    resolved = {"link": "", "device": "", "present": False}
    recorded = entry.get("disk")
    if isinstance(recorded, str) and recorded:
        try:
            if os.path.exists(recorded):
                resolved = {"link": recorded,
                            "device": os.path.realpath(recorded),
                            "present": True}
        except OSError:
            pass
    if not resolved["present"]:
        resolved = resolve_device(serial, by_id)
    result["link"] = resolved["link"]
    result["device"] = resolved["device"]
    result["device_exists"] = resolved["present"]
    result["dm_exists"] = os.path.exists(result["mapper"])
    result["mountpoint_exists"] = os.path.isdir(mountpoint)

    table = mount_table(mounts_path)
    existing = table.get(mountpoint)
    if existing:
        result["mounted"] = True
        result["source"] = existing["source"]
        result["options"] = existing.get("options", "")
        result["state"] = MOUNTED
        other = existing["source"]
        try:
            mismatched = (result["dm_exists"] and other.startswith("/")
                          and os.path.realpath(other) != os.path.realpath(result["mapper"]))
        except OSError:
            mismatched = False
        if mismatched:
            result["message"] = (
                "已挂载在 {}，但来源是 {}，不是记录里的映射 {}，未做改动。"
                .format(mountpoint, other, dm))
        else:
            result["message"] = "已挂载在 {}".format(mountpoint)
        return result

    if not resolved["present"]:
        result["state"] = MISSING
        result["message"] = ("设备未找到：磁盘 {} 不在机器上，已跳过。".format(
            result["link"] or "/dev/disk/by-id/ata-*" + str(serial)))
        return result

    # The XFS lives on the device-mapper layer, NOT on the bare disk: the bare
    # disk has no XFS superblock at a place blkid can see (mkfs put it behind
    # the mapping).  So the type can only be checked once the mapping exists.
    # When it does not, this record is simply pending: the mapping is rebuilt
    # first and the type is verified on /dev/mapper/<dm> right after.
    if not result["dm_exists"]:
        result["state"] = READY
        result["message"] = "待重建 dm 映射 {} 后挂载到 {}".format(dm, mountpoint)
        return result

    fstype = device_fstype(result["mapper"], run)
    result["fstype"] = fstype
    wanted = result["expected_fstype"]
    if fstype and fstype != wanted:
        result["state"] = MISMATCH
        result["message"] = ("映射 {} 上的文件系统是 {}，记录要求 {}，"
                             "为防止挂错已跳过。".format(dm, fstype, wanted))
        return result
    if not fstype:
        result["state"] = UNKNOWN
        result["message"] = ("无法识别映射 {} 上的文件系统类型，"
                             "无法确认是 {}，已跳过。".format(dm, wanted))
        return result

    result["state"] = READY
    result["message"] = "待挂载到 {}".format(mountpoint)
    return result


def mount_fnos(result, run=None, mounts_path=None):
    """Rebuild the dm-linear mapping when it is gone, then mount the volume.

    The mapping is not LVM, so nothing activates it at boot: it has to be
    created here from the disk that carries the serial before the mount can
    work.  Returns (ok, message) like mount_record.
    """
    run = run or _run
    dm = result.get("dm") or ""
    mapper = result.get("mapper") or ""
    mountpoint = result["mountpoint"]
    created = False
    if not result.get("dm_exists"):
        sectors = result.get("sectors") or 0
        if not sectors:
            code, output = run(["blockdev", "--getsz", result["device"]],
                               PROBE_TIMEOUT)
            try:
                sectors = int((output or "").strip().splitlines()[0])
            except (ValueError, IndexError):
                sectors = 0
        if sectors <= 0:
            return False, "读不到磁盘扇区数，未重建 dm 映射 {}。".format(dm)
        # A mapping left over from an earlier attempt would make create fail.
        if os.path.exists(mapper):
            run(["dmsetup", "remove", dm], MOUNT_TIMEOUT)
            run(["udevadm", "settle", "--timeout=5"], PROBE_TIMEOUT)
        source = result["link"] or result["device"]
        code, output = run(["dmsetup", "create", dm, "--table",
                            "0 {} linear {} 0".format(sectors, source)],
                           MOUNT_TIMEOUT)
        if code:
            return False, "重建 dm 映射 {} 失败：{}".format(
                dm, output or "dmsetup 退出码 {}".format(code))
        created = True
        run(["udevadm", "settle", "--timeout=10"], PROBE_TIMEOUT)
        if not os.path.exists(mapper):
            if created:
                run(["dmsetup", "remove", dm], MOUNT_TIMEOUT)
            return False, "dmsetup create 已返回，但 {} 不存在。".format(mapper)

        # Only now can the filesystem type be checked: it lives on the mapping,
        # not on the bare disk.  A mismatch must not leave an orphan device.
        fstype = device_fstype(mapper, run)
        result["fstype"] = fstype
        wanted = result["expected_fstype"]
        if fstype != wanted:
            run(["dmsetup", "remove", dm], MOUNT_TIMEOUT)
            return False, ("映射 {} 建好后，blkid 报告的类型是 {!r}，不是 {}，"
                           "已移除映射并跳过。".format(dm, fstype, wanted))
        result["dm_exists"] = True

    error = _prepare_mountpoint(mountpoint)
    if error:
        return False, error
    mode = result.get("mode") or FNOS_XFS
    code, output = _mount_with_retry(
        run,
        ["mount", "-t", FNOS_FSTYPES.get(mode, "xfs"),
         "-o", FNOS_MOUNT_OPTIONS.get(mode, "prjquota"),
         mapper, mountpoint],
        mountpoint)
    if code:
        return False, "挂载 {} 失败：{}".format(
            mountpoint, output or "mount 退出码 {}".format(code))
    table = mount_table(mounts_path)
    if mountpoint not in table:
        return False, "挂载命令已执行，但 {} 没有出现在挂载表里。".format(mountpoint)
    return True, "已挂载到 {}".format(mountpoint)


# ---------------------------------------------------------------------------
# Mounting
# ---------------------------------------------------------------------------

def _try_lock(path=LOCK_PATH, wait=0.0):
    """Take the shared disk-task lock and report why it was not taken.

    Returns (handle, reason): reason is "" when the lock is held, "busy" when
    another SMR operation owns it, and the OSError text when the lock file
    cannot be used at all.  A broken lock file must not stop the boot step, so
    the caller continues without the lock.

    wait gives the lock contention a budget instead of giving up on the first
    attempt.  At boot three units (alpm, identify, mapping) and this one all
    want the same lock; before the units were ordered, whichever lost the race
    silently did nothing, and a lost automount means a fnos-xfs space does not
    come back after a reboot.  The unit ordering makes the race unlikely and
    this budget covers the rest.
    """
    if not path:
        return None, ""
    try:
        handle = open(path, "a")
    except OSError as error:
        return None, str(error)
    deadline = time.monotonic() + max(0.0, float(wait or 0.0))
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle, ""
        except OSError:
            if time.monotonic() >= deadline:
                handle.close()
                return None, "busy"
            time.sleep(0.5)


def _prepare_mountpoint(mountpoint):
    """Create the mount point with 0755 when it is missing."""
    if os.path.isdir(mountpoint):
        return ""
    try:
        os.makedirs(mountpoint, mode=0o755, exist_ok=True)
        os.chmod(mountpoint, 0o755)
    except OSError as error:
        return "无法创建挂载点 {}：{}".format(mountpoint, error)
    return ""


def _drop_stale_vol00_mounts(device, keep, run, mounts_path=None):
    """同一块盘如果已经挂在 /vol00 的其他路径上，先卸掉。

    双挂载的后果不只是列表多一行：两个挂载点写同一个文件系统，写入顺序和
    配额都会失控。飞牛开机时可能先按自己习惯的名字把盘挂上，我们要么挂到
    记录里的名字、要么先把它那份卸掉，不能两份并存。

    只处理 /vol00 下面、且不是我们要用的那个路径；/vol5 这类飞牛空间不在此列。
    """
    if not device:
        return []
    table = mount_table(mounts_path)
    dropped = []
    for mountpoint, info in sorted(table.items()):
        if mountpoint == keep or not mountpoint.startswith("/vol00/"):
            continue
        source = info.get("source") if isinstance(info, dict) else ""
        if source != device:
            continue
        code, _ = run(["umount", mountpoint], MOUNT_TIMEOUT)
        if code == 0:
            dropped.append(mountpoint)
    return dropped


def _mount_with_retry(run, argv, mountpoint, attempts=3):
    """挂载，并把「挂载点目录被删掉」当成可重试的竞争。

    开机时飞牛的 triminit 也在整理 /vol00（它会清掉自己不认识的目标目录），
    和本服务的 automount 抢同一个目录。实测出现过一次：目录刚建好就被删掉，
    mount 报 `mount point does not exist`，这块盘于是没挂上，紧接着飞牛自己
    按它习惯的名字把盘挂到另一个路径，同一块盘就成了两个挂载点。

    这里把目录重建后重试，仍然失败才算真失败。
    """
    code, output = run(argv, MOUNT_TIMEOUT)
    for _ in range(attempts - 1):
        if not code:
            break
        text = (output or "")
        if "does not exist" not in text and "No such file" not in text:
            break
        error = _prepare_mountpoint(mountpoint)
        if error:
            return code, error
        code, output = run(argv, MOUNT_TIMEOUT)
    return code, output


def dedupe(var=None, mounts_path=None, run=None):
    """一块盘只留一个 /vol00 挂载点。

    开机时飞牛的 triminit 和本服务的 automount 会同时整理 /vol00：它按自己的
    命名习惯挂一份，我们按 volumes.json 记录的命名挂一份，同一块盘就成了两个
    挂载点。两个挂载点写同一个文件系统，写入顺序和配额都会失控。

    保留 volumes.json 里记录的那个路径，其余卸掉；记录里没有的，按路径排序取
    第一个。只处理 /vol00 下的裸卷，飞牛空间（/vol5 这类）不动。
    """
    run = run or _run
    table = mount_table(mounts_path)
    wanted = set()
    try:
        # load_volumes 返回 (记录, 错误说明)，不是裸 dict —— 这里踩过一次：
        # 当成 dict 用会让 wanted 永远是空集，于是保留的是飞牛随手起的那个名字，
        # 反而把记录里的挂载点卸掉。
        data, _error = load_volumes(Path(var) if var else DEFAULT_VAR)
        if isinstance(data, dict):
            for entry in data.values():
                if isinstance(entry, dict) and isinstance(entry.get("mountpoint"), str):
                    wanted.add(entry["mountpoint"])
    except (OSError, ValueError):
        pass

    groups = {}
    for mountpoint, info in table.items():
        if not mountpoint.startswith("/vol00/"):
            continue
        source = info.get("source") if isinstance(info, dict) else ""
        if not source:
            continue
        groups.setdefault(source, []).append(mountpoint)

    dropped, problems, kept = [], [], {}
    for source, mountpoints in groups.items():
        if len(mountpoints) < 2:
            continue
        recorded = [item for item in mountpoints if item in wanted]
        keep = recorded[0] if recorded else sorted(mountpoints)[0]
        kept[source] = keep
        for mountpoint in sorted(mountpoints):
            if mountpoint == keep:
                continue
            code, output = run(["umount", mountpoint], MOUNT_TIMEOUT)
            if code:
                problems.append("卸载 {} 失败：{}".format(
                    mountpoint, (output or "").strip() or code))
            else:
                dropped.append(mountpoint)
    return {"ok": not problems, "kept": kept, "dropped": dropped,
            "problems": problems,
            "message": ("卸掉了重复挂载：{}".format("、".join(dropped)) if dropped
                        else "没有重复挂载。")}


def mount_record(result, run=None, mounts_path=None):
    """Mount one evaluated record; returns (ok, message)."""
    run = run or _run
    mountpoint = result["mountpoint"]
    fstype = result["expected_fstype"]
    source = result["link"] or result["device"]
    error = _prepare_mountpoint(mountpoint)
    if error:
        return False, error
    stale = _drop_stale_vol00_mounts(result.get("device") or source, mountpoint,
                                     run, mounts_path)
    # 外置区带卷必须带模式对应的选项：XFS 要 max_open_zones（盘只允许同时
    # 打开 128 个区带，缺了它多文件并发写会报 too many open zones），
    # F2FS 要 mode=lfs。开机走的就是这条路径，不传的话重启后选项就丢了。
    options = BARE_MOUNT_OPTIONS.get(result.get("mode"), "")
    extra = ["-o", options] if options else []
    code, output = _mount_with_retry(
        run, ["mount", "-t", fstype] + extra + [source, mountpoint], mountpoint)
    if code:
        return False, "挂载 {} 失败：{}".format(
            mountpoint, output or "mount 退出码 {}".format(code))
    table = mount_table(mounts_path)
    if mountpoint not in table:
        return False, "挂载命令已执行，但 {} 没有出现在挂载表里。".format(
            mountpoint)
    if not result["link"]:
        result["device"] = source
    if stale:
        return True, "已挂载到 {}（顺带卸掉了重复挂载 {}）".format(
            mountpoint, "、".join(stale))
    return True, "已挂载到 {}".format(mountpoint)


# ---------------------------------------------------------------------------
# --apply
# ---------------------------------------------------------------------------

def apply(var, root="", wait=DEFAULT_WAIT, by_id=None, mounts_path=None,
          run=None, lock_path=LOCK_PATH, poll=POLL_SECONDS):
    """Mount every recorded bare-zoned volume; returns a summary dict.

    All errors are collected, never raised: the unit must not fail boot.  The
    caller decides the exit code from summary["failed"].
    """
    run = run or _run
    var = Path(var)
    summary = {"ok": True, "var": str(var), "root": str(root or ""),
               "wait": float(wait or 0.0), "waiting_for": [],
               "mounted": [], "already": [], "skipped": [], "failed": [],
               "results": [], "warnings": []}

    items, error = records(var)
    if error:
        summary["warnings"].append(error)

    if not items:
        # Doing nothing is only normal when nothing is mounted either.  A volume
        # under /vol00 with no record means the sidecar was lost, and the user
        # needs to be told rather than shown a quiet "nothing to do".
        orphans = _unrecorded_mounts()
        if orphans:
            summary["warnings"].append(
                "volumes.json 没有记录，但 {} 正在挂载；记录可能已丢失，"
                "可用 reconcile.py --apply 重建。".format("、".join(orphans)))
        summary["message"] = "没有需要自动挂载的外置卷。"
        return summary

    # Give another SMR task a short window to finish instead of skipping the
    # whole boot step; the CLI --wait budget covers the disks, this is only the
    # lock.  Five seconds is far longer than a healthy task's lock hold time
    # when it only has to enumerate, and short enough not to delay boot.
    lock, lock_reason = _try_lock(lock_path, wait=min(5.0, float(wait or 0) or 5.0))
    if lock_reason == "busy":
        summary["warnings"].append(
            "另一个磁盘任务正在运行，本次自动挂载跳过。")
        summary["message"] = "已跳过：磁盘任务占用中。"
        return summary
    if lock_reason:
        summary["warnings"].append(
            "无法获取磁盘任务锁，继续挂载：{}".format(lock_reason))
    try:
        pending = wait_for_devices(items, wait, poll, by_id)
        if pending:
            summary["waiting_for"] = pending
            summary["warnings"].append(
                "等待设备超时，仍未出现：{}".format("、".join(pending)))
        summary["results"] = evaluate(items, by_id, mounts_path, run)
        for result in summary["results"]:
            state = result["state"]
            if state == MOUNTED:
                result["action"] = "already"
                summary["already"].append(result["serial"])
                continue
            if state != READY:
                result["action"] = "skipped"
                summary["skipped"].append(result["serial"])
                if state != IGNORED:
                    summary["warnings"].append("{}：{}".format(
                        result["serial"], result["message"]))
                else:
                    result["message"] = "飞牛原生存储空间，不在此处理。"
                continue
            try:
                if result.get("mode") in FNOS_MODES:
                    ok, message = mount_fnos(result, run, mounts_path)
                else:
                    ok, message = mount_record(result, run, mounts_path)
            except Exception as mount_error:  # one disk must not stop the rest
                ok, message = False, "挂载时发生异常：{}".format(mount_error)
            result["message"] = message
            if ok:
                result["action"] = "mounted"
                summary["mounted"].append(result["serial"])
            else:
                result["action"] = "failed"
                summary["failed"].append(result["serial"])
                summary["warnings"].append("{}：{}".format(
                    result["serial"], message))
    finally:
        if lock is not None:
            try:
                lock.close()
            except OSError:
                pass

    summary["ok"] = not summary["failed"]
    summary["message"] = "已挂载 {} 块，本来就挂载 {} 块，跳过 {} 块，失败 {} 块。".format(
        len(summary["mounted"]), len(summary["already"]),
        len(summary["skipped"]), len(summary["failed"]))
    return summary


# ---------------------------------------------------------------------------
# --status
# ---------------------------------------------------------------------------

def service_state(unit=None, enabled_link=None):
    unit = Path(unit) if unit else UNIT
    link = (Path(enabled_link) if enabled_link else
            Path("/etc/systemd/system/multi-user.target.wants") / unit.name)
    return {"unit": unit.name, "path": str(unit),
            "installed": unit.is_file(),
            "enabled": os.path.lexists(str(link))}


def status(var, by_id=None, mounts_path=None, run=None, unit=None,
           enabled_link=None):
    """Read-only state of every record; always returns a JSON-able dict."""
    var = Path(var)
    path = var / "volumes.json"
    data, error = load_volumes(var)
    warnings = [error] if error else []
    try:
        items = records(var)[0]
        results = evaluate(items, by_id, mounts_path, run)
    except Exception as evaluate_error:
        return {"ok": False, "var": str(var), "volumes": str(path),
                "exists": path.is_file(), "records": [],
                "counts": {"total": 0, "mounted": 0, "pending": 0,
                           "skipped": 0, "invalid": 0},
                "service": service_state(unit, enabled_link),
                "warnings": warnings + ["读取卷记录失败：{}".format(
                    evaluate_error)]}
    counts = {"total": len(results), "mounted": 0, "pending": 0,
              "skipped": 0, "invalid": 0}
    for result in results:
        state = result["state"]
        if state == MOUNTED:
            counts["mounted"] += 1
        elif state == READY:
            counts["pending"] += 1
        elif state == INVALID:
            counts["invalid"] += 1
        else:
            counts["skipped"] += 1
        if state not in (MOUNTED, READY):
            warnings.append("{}：{}".format(result["serial"],
                                            result["message"]))
    return {"ok": True, "var": str(var), "volumes": str(path),
            "exists": path.is_file(), "records": results, "counts": counts,
            "service": service_state(unit, enabled_link),
            "warnings": warnings}


# ---------------------------------------------------------------------------
# systemd unit
# ---------------------------------------------------------------------------

def app_root():
    """bin/ -> app root, so ExecStart is right without extra arguments."""
    return Path(__file__).resolve().parents[1]


def _number(value):
    value = float(value or 0.0)
    return int(value) if value.is_integer() else value


def unit_text(root=None, var=None, wait=DEFAULT_WAIT):
    root = Path(root) if root else app_root()
    var = Path(var) if var else DEFAULT_VAR
    python = shutil.which("python3") or "/usr/bin/python3"
    return ("[Unit]\n"
            "Description=SMR Manager volume automount (bare zoned + fnOS XFS)\n"
            "# The disks are internal, so there is nothing to wait for on USB;\n"
            "# udev still has to finish enumerating before the serial numbers in\n"
            "# /dev/disk/by-id exist. The script also waits for them itself.\n"
            "After=local-fs.target remote-fs.target systemd-udev-settle.service\n"
            "# The other three boot units (alpm, identify, mapping) take the same\n"
            "# disk-task lock. Without ordering they start together and whoever\n"
            "# loses the race gives up, so a lost automount would leave a fnos-xfs\n"
            "# space unmounted at boot. Run after all of them, still before fnOS.\n"
            "After=smr-manager-alpm.service smr-manager-identify.service\n"
            "After=smr-manager-mapping.service\n"
            "# fnOS must find a fnos-xfs space already mounted when it starts:\n"
            "# trim_main would otherwise see a mount-table row whose dm device\n"
            "# does not exist yet and try to mount btrfs on it.\n"
            "Before=trim_main.service\n"
            "ConditionPathExists={var}/volumes.json\n"
            "\n"
            "[Service]\n"
            "Type=oneshot\n"
            "RemainAfterExit=yes\n"
            "ExecStart={python} {root}/bin/automount.py --apply --root {root} --var {var} --wait {wait}\n"
            "# A slow or missing disk must never hold up boot: the script\n"
            "# swallows every error and the whole unit gives up after 60s.\n"
            "TimeoutStartSec=60\n"
            "Nice=10\n"
            "\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n").format(
                python=python, root=root, var=var, wait=_number(wait))


def dedupe_unit_text(root=None, var=None):
    # 开机兜底：automount 之后、飞牛起完之后再查一次重复挂载。
    #
    # 为什么不能只靠 automount 的顺序：automount 有 Before=trim_main.service，
    # 正常情况下它先挂好、飞牛看到已挂载就不会再挂。但实测出现过飞牛的 triminit
    # 与它抢目录（目录被删导致我们挂载失败），飞牛随后按自己的命名又挂了一份。
    root = Path(root) if root else app_root()
    var = Path(var) if var else DEFAULT_VAR
    python = shutil.which("python3") or "/usr/bin/python3"
    parts = [
        "[Unit]\n",
        "Description=SMR Manager duplicate mount guard\n",
        "# 飞牛起来之后才有它自己那份挂载，所以排在它后面。\n",
        "After=trim_main.service smr-manager-automount.service\n",
        "ConditionPathExists={var}/volumes.json\n",
        "\n",
        "[Service]\n",
        "Type=oneshot\n",
        "RemainAfterExit=yes\n",
        "ExecStart={python} {root}/bin/automount.py --dedupe --root {root} --var {var}\n",
        "# 这一步只是清理，失败绝不能拖住开机。\n",
        "SuccessExitStatus=1\n",
        "TimeoutStartSec=30\n",
        "Nice=10\n",
        "\n",
        "[Install]\n",
        "WantedBy=multi-user.target\n",
    ]
    return "".join(parts).format(
        python=python, root=root, var=var)


def _atomic_write(path, text):
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise AutomountError("无法创建 {}：{}".format(path.parent, error))
    temporary = path.with_name(".{}.tmp".format(path.name))
    try:
        with open(str(temporary), "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(str(temporary), 0o644)
        os.replace(str(temporary), str(path))
    except OSError as error:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise AutomountError("无法写入 {}：{}".format(path, error))


def install_service(root="", var="", wait=DEFAULT_WAIT, run=None, unit=None,
                    enabled_link=None):
    """Write the unit and enable it.  Deliberately does not start it.

    Starting it here would mount the volumes during install/upgrade, which is
    not what an install should do; the next boot mounts them.
    """
    run = run or _run
    root = Path(root) if root else app_root()
    var = Path(var) if var else DEFAULT_VAR
    unit = Path(unit) if unit else UNIT
    script = root / "bin" / "automount.py"
    if not script.is_file():
        raise AutomountError("找不到 {}，无法安装自动挂载服务。".format(script))
    _atomic_write(unit, unit_text(root, var, wait))
    # 兜底单元必须一起装：没有它，飞牛在我们之后挂的那一份没人清理。
    dedupe_unit = unit.parent / DEDUPE_UNIT.name
    _atomic_write(dedupe_unit, dedupe_unit_text(root, var))
    commands = []
    for command in (["systemctl", "daemon-reload"],
                    ["systemctl", "enable", UNIT_NAME],
                    ["systemctl", "enable", DEDUPE_NAME]):
        code, output = run(command, 60)
        commands.append({"command": " ".join(command), "code": code,
                         "output": output})
    state = service_state(unit, enabled_link)
    failed = [item for item in commands if item["code"]]
    if failed:
        raise AutomountError("；".join(
            "{} -> {} {}".format(item["command"], item["code"],
                                 item["output"]) for item in failed))
    return {"unit": str(unit), "root": str(root), "var": str(var),
            "commands": commands, "installed": True,
            "enabled": state["enabled"]}


def uninstall_service(run=None, unit=None, enabled_link=None):
    """Disable and remove the unit, including a stale enable symlink."""
    run = run or _run
    dedupe_unit = (Path(unit) if unit else UNIT).parent / DEDUPE_UNIT.name
    unit = Path(unit) if unit else UNIT
    link = (Path(enabled_link) if enabled_link else
            Path("/etc/systemd/system/multi-user.target.wants") / unit.name)
    commands = []
    code, output = run(["systemctl", "disable", "--now", UNIT_NAME], 60)
    commands.append({"command": "systemctl disable --now " + UNIT_NAME,
                     "code": code, "output": output})
    removed = []
    for path in (link, unit):
        try:
            path.unlink()
            removed.append(str(path))
        except FileNotFoundError:
            pass
        except OSError as error:
            raise AutomountError("无法删除 {}：{}".format(path, error))
    code, output = run(["systemctl", "daemon-reload"], 60)
    commands.append({"command": "systemctl daemon-reload", "code": code,
                     "output": output})
    return {"unit": str(unit), "commands": commands, "removed": removed}


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="SMR 外置裸 zoned 卷开机自动挂载")
    parser.add_argument("--root", default="")
    parser.add_argument("--var", default=str(DEFAULT_VAR))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--dedupe", action="store_true")
    parser.add_argument("--install-service", action="store_true")
    parser.add_argument("--uninstall-service", action="store_true")
    parser.add_argument("--wait", type=float, default=DEFAULT_WAIT)
    parser.add_argument("--by-id", default=str(BY_ID))
    parser.add_argument("--mounts", default=str(MOUNTS))
    options = parser.parse_args(argv)
    by_id = Path(options.by_id)
    mounts_path = Path(options.mounts)

    if options.install_service:
        try:
            result = install_service(options.root, options.var, options.wait)
        except Exception as error:
            print("自动挂载服务安装失败：{}".format(error), file=sys.stderr)
            return 1
        print("已安装并启用 {}（enabled={}）".format(
            result["unit"], "是" if result["enabled"] else "否"))
        return 0

    if options.uninstall_service:
        try:
            result = uninstall_service()
        except Exception as error:
            print("自动挂载服务移除失败：{}".format(error), file=sys.stderr)
            return 1
        print("已移除 {}".format(result["unit"]))
        return 0

    if options.dedupe:
        # 开机兜底：飞牛可能在我们之后按它自己的名字再挂一份，这里清掉多余的那份。
        try:
            result = dedupe(options.var, mounts_path)
        except Exception as error:
            print("重复挂载检查失败（忽略）：{!r}".format(error), file=sys.stderr)
            return 1
        if options.status:
            print(json.dumps(result, ensure_ascii=False, default=str))
        else:
            print(result["message"])
            for problem in result["problems"]:
                print("  " + problem, file=sys.stderr)
        return 0 if result["ok"] else 1

    if options.apply:
        # Boot path: no exception may escape, the unit must not fail boot.
        try:
            summary = apply(options.var, options.root, options.wait, by_id,
                            mounts_path)
        except Exception as error:
            print("自动挂载失败（忽略，不影响开机）：{!r}".format(error),
                  file=sys.stderr)
            return 1
        print(summary["message"])
        for result in summary["results"]:
            print("  {serial} {mode} {action} {message}".format(**result))
        for warning in summary["warnings"]:
            print("  警告：{}".format(warning), file=sys.stderr)
        return 0 if not summary["failed"] else 1

    if options.status:
        try:
            data = status(options.var, by_id, mounts_path)
        except Exception as error:
            print(json.dumps({"ok": False, "records": [],
                              "error": "读取自动挂载状态失败：{}".format(error)},
                             ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        return 0

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
