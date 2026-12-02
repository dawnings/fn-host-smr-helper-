"""Recover missing fnOS native registrations from active storage topology."""

import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time


SERIAL = re.compile(r"[A-Za-z0-9_-]+")
VG = re.compile(r"trim_[0-9a-f]{8}(?:_[0-9a-f]{4}){3}_[0-9a-f]{12}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def candidates(tree, by_id):
    result = []
    for disk in tree:
        serial, name = disk.get("serial"), disk.get("name")
        if (disk.get("type") != "disk" or disk.get("zoned") != "host-managed"
                or not isinstance(serial, str) or not SERIAL.fullmatch(serial)
                or not isinstance(name, str)):
            continue
        ids = [p for p in by_id.glob(f"ata-*_{serial}")
               if p.is_symlink() and p.resolve().name == name]
        if len(ids) != 1:
            continue
        for dm in disk.get("children", []):
            if (dm.get("name"), dm.get("type"), dm.get("fstype")) != (
                    f"SMR_{serial}", "dmz", "LVM2_member"):
                continue
            for lv in dm.get("children", []):
                vg, suffix = (lv.get("name") or "").rsplit("-", 1) if "-" in (lv.get("name") or "") else ("", "")
                uuid = lv.get("uuid") or ""
                if (suffix == "0" and VG.fullmatch(vg) and UUID.fullmatch(uuid)
                        and lv.get("type") == "lvm" and lv.get("fstype") == "btrfs"):
                    result.append({"serial": serial, "id": str(ids[0]), "dm": dm["name"],
                                   "vg": vg, "uuid": uuid, "mode": "native"})
    return [d for d in result if all(sum(x[key] == d[key] for x in result) == 1
                                      for key in ("serial", "dm", "vg", "uuid"))]


def block_tree():
    return json.loads(subprocess.check_output([
        "lsblk", "-J", "-o", "NAME,TYPE,FSTYPE,UUID,SERIAL,ZONED",
    ], timeout=10))["blockdevices"]


def _already_registered(config, record):
    return any(any(d.get(key) == record.get(key)
                   for key in ("serial", "id", "dm", "vg", "uuid"))
               for d in config["disks"])


def missing_records(config, root=None):
    tree = block_tree()
    by_id = Path("/dev/disk/by-id")
    missing = [record for record in candidates(tree, by_id)
               if not _already_registered(config, record)]
    if root is None:
        return missing

    # If the mapping is inactive, an empty lsblk tree does not mean the disk is
    # blank. dmzadm --check reads the on-disk dm-zoned metadata without starting
    # or changing the mapping. Include these as preview-only recovery targets.
    known = {record["serial"] for record in missing}
    for disk in tree:
        serial, name = disk.get("serial"), disk.get("name")
        if (disk.get("type") != "disk" or disk.get("zoned") != "host-managed"
                or not isinstance(serial, str) or not SERIAL.fullmatch(serial)
                or serial in known or not isinstance(name, str)):
            continue
        dm = f"SMR_{serial}"
        active = any(node.get("name") == dm and node.get("type") == "dmz"
                     for node in disk.get("children", []))
        ids = [path for path in by_id.glob(f"ata-*_{serial}")
               if path.is_symlink() and path.resolve().name == name]
        if len(ids) != 1:
            continue
        if not active:
            check = subprocess.run([str(Path(root) / "compat" / "dmzadm"),
                                    "--check", str(ids[0])], capture_output=True,
                                   text=True, timeout=300)
            if check.returncode:
                continue
        missing.append({"serial": serial, "id": str(ids[0]), "dm": dm,
                        "device": name, "mode": "native", "needs_start": not active})
        known.add(serial)
    return missing


def rebuild(var, expected=None, root=None):
    config_path = var / "config.json"
    with open("/run/smr-manager.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("有磁盘任务正在运行，请稍后再试。") from error
        if config_path.is_symlink():
            raise ValueError("配置文件路径无效。")
        try:
            config = json.loads(config_path.read_text())
            existed = True
        except FileNotFoundError:
            config = {"schema_version": 1, "services": {}, "controllers": {}, "disks": []}
            existed = False
        if config.get("schema_version") != 1 or not isinstance(config.get("disks"), list):
            raise ValueError("应用配置版本不支持重建登记。")
        records = missing_records(config, root)
        if expected is None:
            return records
        expected_keys = {(item.get("serial"), item.get("id"), item.get("dm"))
                         for item in expected if isinstance(item, dict)}
        current_keys = {(item.get("serial"), item.get("id"), item.get("dm"))
                        for item in records}
        if (len(expected_keys) != len(expected) or expected_keys != current_keys
                or not records):
            raise ValueError("磁盘状态或登记已变化，请重新预览。")
        recovered = []
        pending = [record for record in records if "needs_start" in record]
        if pending:
            if root is None:
                raise ValueError("缺少 dm-zoned 恢复工具路径。")
            dmzadm = str(Path(root) / "compat" / "dmzadm")
            for record in pending:
                if record["needs_start"]:
                    subprocess.run([dmzadm, "--start", record["id"]], check=True,
                                   capture_output=True, text=True, timeout=300)
            subprocess.run(["udevadm", "settle", "--timeout=30"], check=False,
                           capture_output=True, text=True, timeout=35)
            # dm-zoned creation, LVM discovery/activation and filesystem probing
            # are asynchronous. Avoid a false failure on the first lsblk snapshot.
            deadline = time.monotonic() + 90
            while True:
                active = candidates(block_tree(), Path("/dev/disk/by-id"))
                found = []
                missing = []
                for pending_record in pending:
                    matches = [record for record in active
                               if record["serial"] == pending_record["serial"]
                               and record["dm"] == pending_record["dm"]]
                    if len(matches) == 1:
                        found.append(matches[0])
                    else:
                        missing.append(pending_record["serial"])
                if not missing:
                    recovered.extend(found)
                    break
                if time.monotonic() >= deadline:
                    raise ValueError(
                        "映射已启动，等待 LVM/Btrfs 识别超时：" + "、".join(missing)
                        + "。映射保持活动，可稍后再次重建登记。")
                time.sleep(1)
        pending_serials = {record["serial"] for record in pending}
        recovered.extend(record for record in records
                         if record["serial"] not in pending_serials)
        config["disks"].extend(recovered)
        with tempfile.NamedTemporaryFile(mode="w", prefix=".registry-", dir=var, delete=False) as f:
            temporary = Path(f.name)
            try:
                if existed:
                    subprocess.run(["cp", "--attributes-only", "--preserve=all",
                                    str(config_path), str(temporary)], check=True)
                json.dump(config, f, indent=2, ensure_ascii=False)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
                temporary.replace(config_path)
            finally:
                temporary.unlink(missing_ok=True)
        return recovered
