"""Release a Host-SMR mapping while preserving its on-disk LVM metadata."""

import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess


def run(args, check=True):
    result = subprocess.run(args, capture_output=True, text=True, timeout=30)
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or
                           f"{args[0]} exited with {result.returncode}")
    return result


def report(args, key):
    data = json.loads(run(args).stdout)
    if isinstance(data.get(key), list):
        return data[key]
    return [row for section in data.get("report", []) for row in section.get(key, [])]


def walk(blocks):
    for block in blocks:
        yield block
        yield from walk(block.get("children") or [])


def _move_resolved_journal(var, serial):
    journal = var / "journal"
    if not journal.is_dir():
        return
    resolved = journal / "resolved"
    for path in journal.glob(f"release-{serial}-*.json"):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if record.get("state") == "failed":
            resolved.mkdir(mode=0o700, exist_ok=True)
            shutil.move(str(path), str(resolved / path.name))


def _forget_disk(var, serial):
    path = var / "config.json"
    config = json.loads(path.read_text())
    config["disks"] = [item for item in config.get("disks", [])
                       if item.get("serial") != serial]
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def _release_empty_vg_locked(var, serial):
    """Return None for normal cases; release a single-PV VG without deleting data."""
    if not isinstance(serial, str) or not serial or len(serial) > 80:
        raise ValueError("硬盘序列号无效。")
    var = Path(var)
    config = json.loads((var / "config.json").read_text())
    matches = [item for item in config.get("disks", []) if item.get("serial") == serial]
    if len(matches) != 1:
        return None
    record = matches[0]
    dm, vg = record.get("dm"), record.get("vg")
    if dm != f"SMR_{serial}" or not isinstance(vg, str) or not vg.startswith("trim_"):
        return None

    tree = report(["lsblk", "-J", "-b", "-o",
                   "NAME,TYPE,SERIAL,ZONED,FSTYPE,MOUNTPOINTS"], "blockdevices")
    disks = [item for item in tree if item.get("type") == "disk" and
             item.get("serial") == serial and item.get("zoned") == "host-managed"]
    if len(disks) != 1:
        return None
    mapper_nodes = [node for node in walk(disks[0].get("children") or [])
                    if node.get("name") == dm and node.get("type") == "dmz"]
    if len(mapper_nodes) != 1:
        return None
    mapper_node = mapper_nodes[0]
    if mapper_node.get("fstype") != "LVM2_member":
        return None
    if any(node.get("mountpoints") for node in walk([mapper_node])):
        raise ValueError("该盘仍有挂载点；未解除映射。")

    pvs = report(["pvs", "--reportformat", "json", "--noheadings",
                  "-o", "pv_name,vg_name"], "pv")
    this_pv = [row for row in pvs if row.get("vg_name", "").strip() == vg]
    matching_pv = [row for row in this_pv if os.path.realpath(row.get("pv_name", "").strip())
                   == os.path.realpath(f"/dev/mapper/{dm}")]
    if len(this_pv) != 1 or len(matching_pv) != 1:
        return None

    vgs = [row for row in report(["vgs", "--reportformat", "json", "--noheadings",
                                  "-o", "vg_name,pv_count,lv_count"], "vg")
           if row.get("vg_name", "").strip() == vg]
    if len(vgs) != 1 or int(vgs[0].get("pv_count", "0").strip()) != 1:
        return None
    info = run(["dmsetup", "info", "--noheadings", "-o", "open", dm])
    if info.stdout.strip() != "0":
        raise ValueError("该映射仍有打开者；未解除映射。")

    # Re-read the open count immediately before changing active mappings.
    info = run(["dmsetup", "info", "--noheadings", "-o", "open", dm])
    if info.stdout.strip() != "0":
        raise ValueError("该映射仍有打开者；未解除映射。")
    run(["vgchange", "-an", vg])
    run(["dmsetup", "remove", dm])
    run(["udevadm", "settle", "--timeout=10"], check=False)
    _forget_disk(var, serial)
    _move_resolved_journal(var, serial)
    return f"已解除 {serial} 的映射；PV/VG 数据未删除。"


def release_empty_vg(var, serial):
    with open("/run/smr-manager.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("有磁盘任务正在运行，请稍后再试。") from error
        return _release_empty_vg_locked(var, serial)
