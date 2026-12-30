"""Whole-disk external volumes. Never pass zoned options to a regular disk."""
import fcntl
import json
from pathlib import Path
import re

import force_initialize as fmt

LABELS = {"ext4": "EXT4", "xfs": "XFS", "btrfs": "Btrfs", "f2fs": "F2FS"}
DESCRIPTIONS = {"ext4": "通用文件存储", "xfs": "大文件和媒体库",
                "btrfs": "写时复制与数据校验", "f2fs": "面向闪存设备"}
SYS_BLOCK = Path("/sys/class/block")
COLUMNS = "NAME,KNAME,TYPE,SIZE,RO,MODEL,SERIAL,ZONED,FSTYPE,MOUNTPOINTS,PTTYPE,UUID"


def options():
    return [{"id": fs, "label": label, "desc": DESCRIPTIONS[fs],
             "available": bool(fmt._find_tool("mkfs." + fs)),
             "reason": "缺少 mkfs." + fs + "，请在设置中检查环境。"}
            for fs, label in LABELS.items()]


def lock_path(var):
    return getattr(fmt, "LOCK_PATH", Path(var) / "smr-manager.lock")


def inventory(include_hm=False):
    report = json.loads(fmt.run(["lsblk", "-J", "-b", "-o", COLUMNS], timeout=15).stdout)
    disks = []
    mappings = {}
    owners = {}
    btrfs_members = {}
    for physical in report["blockdevices"]:
        if physical["type"] == "disk":
            for node in fmt._walk([physical]):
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
        descendants = list(fmt._walk(disk.get("children") or []))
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


def initialize(var, root, serial, device_name, model, mode, confirm, mount_name=None, confirmed_mounts=None):
    if mode not in LABELS or not serial or serial != confirm:
        raise ValueError("请核对文件系统与完整序列号。")
    with open(lock_path(var), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        report = inventory()
        selected = next((d for d in report["ordinary"]
                         if d["name"] == device_name and d["serial"] == serial), None)
        if not selected or selected.get("rowKey"):
            raise ValueError(selected["blocked"] if selected else "硬盘已变化，请刷新。")
        device = selected["id"]
        tool = fmt._find_tool("mkfs." + mode)
        if not tool:
            raise ValueError("缺少 mkfs." + mode)
        if "/" in serial or serial in (".", ".."):
            raise ValueError("当前序列号无法用作挂载目录名。")
        if selected["mounts"] != ([] if confirmed_mounts is None else confirmed_mounts):
            raise ValueError("挂载点已变化，请刷新后重新确认。")
        # Let umount and the filesystem tools report actual operating-system errors.
        for point in sorted(selected["mounts"], key=lambda m: (m != "/", -len(m))):
            fmt.run(["umount", "--", point])
        for entry in report["mappings"].get(device_name, []):
            target = _mapping_target(device_name, serial, entry)
            fmt.run(["dmsetup", "remove", target])
            fmt.run(["udevadm", "settle", "--timeout=10"], check=False)
        if selected["pttype"]:
            fmt.run(["wipefs", "--all", "--", device])
            fmt.run(["udevadm", "settle", "--timeout=10"], check=False)
        fmt.run([tool, "-F" if mode == "ext4" else "-f", device], timeout=1800)
        fmt.run(["udevadm", "settle", "--timeout=10"], check=False)
        uuid = fmt._read_uuid(device, mode)
        record = {"serial": serial, "mode": mode, "uuid": uuid,
                  "id": "/dev/disk/by-uuid/" + uuid}
        target = fmt._mount_external(record, selected["model"], serial, mount_name)
        fmt._save_volume(var, record, target)
        return {"serial": serial, "mode": mode, "mountpoint": str(target),
                "message": "已格式化为 {} 并挂载到 {}。".format(LABELS[mode], target)}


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
        fmt.run(["dmsetup", "remove", target])
        return {"message": "已删除当前映射，未清除磁盘数据和卷记录。"}


def _mapping_target(name, serial, entry):
    path = SYS_BLOCK / entry["kernel"]
    if {p.name for p in (path / "slaves").iterdir()} != {name}:
        raise ValueError("只能删除当前单盘的直接映射。")
    if fmt.run(["lsblk", "-dn", "-o", "SERIAL", "/dev/" + name]).stdout.strip() != serial:
        raise ValueError("物理盘已变化，请刷新。")
    target = "/dev/" + entry["kernel"]
    lines = fmt.run(["dmsetup", "status", "--noflush", target]).stdout.splitlines()
    if not lines or any(len(line.split()) < 3 or line.split()[2] not in ("linear", "zoned") for line in lines):
        raise ValueError("仅支持删除 linear 或 zoned 映射。")
    return target


def prepare_hm(name, serial, confirmed_mounts):
    """Called with the format lock held. Only release the confirmed single disk."""
    def snapshot():
        report = inventory(include_hm=True)
        disk = next((d for d in report["hm"] if d["name"] == name and d["serial"] == serial), None)
        if not disk or disk["blocked"]:
            raise ValueError(disk["blocked"] if disk else "硬盘已变化，请刷新。")
        return disk["mounts"], report["mappings"].get(name, [])

    mounts, mappings = snapshot()
    if sorted(confirmed_mounts or []) != mounts:
        raise ValueError("挂载点已变化，请刷新后重新确认。")
    if mappings:
        _mapping_target(name, serial, mappings[0])
    for point in sorted(mounts, key=len, reverse=True):
        fmt.run(["umount", "--", point])
    if mounts or mappings:
        remaining, current = snapshot()
        if remaining or [(m["kernel"], m["name"]) for m in mappings] != [
                (m["kernel"], m["name"]) for m in current]:
            raise ValueError("卸载后设备仍被占用或映射已变化，已停止格式化。")
        if current:
            target = _mapping_target(name, serial, current[0])
            fmt.run(["dmsetup", "remove", target])
            fmt.run(["udevadm", "settle", "--timeout=10"], check=False)
