"""Reattach a dm-zoned mapping to its disk after the SATA link re-enumerated.

A link failure renumbers the disk as a new /dev/sdX while the dm-zoned target
keeps pointing at the vanished device number: the mapper still exists, the LVM
volume on top still exists, and every I/O fails even though the disk and its
data are intact.  The fix is to drop the two mappings and let dmzadm recreate
the lower one from the superblock label written on the disk, which restores the
original SMR_<serial> name; LVM is rescanned and the volume remounted with the
options it was mounted with.

Safety rules, all enforced before anything is removed:
- a disk is located by serial number only (by-id link, udev data, VPD page
  0x80), never by the /dev/sdX name;
- only disks registered in <var>/native.conf are handled;
- the dm-zoned superblock label on the located disk must equal SMR_<serial>;
- every destructive step re-checks its precondition; a failure stops the flow,
  rolls back to a safe state and is recorded in the journal.
"""

import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

DEFAULT_ROOT = "/usr/local/apps/@appcenter/com-dawnings-hm-smr-helper"
DEFAULT_VAR = "/usr/local/apps/@appdata/com-dawnings-hm-smr-helper"
DEFAULT_SERVICE = "trim_file_monitor.service"
LOCK_PATH = "/run/smr-manager.lock"
DEFAULT_MOUNT_OPTIONS = ("rw,relatime,discard=async,trimacl,space_cache=v2,"
                         "subvolid=5,subvol=/")
MAGIC = b"DBZD"
SUPERBLOCK_BYTES = 4096
# struct dm_zoned_super: magic/version/gen/sb_block/nr_*/crc fill the first 48
# bytes, then dmz_label[32].  The "/* 80 */" style comments in dmz.h are end
# offsets, so the label starts at 48 (0x30), not 80.
LABEL_OFFSET = 48
LABEL_LENGTH = 32
DMZ_START_TIMEOUT = 600
SERIAL_PATTERN = re.compile(r"[A-Za-z0-9_.+-]+")
NAME_PATTERN = re.compile(r"SMR_[A-Za-z0-9_.+-]+")
DEVPATH_PATTERN = re.compile(r"[0-9]+:[0-9]+")
DISK_PATTERN = re.compile(r"sd[a-z]+")
OCTAL_PATTERN = re.compile(r"\\([0-7]{3})")

# Filesystem roots are module globals so tests can point them at a fixture tree
# instead of the live system.
SYSFS = Path("/sys")
DEV = Path("/dev")
UDEV_DATA = Path("/run/udev/data")
MOUNTS = Path("/proc/self/mounts")

LOG = sys.stdout


def emit(message):
    print(message, file=LOG, flush=True)


def run(args, timeout=120):
    """Run a command, turning a missing binary or a timeout into a result."""
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess(args, 127, "", "{} 不存在".format(args[0]))
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "{} 执行超时".format(args[0]))
    except OSError as error:
        return subprocess.CompletedProcess(args, 126, "", str(error))


def _read_text(path):
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def _tail(text, limit=1200):
    text = str(text or "").strip()
    return text if len(text) <= limit else "…" + text[-limit:]


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _detail(result):
    """Command digest kept in the journal: return code and output tails."""
    return {"returncode": result.returncode,
            "stdout": _tail(result.stdout, 600),
            "stderr": _tail(result.stderr, 900)}


def _unescape(value):
    return OCTAL_PATTERN.sub(lambda match: chr(int(match.group(1), 8)), value)


# ---------------------------------------------------------------------------
# Disk and mapping discovery (read-only)
# ---------------------------------------------------------------------------

def registrations(var):
    """Registered native disks from <var>/native.conf.

    Each line is "serial dmName vg uuid diskId".  A line whose dm name is not
    SMR_<serial> is kept but flagged invalid: it is never repaired, because the
    label check below could then no longer tell the two names apart.
    """
    path = Path(var) / "native.conf"
    text = _read_text(path)
    result = []
    for index, line in enumerate(text.splitlines(), 1):
        fields = line.split()
        if len(fields) < 5:
            continue
        serial, dm, vg, uuid, disk_id = fields[:5]
        if not SERIAL_PATTERN.fullmatch(serial) or not NAME_PATTERN.fullmatch(dm):
            continue
        result.append({"serial": serial, "dm": dm, "vg": vg, "uuid": uuid,
                       "disk_id": disk_id, "line": index,
                       "valid": dm == "SMR_" + serial})
    return result


def block_devspec(name):
    return _read_text(SYSFS / "block" / name / "dev").strip()


def block_name_at(devspec):
    """The whole-disk name a major:minor currently resolves to, or ""."""
    if not DEVPATH_PATTERN.fullmatch(devspec or ""):
        return ""
    try:
        resolved = (SYSFS / "dev/block" / devspec).resolve(strict=True)
    except OSError:
        return ""
    return resolved.name if DISK_PATTERN.fullmatch(resolved.name) else ""


def udev_serial(name):
    devspec = block_devspec(name)
    if not devspec:
        return ""
    for line in _read_text(UDEV_DATA / ("b" + devspec)).splitlines():
        if line.startswith("E:ID_SERIAL_SHORT="):
            return line.split("=", 1)[1].strip()
    return ""


def vpd_serial(name):
    try:
        blob = (SYSFS / "block" / name / "device/vpd_pg80").read_bytes()
    except OSError:
        return ""
    # The sysfs attribute carries the 4-byte VPD header before the serial.
    if len(blob) > 4 and blob[1] == 0x80:
        blob = blob[4:]
    return blob.split(b"\x00")[0].decode("ascii", "replace").strip()


