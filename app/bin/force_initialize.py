"""Initialize the exact Host-SMR device selected and confirmed in the UI."""

import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid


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


def _selected_device(name, serial):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9]+", name):
        raise ValueError("所选设备路径无效，请刷新硬盘列表。")
    device = f"/dev/{name}"
    listing = json.loads(run(["lsblk", "-J", "-b", "-o", "NAME,TYPE,SERIAL,ZONED", device]).stdout)
    matches = [item for item in listing.get("blockdevices", [])
               if item.get("type") == "disk" and item.get("name") == name
               and (item.get("serial") or "").strip() == serial]
    if len(matches) != 1 or matches[0].get("zoned") != "host-managed":
        raise ValueError("所选设备与确认的序列号不匹配，请刷新列表后重试。")
    return device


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


def _format_device(device, serial, model, mode, dm, root):
    for mountpoint in _mountpoints(device):
        result = run(["umount", "--", mountpoint], check=False)
        if result.returncode:
            run(["umount", "--lazy", "--", mountpoint])
    _stop_old_volume(dm)
    dmzadm = str(root / "compat" / "dmzadm")
    run([dmzadm, "--stop", device], check=False)
    run([dmzadm, "--format", device, "--force", f"--label={dm}"], timeout=1800)
    run([dmzadm, "--start", device], timeout=300)
    run(["udevadm", "settle", "--timeout=10"], check=False)

    mapper = f"/dev/mapper/{dm}"
    run(["wipefs", "--all", "--force", mapper])
    vg = ""
    target = mapper
    if mode == "native":
        vg = "trim_" + str(uuid.uuid4()).replace("-", "_")
        run(["pvcreate", "--force", "--force", "--yes", mapper])
        run(["vgcreate", vg, mapper])
        run(["lvcreate", "--yes", "-l", "100%FREE", "-n", "0", vg])
        target = f"/dev/{vg}/0"
    label = re.sub(r"[^A-Za-z0-9_.+-]+", "_", model).strip("_.")[:64] or serial
    run(["mkfs.btrfs", "-f", "-L", label, target], timeout=1800)
    fs_uuid = run(["blkid", "-s", "UUID", "-o", "value", target]).stdout.strip()
    if not fs_uuid:
        raise RuntimeError("已完成格式化，但未能读取文件系统 UUID。")
    record = {"serial": serial, "id": _disk_id(device), "dm": dm,
              "uuid": fs_uuid, "mode": mode}
    if vg:
        record["vg"] = vg
    return record, fs_uuid


def initialize(var, root, serial, device_name, model, mode, confirm):
    if not isinstance(serial, str) or not serial or confirm != serial:
        raise ValueError("请准确输入所选硬盘的完整序列号。")
    if mode not in {"native", "external"}:
        raise ValueError("请选择格式化用途。")
    device = _selected_device(device_name, serial)
    dm = f"SMR_{serial}"
    var, root = Path(var), Path(root)

    with open("/run/smr-manager.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        journal_path = _journal(var, serial, "running", "按页面选中的设备重建存储")
        try:
            record, fs_uuid = _format_device(device, serial, model, mode, dm, root)
            _save_record(var, record)
            if mode == "external":
                mount_name = re.sub(r"[/\x00]+", "_", model).strip() or serial
                mountpoint = Path("/vol00") / mount_name
                mountpoint.mkdir(mode=0o755, parents=True, exist_ok=True)
                run(["mount", "-t", "btrfs", "-U", fs_uuid, str(mountpoint)])
            _archive_failed(var, serial)
            journal_path.unlink(missing_ok=True)
            return {"serial": serial, "mode": mode,
                    "message": f"已按所选设备重建 {serial} 的存储。"}
        except Exception as error:
            journal_path.unlink(missing_ok=True)
            _journal(var, serial, "failed", "初始化中断", str(error))
            raise
