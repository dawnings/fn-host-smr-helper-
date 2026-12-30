#!/usr/bin/env python3
import argparse
import fcntl
import json
import os
from pathlib import Path
from force_initialize import DM_BTRFS, _mapper, ALIASES, mount_external, VOL00
import re
import shutil
import subprocess
import sys
import time

BY_ID = Path("/dev/disk/by-id")
MOUNTS = Path("/proc/self/mounts")
PLAIN_TYPES = ("ext4", "xfs", "btrfs", "f2fs")
MOUNT_TYPES = {**{fs: fs for fs in PLAIN_TYPES}, "xfs-zoned": "xfs", "btrfs-zoned": "btrfs", "zonefs": "zonefs",
              "f2fs-zoned": "f2fs", DM_BTRFS: "btrfs"}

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


    if mode not in MOUNT_TYPES:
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
    if mode == DM_BTRFS and resolved["present"]:
        dm = entry.get("dm", "")
        if not dm or dm != "SMR_" + str(serial):
            result.update(state=INVALID, message="缺少对应的 dm-zoned 卷记录。")
            return result
        result["dm"] = dm
        mapper = _mapper(dm)
        result["mapping_active"] = mapper.exists()
        if not result["mapping_active"]:
            result.update(state=READY, message="挂载时将恢复 dm-zoned 映射。", device_exists=True)
            return result
        resolved["device"] = os.path.realpath(mapper)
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


def pending_zac(sysfs=Path("/sys")):
    """Read libata classification without resetting ports or issuing disk commands."""
    classes = Path(sysfs) / "class"
    mapped = set()
    for block in (classes / "block").glob("sd*"):
        try:
            path = block.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        port = next((p[3:] for p in path.parts if re.fullmatch(r"ata[0-9]+", p)), None)
        address = next((p for p in path.parts if re.fullmatch(r"[0-9]+:[0-9]+:[0-9]+:[0-9]+", p)), None)
        if port and address:
            _, channel, target, _ = address.split(":")
            mapped.add((port, channel, target))

    pending = []
    for dev in sorted((classes / "ata_device").glob("dev*")):
        match = re.fullmatch(r"dev([0-9]+)\.([0-9]+)(?:\.(0))?", dev.name)
        if not match:
            continue
        port, number, pmp_target = match.groups()
        # Direct devices use the SCSI target ID, port multipliers the channel.
        key = (port, number, "0") if pmp_target else (port, "0", number)
        if key in mapped:
            continue
        try:
            if (dev / "class").read_text().strip().lower() == "zac":
                pending.append({"port": "ata" + port, "device": dev.name})
        except OSError:
            continue
    return pending


def restore_on_start(var, stopping, sysfs=Path("/sys")):
    """One scan per application start. Never reset SATA ports or format disks."""
    for item in pending_zac(sysfs):
        print("检测到 ZAC 设备，尚无块设备", item["port"], item["device"], flush=True)
    code, output = _run(["lsblk", "-J", "-d", "-o", "NAME,TYPE,SERIAL,ZONED"], 15)
    if code:
        print("启动扫描失败：", output, flush=True)
        return
    disks = [disk for disk in json.loads(output)["blockdevices"]
             if disk.get("type") == "disk" and disk.get("zoned") == "host-managed"]
    print("启动扫描发现 {} 块 HM-SMR 硬盘".format(len(disks)), flush=True)
    entries, error = load_volumes(var)
    if error:
        print(error, flush=True)
    for disk in json.loads(output)["blockdevices"]:
        if disk.get("type") != "disk":
            continue
        if stopping():
            return
        serial = (disk.get("serial") or "").strip()
        if not serial or serial not in entries:
            continue
        try:
            ordinary = entries[serial].get("mode") in PLAIN_TYPES
            if ordinary != (disk.get("zoned") in ("none", "host-aware")):
                continue
            row = inspect(entries[serial], serial)
            target = row["mountpoint"]
            if row["state"] != READY or Path(target).parent != VOL00 or target in mount_table():
                continue
            result = mount_external(var, serial)
            print(serial, result["message"], flush=True)
        except Exception as error:
            print("启动挂载失败", serial, error, flush=True)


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
            "warnings": warnings}