def sysfs_serial(name):
    candidates = (
        udev_serial(name),
        _read_text(SYSFS / "block" / name / "device/serial").strip(),
        vpd_serial(name),
    )
    for value in candidates:
        if value and SERIAL_PATTERN.fullmatch(value):
            return value
    return ""


def disk_by_serial(serial):
    """Locate the whole disk carrying this serial, never trusting /dev/sdX.

    Returns None when the disk is absent and raises when the serial matches
    more than one device, because acting on an ambiguous answer is worse than
    doing nothing.
    """
    matches = {}
    by_id = DEV / "disk/by-id"
    if by_id.is_dir():
        for link in sorted(by_id.iterdir()):
            if not link.name.startswith("ata-") or not link.name.endswith("_" + serial):
                continue
            try:
                resolved = link.resolve(strict=True)
            except OSError:
                continue
            name = resolved.name
            if not DISK_PATTERN.fullmatch(name):
                continue
            read = sysfs_serial(name)
            if read and read != serial:
                continue
            matches.setdefault(name, {"name": name, "path": resolved, "link": link})
    if not matches:
        for block in sorted((SYSFS / "block").glob("sd*")):
            name = block.name
            if not DISK_PATTERN.fullmatch(name) or name in matches:
                continue
            if sysfs_serial(name) == serial:
                matches[name] = {"name": name, "path": DEV / name, "link": None}
    if len(matches) > 1:
        raise ValueError("按序列号 {} 找到多块硬盘（{}），已拒绝操作。".format(
            serial, "、".join(sorted(matches))))
    if not matches:
        return None
    entry = next(iter(matches.values()))
    entry["devspec"] = block_devspec(entry["name"])
    entry["zoned"] = _read_text(SYSFS / "block" / entry["name"] / "queue/zoned").strip()
    return entry


def mapping_of(name):
    """The device number a dm mapping currently points at.

    `dmsetup table` prints "<name>: <start> <length> <target> <args>"; the
    device is picked by shape rather than by field position so a target with a
    different argument order cannot be misread.
    """
    result = run(["dmsetup", "table", name], timeout=30)
    if result.returncode:
        return {"present": False, "device": "", "line": "", "error": _tail(result.stderr)}
    lines = result.stdout.strip().splitlines()
    line = lines[0].strip() if lines else ""
    device = ""
    for token in line.split():
        if DEVPATH_PATTERN.fullmatch(token):
            device = token
            break
    return {"present": True, "device": device, "line": line, "error": ""}


def device_present(devspec):
    return bool(devspec) and (SYSFS / "dev/block" / devspec).exists()


def open_count(name):
    result = run(["dmsetup", "info", "--noheadings", "-o", "open", name], timeout=30)
    if result.returncode:
        return None
    try:
        return int(result.stdout.strip().split()[0])
    except (ValueError, IndexError):
        return None


def dependents(dm_name):
    """dm devices that still sit on top of this mapping."""
    result = []
    for node in sorted((SYSFS / "block").glob("dm-*")):
        name = _read_text(node / "dm/name").strip()
        if not name or name == dm_name:
            continue
        slaves = node / "slaves"
        if not slaves.is_dir():
            continue
        try:
            if any(entry.name == dm_name for entry in slaves.iterdir()):
                result.append(name)
        except OSError:
            continue
    return sorted(result)


def lvm_device(vg):
    """The LVM mapper name for this volume group, and whether it exists.

    The app always creates a single LV named "0", so <vg>-0 is the expected
    name; the sysfs scan covers a differently named LV instead of guessing.
    """
    if not vg or not SERIAL_PATTERN.fullmatch(vg):
        return {"name": "", "present": False, "matches": []}
    candidate = vg + "-0"
    matches = []
    for node in sorted((SYSFS / "block").glob("dm-*")):
        name = _read_text(node / "dm/name").strip()
        if not name:
            continue
        if name == candidate or (name.startswith(vg + "-") and name[len(vg) + 1:].isdigit()):
            matches.append(name)
    name = sorted(set(matches))[0] if matches else candidate
    present = bool(name) and ((DEV / "mapper" / name).exists()
                              or bool(matches) or device_present(block_devspec(name)))
    return {"name": name, "present": present, "matches": sorted(set(matches))}


def mount_entries():
    entries = []
    for line in _read_text(MOUNTS).splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        source, mountpoint, fstype, options = (_unescape(field) for field in fields[:4])
        if not mountpoint.startswith("/"):
            continue
        entries.append({"source": source, "mountpoint": mountpoint,
                        "fstype": fstype, "options": options})
    return entries


def _is_mounted(mountpoint):
    return any(entry["mountpoint"] == mountpoint for entry in mount_entries())


def _same_device(source, lvm_name, vg):
    try:
        real = os.path.realpath(source)
    except OSError:
        real = source
    expected = {os.path.realpath(str(DEV / "mapper" / lvm_name))}
    if vg:
        expected.add(os.path.realpath(str(DEV / vg / "0")))
    return real in expected


def mounts_of(lvm_name, vg):
    if not lvm_name:
        return []
    return [dict(entry) for entry in mount_entries() if _same_device(entry["source"], lvm_name, vg)]


def superblock_label(device_path):
    """Read the dm-zoned label straight from the disk.

    The super block is the first 4 KiB block of the first cache (conventional)
    zone, which is offset 0 for the HGST HC620 this flow was verified on.  The
    magic is searched inside that block so a 512-byte device offset still
    works, and the label is always read at a fixed offset from the magic:
    `dd ... | od -c` on a real disk shows "DBZD" at 0 and "SMR_<serial>" at 48.
    """
    try:
        with open(device_path, "rb") as stream:
            blob = stream.read(SUPERBLOCK_BYTES)
    except OSError as error:
        return "", "无法读取 {}：{}".format(device_path, error)
    position = blob.find(MAGIC)
    if position < 0 or position + LABEL_OFFSET + LABEL_LENGTH > len(blob):
        return "", "前 {} 字节里没有 dm-zoned 超级块标识（DBZD）".format(len(blob))
    raw = blob[position + LABEL_OFFSET:position + LABEL_OFFSET + LABEL_LENGTH]
    label = raw.split(b"\x00")[0].decode("utf-8", "replace").strip()
    if not label:
        return "", "dm-zoned 超级块的标签为空"
    return label, ""


def service_state(service):
    if not shutil.which("systemctl"):
        return {"unit": service, "available": False, "active": False, "state": "unavailable"}
    result = run(["systemctl", "is-active", service], timeout=15)
    state = result.stdout.strip().splitlines()[0] if result.stdout.strip() else "unknown"
    return {"unit": service, "available": True, "active": state == "active", "state": state}


def inspect_disk(record):
    """One read-only health row for a registered disk."""
    row = {
        "serial": record["serial"], "dm": record["dm"], "vg": record["vg"],
        "uuid": record["uuid"], "valid": record["valid"],
        "device": "", "device_path": "", "device_link": "", "devspec": "",
        "zoned": "", "label": "", "label_ok": False, "label_error": "",
        "mapping_present": False, "mapping_device": "", "mapping_device_present": False,
        "mapping_owner": "", "mapping_owner_serial": "", "mapping_healthy": False,
        "lvm": "", "lvm_present": False,
        "mounts": [], "needs_repair": False, "repair_ready": False,
        "status": "", "reason": "", "error": "",
    }
    try:
        device = disk_by_serial(record["serial"])
    except ValueError as error:
        row["error"] = str(error)
        device = None
    if device:
        row.update({"device": device["name"], "device_path": str(device["path"]),
                    "device_link": str(device["link"] or ""), "devspec": device["devspec"],
                    "zoned": device["zoned"]})

    mapping = mapping_of(record["dm"])
    row["mapping_present"] = mapping["present"]
    row["mapping_device"] = mapping["device"]
    row["mapping_device_present"] = device_present(mapping["device"])
    owner = block_name_at(mapping["device"]) if row["mapping_device_present"] else ""
    row["mapping_owner"] = owner
    row["mapping_owner_serial"] = sysfs_serial(owner) if owner else ""
    row["mapping_healthy"] = bool(
        mapping["present"] and row["mapping_device_present"]
        and (row["mapping_owner_serial"] == record["serial"]
             or (owner and device and owner == device["name"])))

    lvm = lvm_device(record["vg"])
    row["lvm"] = lvm["name"]
    row["lvm_present"] = lvm["present"]
    row["mounts"] = mounts_of(lvm["name"], record["vg"])

    if device:
        label, label_error = superblock_label(device["path"])
        row["label"], row["label_error"] = label, label_error
        row["label_ok"] = label == record["dm"]
        if not row["label_ok"] and not label_error:
            # Read succeeded but the name differs: keep the reason visible.
            row["label_error"] = "标签为 {}，期望 {}".format(label or "（空）", record["dm"])
    else:
        row["label_error"] = "未找到硬盘，无法校验超级块标签"

    row["repair_ready"] = bool(
        record["valid"] and device and not row["error"]
        and device["zoned"] == "host-managed" and row["label_ok"])

    if row["error"]:
        row["status"] = "error"
        row["reason"] = row["error"]
    elif device is None:
        row["status"] = "missing-disk"
        row["needs_repair"] = not row["mapping_healthy"]
        row["reason"] = ("映射指向的底层设备 {} 已失效，但未按序列号找到这块盘。".format(
            mapping["device"] or "—") if not row["mapping_healthy"]
            else "没有按序列号找到这块盘，请检查连接。")
    elif not row["mapping_healthy"]:
        row["needs_repair"] = True
        row["status"] = "needs-repair"
        if not mapping["present"]:
            row["reason"] = "映射不存在，可在 {} 上重建。".format(device["path"])
        elif not row["mapping_device_present"]:
            row["reason"] = "底层设备 {} 已失效，可用 {} 重建。".format(
                mapping["device"] or "—", device["path"])
        else:
            row["reason"] = "底层设备 {} 已被其他设备占用，可用 {} 重建。".format(
                mapping["device"] or "—", device["path"])
    else:
        row["status"] = "ok"
        row["reason"] = "映射正常（{}）。".format(mapping["device"])
    return row


def status(var, service=DEFAULT_SERVICE):
    rows = [inspect_disk(record) for record in registrations(var)]
    service_info = service_state(service)
    needed = [row["serial"] for row in rows if row["needs_repair"]]
    if not rows:
        message = "native.conf 中没有登记硬盘。"
    elif needed:
        message = "{} 块盘需要修复：{}。".format(len(needed), "、".join(needed))
    else:
        message = "所有登记硬盘的映射都正常。"
    return {"ok": True, "operation": "status", "dry_run": True, "service": service_info,
            "disks": rows, "needs_repair": needed, "message": message}


# ---------------------------------------------------------------------------
# Journal
# ---------------------------------------------------------------------------

def _journal_path(var, serial):
    directory = Path(var) / "journal"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory / "repair-{}-{}.json".format(serial, int(time.time()))


def _journal_write(path, record):
    record["updated"] = _now()
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def _archive_failed(var, serial):
    """Move earlier failed journals aside, as force_initialize.py does.

    The daemon scans <var>/journal for unfinished records, so a repaired disk
    must not leave an old failure behind for it to keep reporting.
    """
    journal = Path(var) / "journal"
    if not journal.is_dir():
        return
    resolved = journal / "resolved"
    for path in journal.glob("repair-{}-*.json".format(serial)):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if record.get("state") == "failed":
            resolved.mkdir(mode=0o700, exist_ok=True)
            os.replace(path, resolved / path.name)


# ---------------------------------------------------------------------------
# Repair
# ---------------------------------------------------------------------------

class _Abort(Exception):
    def __init__(self, step, message):
        self.step = step
        super().__init__(message)


def _step(name, title, status, detail="", error="", command=None, result=None):
    step = {"name": name, "title": title, "status": status, "detail": detail,
            "updated": _now()}
    if error:
        step["error"] = _tail(error)
    if command:
        step["command"] = [str(part) for part in command]
    if result is not None:
        step["result"] = _detail(result)
    return step


def _unmount_order(entries):
    return sorted(entries, key=lambda entry: (entry["mountpoint"].count("/"),
                                              len(entry["mountpoint"])), reverse=True)


def _mount_order(entries):
    return sorted(entries, key=lambda entry: (entry["mountpoint"].count("/"),
                                              len(entry["mountpoint"])))


def _remount_options(options):
    tokens = [token for token in str(options or "").split(",") if token and token != "ro"]
    if not tokens:
        return DEFAULT_MOUNT_OPTIONS
    if "rw" not in tokens:
        tokens.insert(0, "rw")
    return ",".join(tokens)


def _mount_plan(ctx):
    lvm = ctx["lvm"]
    source = str(DEV / "mapper" / lvm) if lvm else ""
    plan = []
    for entry in _mount_order(ctx["mounts"]):
        fstype = entry["fstype"] or "btrfs"
        options = _remount_options(entry["options"])
        plan.append({"mountpoint": entry["mountpoint"], "fstype": fstype,
                     "source": source, "options": options,
                     "command": ["mount", "-t", fstype, "-o", options,
                                 source, entry["mountpoint"]]})
    return plan


def _build_plan(ctx, root, service):
    dmzadm = str(Path(root) / "compat" / "dmzadm")
    unmount_commands = [["umount", "--", entry["mountpoint"]]
                        for entry in _unmount_order(ctx["mounts"])]
    activate_commands = []
    if ctx["vg"]:
        activate_commands = [["pvscan", "--cache"], ["vgchange", "-ay", ctx["vg"]]]
    return [
        {"name": "stop-service", "title": "停止 {}".format(service),
         "commands": [["systemctl", "stop", service]],
         "skip": not ctx["service_active"]},
        {"name": "unmount", "title": "卸载卷的挂载点",
         "commands": unmount_commands, "skip": not ctx["mounts"]},
        {"name": "remove-lvm", "title": "删除上层 LVM 设备 {}".format(ctx["lvm"] or "（无）"),
         "commands": [["dmsetup", "remove", ctx["lvm"]]] if ctx["lvm"] else [],
         "skip": not ctx["lvm"] or not ctx["lvm_present"]},
        {"name": "remove-dmz", "title": "删除下层 dm-zoned 映射 {}".format(ctx["dm"]),
         "commands": [["dmsetup", "remove", ctx["dm"]]],
         "skip": not ctx["mapping_present"]},
        {"name": "start-mapping", "title": "按序列号重建 dm-zoned 映射",
         "commands": [[dmzadm, "--start", ctx["target"]]], "skip": False},
        {"name": "activate-vg", "title": "重新扫描并激活 LVM 卷组",
         "commands": activate_commands, "skip": not ctx["vg"]},
        {"name": "mount", "title": "按原挂载参数重新挂载",
         "commands": [item["command"] for item in ctx["mount_plan"]],
         "skip": not ctx["mount_plan"]},
        {"name": "start-service", "title": "恢复 {}".format(service),
         "commands": [["systemctl", "start", service]],
         "skip": not ctx["service_active"]},
    ]


def _exec_stop_service(ctx, root, service):
    if not ctx["service_active"]:
        return {"status": "skipped", "detail": "{} 当前未运行，无需停止".format(service)}
    result = run(["systemctl", "stop", service], timeout=180)
    if result.returncode:
        return {"status": "failed", "detail": "停止 {} 失败".format(service),
                "error": _tail(result.stderr or result.stdout), "result": result}
    ctx["service_stopped"] = True
    return {"status": "ok", "detail": "已停止 {}".format(service), "result": result}


def _exec_unmount(ctx, root, service):
    if not ctx["mounts"]:
        return {"status": "skipped", "detail": "没有记录到挂载点（卷本来就未挂载）"}
    done = []
    for entry in _unmount_order(ctx["mounts"]):
        mountpoint = entry["mountpoint"]
        if not _is_mounted(mountpoint):
            done.append("{} 已卸载".format(mountpoint))
            continue
        result = run(["umount", "--", mountpoint], timeout=180)
        lazy = False
        if result.returncode:
            result = run(["umount", "--lazy", "--", mountpoint], timeout=180)
            lazy = True
            if result.returncode:
                return {"status": "failed", "detail": "卸载 {} 失败".format(mountpoint),
                        "error": _tail(result.stderr or result.stdout), "result": result}
        ctx["unmounted"].append(entry)
        done.append("{}（{}）".format(mountpoint, "lazy" if lazy else "正常"))
    return {"status": "ok", "detail": "、".join(done)}


def _exec_remove_lvm(ctx, root, service):
    name = ctx["lvm"]
    if not name:
        return {"status": "skipped", "detail": "没有上层 LVM 设备"}
    if not ctx["lvm_present"]:
        return {"status": "skipped", "detail": "{} 本来就不存在".format(name)}
    openers = open_count(name)
    if openers is None:
        return {"status": "failed", "detail": "无法确认 {} 的打开者数量，未删除".format(name),
                "error": "dmsetup info 读取失败"}
    if openers:
        return {"status": "failed", "detail": "{} 仍有 {} 个打开者，未删除".format(name, openers),
                "error": "设备忙"}
    result = run(["dmsetup", "remove", name], timeout=120)
    if result.returncode:
        return {"status": "failed", "detail": "删除 {} 失败".format(name),
                "error": _tail(result.stderr or result.stdout), "result": result}
    if mapping_of(name)["present"]:
        return {"status": "failed", "detail": "删除后 {} 仍然存在".format(name),
                "error": "dmsetup remove 未生效"}
    ctx["lvm_removed"] = True
    return {"status": "ok", "detail": "已删除 {}".format(name), "result": result}


def _exec_remove_dmz(ctx, root, service):
    name = ctx["dm"]
    if not ctx["mapping_present"]:
        return {"status": "skipped", "detail": "映射本来就不存在，将直接重建"}
    above = dependents(name)
    if above:
        return {"status": "failed",
                "detail": "仍有上层设备依赖 {}：{}".format(name, "、".join(above)),
                "error": "请先解除上层映射"}
    openers = open_count(name)
    if openers is None:
        return {"status": "failed", "detail": "无法确认 {} 的打开者数量，未删除".format(name),
                "error": "dmsetup info 读取失败"}
    if openers:
        return {"status": "failed", "detail": "{} 仍有 {} 个打开者，未删除".format(name, openers),
                "error": "设备忙"}
    result = run(["dmsetup", "remove", name], timeout=120)
    if result.returncode:
        return {"status": "failed", "detail": "删除 {} 失败".format(name),
                "error": _tail(result.stderr or result.stdout), "result": result}
    if mapping_of(name)["present"]:
        return {"status": "failed", "detail": "删除后 {} 仍然存在".format(name),
                "error": "dmsetup remove 未生效"}
    ctx["mapping_removed"] = True
    return {"status": "ok", "detail": "已删除 {}".format(name), "result": result}


def _exec_start_mapping(ctx, root, service):
    # Re-locate the disk right before recreating the mapping: a link flap
    # between validation and this step would otherwise recreate the mapping on
    # whatever device inherited the name.
    try:
        device = disk_by_serial(ctx["serial"])
    except ValueError as error:
        return {"status": "failed", "detail": "无法重新确认硬盘", "error": str(error)}
    if not device:
        return {"status": "failed", "detail": "修复过程中这块盘不见了，已停止",
                "error": "未按序列号找到硬盘"}
    if device["name"] != ctx["device"]["name"] or device["devspec"] != ctx["devspec"]:
        return {"status": "failed",
                "detail": "设备在修复过程中发生变化（{} {} → {} {}）".format(
                    ctx["device"]["name"], ctx["devspec"],
                    device["name"], device["devspec"]),
                "error": "设备号已变化，请重新执行"}
    label, label_error = superblock_label(device["path"])
    if label != ctx["dm"]:
        return {"status": "failed",
                "detail": "重建前的标签校验未通过，未改动映射",
                "error": label_error or "标签为 {}，期望 {}".format(label or "（空）", ctx["dm"])}
    target = str(device["link"] or device["path"])
    result = run([str(Path(root) / "compat" / "dmzadm"), "--start", target],
                 timeout=DMZ_START_TIMEOUT)
    if result.returncode:
        return {"status": "failed", "detail": "dmzadm --start 失败",
                "error": _tail(result.stderr or result.stdout), "result": result}
    deadline = time.monotonic() + 20
    while True:
        mapping = mapping_of(ctx["dm"])
        if mapping["present"] and mapping["device"] == device["devspec"]:
            break
        if time.monotonic() >= deadline:
            return {"status": "failed",
                    "detail": "映射已启动，但没有切换到新盘的设备号 ({})".format(device["devspec"]),
                    "error": mapping["error"] or "设备号为 {}".format(mapping["device"] or "—")}
        time.sleep(0.5)
    ctx["mapping_started"] = True
    ctx["mapping_present"] = True
    ctx["mapping_device"] = device["devspec"]
    return {"status": "ok", "detail": "已用 {} 重建 {}".format(target, ctx["dm"]),
            "result": result}


def _exec_activate_vg(ctx, root, service):
    if not ctx["vg"]:
        return {"status": "skipped", "detail": "没有 LVM 卷组"}
    mapping = mapping_of(ctx["dm"])
    if not mapping["present"]:
        return {"status": "failed", "detail": "映射不存在，无法激活卷组",
                "error": ctx["dm"] + " 未启动"}
    if mapping["device"] != ctx["devspec"]:
        return {"status": "failed",
                "detail": "映射仍指向旧设备 {}".format(mapping["device"] or "—"),
                "error": "底层设备号未切换，拒绝激活卷组"}
    notes = []
    scanned = run(["pvscan", "--cache"], timeout=180)
    if scanned.returncode:
        notes.append("pvscan 返回 {}：{}".format(
            scanned.returncode, _tail(scanned.stderr or scanned.stdout, 300)))
    activated = run(["vgchange", "-ay", ctx["vg"]], timeout=300)
    if activated.returncode:
        return {"status": "failed", "detail": "激活卷组 {} 失败".format(ctx["vg"]),
                "error": _tail(activated.stderr or activated.stdout), "result": activated}
    deadline = time.monotonic() + 20
    name = ""
    while True:
        lvm = lvm_device(ctx["vg"])
        if lvm["present"]:
            name = lvm["name"]
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    if not name:
        return {"status": "failed",
                "detail": "卷组已激活，但等不到 /dev/mapper/{}".format(ctx["lvm"]),
                "error": "LVM 设备未出现"}
    ctx["lvm"] = name
    ctx["lvm_present"] = True
    run(["udevadm", "settle", "--timeout=10"], timeout=20)
    detail = "已激活 {}".format(name)
    if notes:
        detail += "；" + "；".join(notes)
    return {"status": "ok", "detail": detail, "result": activated}


def _exec_mount(ctx, root, service):
    if not ctx["mount_plan"]:
        return {"status": "skipped",
                "detail": "没有记录到挂载点；卷将在飞牛存储空间管理中重新挂载"}
    done = []
    for item in ctx["mount_plan"]:
        mountpoint = item["mountpoint"]
        if _is_mounted(mountpoint):
            done.append("{} 已挂载".format(mountpoint))
            continue
        if not (DEV / "mapper" / ctx["lvm"]).exists():
            return {"status": "failed",
                    "detail": "挂载源 /dev/mapper/{} 不存在".format(ctx["lvm"]),
                    "error": "卷设备缺失"}
        directory = Path(mountpoint)
        if not directory.is_dir():
            try:
                directory.mkdir(mode=0o755, parents=True, exist_ok=True)
            except OSError as error:
                return {"status": "failed", "detail": "无法创建挂载点 {}".format(mountpoint),
                        "error": str(error)}
        result = run(item["command"], timeout=300)
        if result.returncode:
            return {"status": "failed", "detail": "挂载 {} 失败".format(mountpoint),
                    "error": _tail(result.stderr or result.stdout), "result": result}
        if not _is_mounted(mountpoint):
            return {"status": "failed",
                    "detail": "挂载命令已执行，但 {} 未出现在挂载表".format(mountpoint),
                    "error": "挂载未生效"}
        done.append(mountpoint)
    return {"status": "ok", "detail": "已挂载 " + "、".join(done)}


def _exec_start_service(ctx, root, service):
    if not ctx["service_active"]:
        return {"status": "skipped", "detail": "{} 原本未运行，不启动".format(service)}
    result = run(["systemctl", "start", service], timeout=180)
    if result.returncode:
        return {"status": "failed", "detail": "启动 {} 失败".format(service),
                "error": _tail(result.stderr or result.stdout), "result": result}
    deadline = time.monotonic() + 20
    while True:
        state = service_state(service)
        if state["active"]:
            return {"status": "ok", "detail": "已恢复运行", "result": result}
        if time.monotonic() >= deadline:
            return {"status": "failed", "detail": "{} 未能恢复运行".format(service),
                    "error": "systemctl is-active 返回 {}".format(state["state"])}
        time.sleep(0.5)


EXECUTORS = {
    "stop-service": _exec_stop_service,
    "unmount": _exec_unmount,
    "remove-lvm": _exec_remove_lvm,
    "remove-dmz": _exec_remove_dmz,
    "start-mapping": _exec_start_mapping,
    "activate-vg": _exec_activate_vg,
    "mount": _exec_mount,
    "start-service": _exec_start_service,
}


def _rollback(ctx, journal, path, service):
    """Bring the volume back to a safe state without deleting anything."""
    steps = []
    dmzadm = str(Path(ctx["root"]) / "compat" / "dmzadm")

    def record(action, result, note=""):
        steps.append({"action": action, "returncode": result.returncode,
                      "detail": note or _tail(result.stderr or result.stdout)})
        journal["rollback"] = steps
        _journal_write(path, journal)

    if ctx["device"] and not mapping_of(ctx["dm"])["present"]:
        target = str(ctx["device"].get("link") or ctx["device"]["path"])
        record("dmzadm --start " + target, run([dmzadm, "--start", target],
                                               timeout=DMZ_START_TIMEOUT),
               "重新建立下层映射")
    if ctx["vg"]:
        record("vgchange -ay " + ctx["vg"],
               run(["vgchange", "-ay", ctx["vg"]], timeout=300), "重新激活卷组")
    for item in ctx["mount_plan"]:
        if _is_mounted(item["mountpoint"]):
            continue
        record("mount " + item["mountpoint"], run(item["command"], timeout=300), "重新挂载")
    if ctx["service_active"]:
        record("systemctl start " + service, run(["systemctl", "start", service],
                                                timeout=180), "恢复服务")
    return steps


def _repair_locked(var, root, serial, apply, service):
    records = [record for record in registrations(var) if record["serial"] == serial]
    if not records:
        raise ValueError("序列号 {} 不在 native.conf 登记中，未做任何修改。".format(serial))
    if len(records) > 1:
        raise ValueError("native.conf 中序列号 {} 重复登记，未做任何修改。".format(serial))
    record = records[0]
    if not record["valid"]:
        raise ValueError("登记中的映射名 {} 与序列号不匹配，已拒绝操作。".format(record["dm"]))

    row = inspect_disk(record)
    if row["error"]:
        raise ValueError(row["error"] + "；未做任何修改。")
    if not row["needs_repair"]:
        return {"ok": True, "operation": "repair", "serial": serial, "repaired": False,
                "apply": bool(apply), "message": "映射正常，无需修复。", "disk": row}

    device = disk_by_serial(serial)
    if not device:
        raise ValueError("未按序列号找到 {} 这块盘，请检查连接或供电；未做任何修改。".format(serial))
    if device["zoned"] != "host-managed":
        raise ValueError("按序列号找到的设备 {} 不是主机管理型 SMR 盘（zoned={}），"
                         "已拒绝操作。".format(device["path"], device["zoned"] or "unknown"))
    label, label_error = superblock_label(device["path"])
    if label != record["dm"]:
        raise ValueError(
            "超级块标签校验失败：{}；期望 {}，读到 {}。已拒绝操作，未做任何修改。".format(
                label_error or "标签不一致", record["dm"], label or "（空）"))
    disk_mounts = [entry for entry in mount_entries()
                   if os.path.realpath(entry["source"]) == os.path.realpath(str(device["path"]))]
    if disk_mounts:
        raise ValueError("这块盘本身仍有挂载点（{}），未做任何修改。".format(
            "、".join(entry["mountpoint"] for entry in disk_mounts)))

    lvm = lvm_device(record["vg"])
    ctx = {
        "serial": serial, "dm": record["dm"], "vg": record["vg"],
        "mapping_present": row["mapping_present"],
        "mapping_device": row["mapping_device"],
        "lvm": lvm["name"], "lvm_present": lvm["present"],
        "device": device, "devspec": device["devspec"],
        "target": str(device["link"] or device["path"]),
        "mounts": row["mounts"], "service_active": service_state(service)["active"],
        "unmounted": [], "service_stopped": False,
        "mapping_removed": False, "lvm_removed": False, "mapping_started": False,
        "root": str(root),
    }
    ctx["mount_plan"] = _mount_plan(ctx)
    plan = _build_plan(ctx, root, service)

    stamp = int(time.time())
    if not apply:
        # A dry run changes nothing, so it writes no journal: the fnOS backend
        # scans <var>/journal for unfinished records and would report a
        # planned-but-never-run repair forever.
        emit("演练完成，未做任何修改。")
        return {"ok": True, "operation": "repair", "serial": serial, "repaired": False,
                "apply": False, "dry_run": True, "journal": "",
                "message": "演练：将按上面的步骤重建映射，未执行任何改动。",
                "plan": plan, "disk": row}

    path = _journal_path(var, serial)
    journal = {
        "id": "repair-{}-{}-0".format(serial, stamp),
        "operation": "repair", "serial": serial,
        "state": "running", "step": 0, "detail": "开始修复",
        "dry_run": False, "root": str(root), "var": str(var), "service": service,
        "started": _now(),
        "disk_before": {"device": device["name"], "devspec": device["devspec"],
                        "path": str(device["path"]), "label": label},
        "mapping_before": {"present": row["mapping_present"], "device": row["mapping_device"]},
        "lvm": {"name": ctx["lvm"], "present": ctx["lvm_present"], "vg": record["vg"]},
        "mounts": row["mounts"], "plan": plan, "steps": [], "rollback": [], "error": "",
        "journal": str(path),
    }
    _journal_write(path, journal)

    emit("开始修复 {}（日志 {}）".format(serial, path))
    try:
        for index, step in enumerate(plan, 1):
            title = step["title"]
            if step.get("skip"):
                journal["steps"].append(_step(step["name"], title, "skipped", "当前无需执行"))
                journal["step"] = index
                journal["detail"] = title + "（当前无需执行）"
                _journal_write(path, journal)
                emit("[{}/{}] {} … 跳过".format(index, len(plan), title))
                continue
            emit("[{}/{}] {} …".format(index, len(plan), title))
            try:
                outcome = EXECUTORS[step["name"]](ctx, root, service)
            except (OSError, ValueError, RuntimeError) as error:
                outcome = {"status": "failed", "detail": title + " 执行失败", "error": str(error)}
            journal["steps"].append(_step(
                step["name"], title, outcome["status"], outcome.get("detail", ""),
                outcome.get("error", ""),
                command=(step["commands"][0] if step["commands"] else None),
                result=outcome.get("result")))
            journal["step"] = index
            journal["detail"] = "{}：{}".format(title, outcome.get("detail") or outcome["status"])
            _journal_write(path, journal)
            emit("      {} {}".format(outcome["status"], outcome.get("detail", "")))
            if outcome["status"] == "failed":
                detail = outcome.get("detail") or "失败"
                error = outcome.get("error") or ""
                raise _Abort(step["name"], detail + ("（{}）".format(error) if error else ""))
    except _Abort as abort:
        journal["state"] = "failed"
        journal["detail"] = "步骤 {} 失败".format(abort.step)
        journal["error"] = "{}：{}".format(abort.step, abort)
        _journal_write(path, journal)
        emit("步骤 {} 失败：{}".format(abort.step, abort))
        emit("开始回滚到安全状态…")
        _rollback(ctx, journal, path, service)
        raise ValueError("修复在步骤「{}」失败：{}；已回滚，详见 {}".format(
            abort.step, abort, path))
    except (OSError, RuntimeError, ValueError) as error:
        journal["state"] = "failed"
        journal["detail"] = "修复中断"
        journal["error"] = str(error)
        _journal_write(path, journal)
        _rollback(ctx, journal, path, service)
        raise ValueError("修复失败：{}；已回滚，详见 {}".format(error, path))

    journal["state"] = "done"
    journal["step"] = len(plan)
    journal["detail"] = "修复完成"
    journal["disk_after"] = inspect_disk(record)
    _journal_write(path, journal)
    _archive_failed(var, serial)
    after = journal["disk_after"]
    verified = not after["needs_repair"]
    message = "已重新建立 {} 的映射".format(serial)
    message += "并恢复卷。" if ctx["mount_plan"] else "；卷未挂载，请在飞牛存储空间管理中挂载。"
    if not verified:
        message += "但自检仍显示需要修复，请查看日志。"
    emit(message)
    return {"ok": verified, "operation": "repair", "serial": serial, "repaired": True,
            "apply": True, "verified": verified, "journal": str(path),
            "message": message, "disk": after, "steps": journal["steps"],
            "rollback": journal["rollback"]}


@contextlib.contextmanager
def _guard():
    try:
        handle = open(LOCK_PATH, "a")
    except OSError as error:
        raise ValueError("无法打开运行锁 {}：{}".format(LOCK_PATH, error))
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("有磁盘任务正在运行，请稍后再试。")
        yield
    finally:
        handle.close()


def repair(var, root, serial, apply=False, service=DEFAULT_SERVICE):
    if not isinstance(serial, str) or not SERIAL_PATTERN.fullmatch(serial):
        raise ValueError("硬盘序列号无效。")
    with _guard():
        return _repair_locked(var, root, serial, bool(apply), service)


def repair_all(var, root, apply=False, service=DEFAULT_SERVICE):
    with _guard():
        rows = [inspect_disk(record) for record in registrations(var)]
        targets = [row["serial"] for row in rows if row["needs_repair"]]
        if not targets:
            return {"ok": True, "operation": "repair-all", "apply": bool(apply),
                    "results": [], "message": "没有需要修复的硬盘。", "disks": rows}
        results = []
        for serial in targets:
            try:
                results.append(_repair_locked(var, root, serial, bool(apply), service))
            except ValueError as error:
                results.append({"ok": False, "operation": "repair", "serial": serial,
                                "error": str(error)})
        ok = all(item.get("ok") for item in results)
        repaired = [item["serial"] for item in results if item.get("repaired")]
        failed = [item["serial"] for item in results if not item.get("ok")]
        if failed:
            message = "{} 成功，{} 失败：{}。".format(
                len(repaired), len(failed), "、".join(failed))
        elif apply:
            message = "已修复 {} 块盘：{}。".format(len(repaired), "、".join(repaired))
        else:
            message = "演练：{} 块盘需要修复：{}。".format(len(targets), "、".join(targets))
        return {"ok": ok, "operation": "repair-all", "apply": bool(apply),
                "results": results, "message": message}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_status(result):
    print("映射修复状态")
    service = result.get("service") or {}
    print("  {}：{}".format(service.get("unit", "服务"),
                           "运行中" if service.get("active") else
                           ("未运行" if service.get("available") else "无法检查")))
    rows = result.get("disks", [])
    if not rows:
        print("  native.conf 中没有登记硬盘。")
        return
    print("  {:<14} {:<18} {:<14} {:<10} {}".format(
        "序列号", "映射", "底层设备", "状态", "说明"))
    labels = {"ok": "正常", "needs-repair": "需要修复",
              "missing-disk": "未找到硬盘", "error": "检查失败"}
    for row in rows:
        devspec = row.get("mapping_device") or "—"
        if row.get("mapping_device") and not row.get("mapping_device_present"):
            devspec += "（失效）"
        print("  {:<14} {:<18} {:<14} {:<10} {}".format(
            row.get("serial", ""), row.get("dm", ""), devspec,
            labels.get(row.get("status"), row.get("status", "")), row.get("reason", "")))
    print("  " + result.get("message", ""))


def _print_repair(result):
    if result.get("dry_run"):
        print(result.get("message", ""))
        for step in result.get("plan", []):
            print("  • " + step["title"])
            for command in step.get("commands", []):
                print("      " + " ".join(command))
    else:
        print(result.get("message", ""))
    journal = result.get("journal")
    if journal:
        print("  日志：" + str(journal))


def main(argv=None):
    parser = argparse.ArgumentParser(description="按序列号重建失效的 dm-zoned 映射")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--status", action="store_true",
                         help="只读：列出每块盘的映射健康状态")
    actions.add_argument("--repair", metavar="SERIAL", help="修复指定序列号的盘")
    actions.add_argument("--repair-all", action="store_true", help="修复所有需要修复的盘")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true",
                       help="只打印将要执行的步骤，不实际执行（默认行为）")
    modes.add_argument("--apply", action="store_true", help="真正执行")
    parser.add_argument("--root", default=DEFAULT_ROOT,
                        help="应用安装目录（含 compat/dmzadm）")
    parser.add_argument("--var", default=DEFAULT_VAR,
                        help="状态目录（含 native.conf 与 journal）")
    parser.add_argument("--service", default=DEFAULT_SERVICE,
                        help="持有卷挂载的飞牛服务名")
    parser.add_argument("--sysfs", default="/sys", help="sysfs 根目录（测试时可指向夹具）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 供网关使用")
    options = parser.parse_args(argv)

    global SYSFS, LOG
    SYSFS = Path(options.sysfs)
    if options.json:
        LOG = sys.stderr

    apply = bool(options.apply) and not options.dry_run
    try:
        if options.repair:
            result = repair(options.var, options.root, options.repair, apply,
                            options.service)
        elif options.repair_all:
            result = repair_all(options.var, options.root, apply, options.service)
        else:
            result = status(options.var, options.service)
    except (ValueError, OSError, RuntimeError) as error:
        emit(str(error))
        if options.json:
            print(json.dumps({"ok": False, "error": str(error)},
                             ensure_ascii=False, indent=2))
        return 1

    if options.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif result.get("operation") == "status":
        _print_status(result)
    else:
        _print_repair(result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
