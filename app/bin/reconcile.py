#!/usr/bin/env python3
"""Rebuild volumes.json from what is actually on the machine.

volumes.json is only a cache: it remembers where an app-managed volume lives so
the automount unit can put it back after a reboot.  It is written at format time
and nothing else guards it -- a lost, half-written or hand-edited file leaves
every volume unmanaged with no way back.  This module derives the same records
from physical facts, so the cache can always be rebuilt.

Sources, in order of authority:

  1. /dev/disk/by-id/ata-*   which disks exist and what their serials are
  2. blkid                   the filesystem type and UUID on each disk
  3. /proc/self/mounts       where each one is mounted right now
  4. PostgreSQL mount table  the rows fnOS knows about (fnos-xfs only)
  5. lvs                     proves a trim_<uuid>-0 row is NOT an LVM volume

The lvs probe is what tells our own dm-linear mapping apart from a real fnOS
storage space: fnOS always creates a VG called trim_<uuid> alongside it, while a
plain dm-linear mapping has no VG at all.  No record is ever invented for a row
that has one.

Read-only unless --apply is given.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

VOL00 = "/vol00"
VOL_PREFIX = "/vol"

# Every filesystem a bare volume may carry.  Keep this in step with
# force_initialize.MOUNT_TYPES: a mode missing here is a volume reconcile cannot
# derive, and an underivable volume is reported as "removed" - clicking rebuild
# would then drop the record and the volume would stop being mounted at boot.
BARE_MODES = {"xfs": "xfs-zoned", "btrfs": "btrfs-zoned", "zonefs": "zonefs",
              "f2fs": "f2fs-zoned"}
BARE_SET = set(BARE_MODES.values())
FNOS_XFS = "fnos-xfs"
FNOS_F2FS = "fnos-f2fs"
FNOS_BTRFS = "fnos-btrfs"
FNOS_MODES = (FNOS_XFS, FNOS_F2FS, FNOS_BTRFS)
KNOWN_MODES = {"ext4", "xfs", "btrfs", "f2fs"} | BARE_SET | {"native", "external"} | set(FNOS_MODES)
SMR_MARK = "SMR-"


def run(argv, timeout=30):
    try:
        return subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        class _Failed:
            returncode = 1
            stdout = ""
            stderr = ""
        return _Failed()


def read_text(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def volume_path(var):
    return Path(var) / "volumes.json"


def load_volumes(var):
    """Return (records, error).  A missing file is not an error; a broken one is."""
    path = volume_path(var)
    if not path.exists():
        return {}, ""
    try:
        data = json.loads(path.read_text())
    except OSError as error:
        return {}, "volumes.json 无法读取：{}".format(error)
    except ValueError as error:
        return {}, "volumes.json 无法解析：{}".format(error)
    if not isinstance(data, dict):
        return {}, "volumes.json 结构不是对象，已忽略。"
    return data, ""


def write_volumes(var, records):
    path = volume_path(var)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(records, ensure_ascii=False, indent=2) + chr(10))
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def mount_table():
    """device -> [mountpoint, ...] from /proc/self/mounts."""
    table = {}
    try:
        lines = Path("/proc/self/mounts").read_text().splitlines()
    except OSError:
        return table
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        device = parts[0]
        mountpoint = parts[1].replace("\\040", " ")
        table.setdefault(device, []).append(mountpoint)
    return table


def lvm_vgs():
    """Every VG name lvs reports.  Empty set means nothing here is LVM."""
    names = set()
    for argv in (["lvs", "--noheadings", "-o", "vg_name"],
                 ["sudo", "lvs", "--noheadings", "-o", "vg_name"]):
        result = run(argv)
        if result.returncode == 0:
            for line in (result.stdout or "").splitlines():
                name = line.strip()
                if name:
                    names.add(name)
            break
    return names


def mount_rows():
    """id -> (uuid, comment).  Empty when psql or the table is unavailable."""
    # coalesce must not use chr(0): PostgreSQL text values cannot hold a NUL byte,
    # so that query fails outright and every row silently disappears.
    query = "select id, uuid, coalesce(comment, '') from mount order by id"
    rows = {}
    # -w keeps psql from ever prompting for a password and hanging the caller.
    for argv in (["psql", "-w", "-U", "postgres", "-d", "trim", "-tAc", query],
                 ["sudo", "-u", "postgres", "psql", "-w", "-d", "trim",
                  "-tAc", query]):
        result = run(argv)
        if result.returncode:
            continue
        for line in (result.stdout or "").splitlines():
            parts = line.split("|")
            if len(parts) < 2:
                continue
            try:
                vol_id = int(parts[0])
            except ValueError:
                continue
            comment = parts[2] if len(parts) > 2 else ""
            rows[vol_id] = (parts[1].strip(), comment)
        break
    return rows


def disks():
    """serial -> {by_id, device, model, fstype, uuid} for every ata-* by-id link."""
    found = {}
    directory = Path("/dev/disk/by-id")
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return found
    for entry in entries:
        name = entry.name
        if not name.startswith("ata-") or "-part" in name:
            continue
        try:
            device = str(entry.resolve())
        except OSError:
            continue
        if not os.path.exists(device):
            continue
        serial = name.rsplit("_", 1)[-1]
        if not serial:
            continue
        fstype = (run(["blkid", "-s", "TYPE", "-o", "value", device]).stdout or "").strip()
        uuid = (run(["blkid", "-s", "UUID", "-o", "value", device]).stdout or "").strip()
        model = name[len("ata-"):]
        if model.endswith("_" + serial):
            model = model[: -len(serial) - 1]
        found[serial] = {"by_id": str(entry), "device": device,
                         "model": model.replace("_", " "),
                         "fstype": fstype, "uuid": uuid}
    return found


def dm_name(device):
    """dm name backing a /dev/mapper path, else empty."""
    if not device.startswith("/dev/mapper/"):
        return ""
    return os.path.basename(device)


def sectors_of(info, dm):
    """Sector count for the fnos-xfs record, from sysfs then blockdev."""
    if dm:
        raw = read_text("/sys/block/{}/size".format(dm))
        try:
            if raw:
                return int(raw) * 2
        except ValueError:
            pass
    raw = (run(["blockdev", "--getsz", info["by_id"]]).stdout or "").strip()
    try:
        return int(raw)
    except ValueError:
        return 0


def dm_details():
    """dm name -> {"kernel": "dm-4", "slaves": ["/dev/sdX", ...]}.

    A fnos-xfs volume is mounted through its dm-linear mapping, so /proc/mounts
    only mentions /dev/mapper/trim_...; the backing disk never appears there.
    Reading the slaves symlink is what ties a dm back to a physical disk, and
    that is the only way to derive these records from the machine alone.
    """
    found = {}
    try:
        entries = list(Path("/sys/block").iterdir())
    except OSError:
        return found
    for entry in entries:
        kernel = entry.name
        if not kernel.startswith("dm-"):
            continue
        try:
            name = (entry / "dm" / "name").read_text().strip()
        except OSError:
            continue
        if not name:
            continue
        slaves = []
        try:
            for slave in (entry / "slaves").iterdir():
                slaves.append("/dev/" + slave.name)
        except OSError:
            pass
        found[name] = {"kernel": kernel, "slaves": slaves}
    return found


def _real(path):
    try:
        return os.path.realpath(str(path))
    except OSError:
        return ""


# 飞牛空间的 mode 由 mapper 上的实际文件系统决定，不能一律当成 fnos-xfs：
# 用错模式挂载会直接失败（拿 xfs 去挂 f2fs 盘），而重建记录的场合正是
# volumes.json 已经丢了、最需要它正确的时候。
FNOS_BY_FSTYPE = {"xfs": FNOS_XFS, "f2fs": FNOS_F2FS, "btrfs": FNOS_BTRFS}


def derive(var):
    """Return (records, warnings).  Records are what volumes.json should hold."""
    records = {}
    warnings = []
    mounts = mount_table()
    vgs = lvm_vgs()
    rows = mount_rows()
    dms = dm_details()
    by_uuid = {}
    for vol_id, (row_uuid, comment) in rows.items():
        by_uuid[row_uuid] = (vol_id, comment)

    existing, _ = load_volumes(var)
    catalog = disks()
    by_device = {}
    for serial, info in catalog.items():
        by_device[_real(info["device"])] = serial

    for serial, info in catalog.items():
        device = info["device"]
        fstype = info["fstype"]
        where = mounts.get(device) or mounts.get(info["by_id"]) or []
        bare = [mp for mp in where if mp.startswith(VOL00 + "/")]
        saved = existing.get(serial)
        if (isinstance(saved, dict) and saved.get("mode") in ("ext4", "xfs", "btrfs", "f2fs")
                and saved.get("uuid") == info["uuid"]):
            records[serial] = saved
            continue
        if bare and fstype in BARE_MODES:
            records[serial] = {"mountpoint": bare[0],
                               "mode": BARE_MODES[fstype],
                               "id": info["by_id"],
                               "uuid": info["uuid"]}
            continue

    # fnos-xfs volumes: the disk sits behind a dm-linear mapping.  /proc/self/mounts
    # only names /dev/mapper/trim_..., so the backing disk has to be reached
    # through the mapping's slaves.  Looking the disk up directly always misses,
    # and a missed fnos-xfs volume would be reported as "removed" and dropped on
    # the next rebuild.
    for dm in sorted(dms):
        if not dm.startswith("trim_"):
            continue
        detail = dms[dm]
        vg = dm[:-2] if dm.endswith("-0") else dm
        if vg in vgs:
            continue
        where = (mounts.get("/dev/mapper/" + dm)
                 or mounts.get("/dev/" + detail["kernel"]) or [])
        serial = ""
        for slave in detail["slaves"]:
            serial = by_device.get(_real(slave), "")
            if serial:
                break
        if not serial:
            warnings.append("{}: 找不到映射对应的物理盘（slaves={}），跳过。"
                            .format(dm, ",".join(detail["slaves"]) or "空"))
            continue
        if not where:
            warnings.append("{}: 映射存在但没挂载，推导不出挂载点；记录保留不删除。"
                            .format(serial))
            continue
        if dm not in by_uuid:
            warnings.append("{}: {} 挂在 {}，但 mount 表里没有这一行。"
                            .format(serial, dm, where[0]))
            continue
        vol_id, comment = by_uuid[dm]
        if not comment.startswith(SMR_MARK):
            warnings.append("{}: {} 的 comment 不以 {} 开头（{!r}），不像本应用写入。"
                            .format(serial, dm, SMR_MARK, comment[:32]))
            continue
        fstype = mapper_fstype(dm)
        mode = FNOS_BY_FSTYPE.get(fstype)
        if not mode:
            warnings.append("{}: 读不出 {} 的文件系统类型（{!r}），按 xfs 记录，"
                            "请在界面上核对模式。".format(serial, dm, fstype))
            mode = FNOS_XFS
        records[serial] = {"mode": mode, "dm": dm, "mount_id": vol_id,
                           "mountpoint": where[0], "uuid": catalog[serial]["uuid"],
                           "disk": catalog[serial]["by_id"],
                           "sectors": sectors_of(catalog[serial], dm), "zoned": ""}

    # 还有一种情况：dm 映射已经不在了，但 mount 表里的行还留着。
    #
    # 典型场景是卸载应用后重启 —— 开机时没人重建 dm-linear，飞牛那行指向的
    # /dev/mapper/trim_... 不存在，空间挂不上。这时盘的物理设备还在，行里的
    # comment 就是 SMR-<序列号>，能凭它把记录补回来，重装后点「恢复映射」
    # 即可复原，不需要重新格式化。
    done = set(records)
    for vol_id, (row_uuid, comment) in sorted(rows.items()):
        if row_uuid in dms:
            continue                      # 映射还在，前面已经处理过
        if not comment.startswith(SMR_MARK):
            continue
        serial = comment[len(SMR_MARK):].strip()
        if not serial or serial in done:
            continue
        info = catalog.get(serial)
        if not info:
            warnings.append("mount 表第 {} 行写着 {}，但这块盘不在了，跳过。"
                            .format(vol_id, serial))
            continue
        if not (row_uuid.startswith("trim_") and row_uuid.endswith("-0")):
            continue
        records[serial] = {"mode": FNOS_XFS, "dm": row_uuid, "mount_id": vol_id,
                           "mountpoint": "{}{}".format(VOL_PREFIX, vol_id),
                           "uuid": info["uuid"], "disk": info["by_id"],
                           "sectors": info.get("sectors") or 0, "zoned": ""}
        warnings.append("{}: 映射已丢失，已按 mount 表第 {} 行补回记录"
                        "（模式待核对，重装后点「恢复映射」即可挂回）。"
                        .format(serial, vol_id))

    return records, warnings


def mapper_fstype(dm):
    """Return the filesystem type sitting on /dev/mapper/<dm>.

    裸盘的 fstype 拿不到飞牛空间的文件系统——它建在 dm 映射上，不是盘上。
    重建记录时必须看 mapper 自己，否则只能猜。
    """
    result = run(["blkid", "-s", "TYPE", "-o", "value", "/dev/mapper/" + dm])
    return (result.stdout or "").strip()


def dm_devices():
    """Every device-mapper name on the machine."""
    names = set()
    result = run(["dmsetup", "ls", "--noheadings", "-o", "name"])
    for line in (result.stdout or "").splitlines():
        name = line.strip()
        if name:
            names.add(name)
    return names


def orphans(var):
    """Leftovers from an interrupted format.  Reported, never removed here.

    A dm-linear mapping is recognisable by having no matching LVM volume group;
    fnOS always creates a VG next to its own storage spaces.  Two shapes matter:

      orphan-dm    a trim_* mapping with no VG and no mount table row
      stale-row    a mount table row with no VG whose mapping is gone
      failed-mount a mapping + row that exist but are not mounted

    Deleting mount table rows is left to a human: the same table holds other
    people's storage spaces, and a wrong DELETE is not recoverable by guessing.
    Only the dm devices can be cleaned automatically, because a mapping can be
    recreated from the record at any time.
    """
    vgs = lvm_vgs()
    mappings = dm_devices()
    rows = mount_rows()
    mounts = mount_table()
    records, _ = load_volumes(var)
    owned = set()
    for record in records.values():
        if isinstance(record, dict) and record.get("dm"):
            owned.add(str(record["dm"]))

    mounted_dm = set()
    for device in mounts:
        name = dm_name(device)
        if name:
            mounted_dm.add(name)

    orphans_dm = []
    for name in sorted(mappings):
        if not name.startswith("trim_"):
            continue
        vg = name[:-2] if name.endswith("-0") else name
        if vg in vgs:
            continue
        if name in owned:
            continue
        orphans_dm.append(name)

    stale_rows = []
    failed_mounts = []
    for vol_id, (row_uuid, comment) in sorted(rows.items()):
        if not row_uuid.startswith("trim_"):
            continue
        vg = row_uuid[:-2] if row_uuid.endswith("-0") else row_uuid
        if vg in vgs:
            continue
        if row_uuid not in mappings:
            stale_rows.append({"id": vol_id, "uuid": row_uuid,
                               "comment": comment, "reason": "映射不存在"})
        elif row_uuid not in mounted_dm:
            failed_mounts.append({"id": vol_id, "uuid": row_uuid,
                                  "comment": comment, "reason": "映射在但没挂载"})

    return {"ok": True, "orphanDm": orphans_dm, "staleRows": stale_rows,
            "failedMounts": failed_mounts,
            "note": "只报告，不自动删除。mount 表行需要人工确认后再处理。"}


def clean_dm(var, names=None):
    """Remove orphaned trim_* dm mappings.  Never touches the mount table."""
    report = orphans(var)
    targets = report["orphanDm"] if names is None else [n for n in names
                                                        if n in report["orphanDm"]]
    removed = []
    failed = []
    for name in targets:
        if name in dm_devices():
            result = run(["dmsetup", "remove", name])
            if result.returncode:
                failed.append({"dm": name,
                               "error": (result.stderr or "").strip()[:120]})
                continue
        removed.append(name)
    return {"ok": not failed, "removed": removed, "failed": failed}


def _normalise(record):
    """Drop empty values so a missing key and an empty one compare equal.

    Without this a record that lacks "zoned" while the derived one has it as ""
    would be reported as changed on every single run, and the settings page
    would keep offering a rebuild that changes nothing.
    """
    if not isinstance(record, dict):
        return record
    return {k: v for k, v in record.items() if v not in ("", None)}


def diff(old, new):
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    changed = sorted(k for k in set(old) & set(new)
                     if _normalise(old[k]) != _normalise(new[k]))
    return added, removed, changed


def status(var):
    """Read-only report used by --status and by the gateway endpoint."""
    old, error = load_volumes(var)
    new, warnings = derive(var)
    added, removed, changed = diff(old, new)
    return {"ok": not error, "error": error, "warnings": warnings,
            "existing": len(old), "derived": len(new),
            "added": added, "removed": removed, "changed": changed,
            "records": new}


def apply(var, keep_unknown=True):
    """Rewrite volumes.json from derived facts.  A backup is left beside it."""
    old, error = load_volumes(var)
    new, warnings = derive(var)
    if error:
        warnings.append("原文件有问题（{}），本次以推导结果为准。".format(error))
    merged = dict(new)
    if keep_unknown:
        for serial, record in old.items():
            if serial in merged or not isinstance(record, dict):
                continue
            if record.get("mode") in KNOWN_MODES:
                merged[serial] = record
                warnings.append("{}: 推导不出来，保留原有记录（盘可能没插）。"
                                .format(serial))
    path = volume_path(var)
    if path.exists():
        try:
            path.with_suffix(".json.bak").write_bytes(path.read_bytes())
        except OSError as backup_error:
            warnings.append("备份失败：{}".format(backup_error))
    write_volumes(var, merged)
    added, removed, changed = diff(old, merged)
    return {"ok": True, "written": len(merged), "added": added,
            "removed": removed, "changed": changed, "warnings": warnings}


def main(argv=None):
    parser = argparse.ArgumentParser(description="从物理事实重建 volumes.json")
    parser.add_argument("--var", required=True, help="应用数据目录")
    parser.add_argument("--apply", action="store_true", help="写回 volumes.json")
    parser.add_argument("--no-keep", action="store_true",
                        help="--apply 时丢弃推导不出的旧记录")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出")
    parser.add_argument("--orphans", action="store_true",
                        help="列出残留（只报告，不修改任何东西）")
    parser.add_argument("--clean-dm", action="store_true",
                        help="删除残留的 trim_* dm 映射（不动 mount 表）")
    args = parser.parse_args(argv)

    if args.clean_dm:
        result = clean_dm(args.var)
    elif args.orphans:
        result = orphans(args.var)
    elif args.apply:
        result = apply(args.var, keep_unknown=not args.no_keep)
    else:
        result = status(args.var)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.orphans or args.clean_dm:
        if args.clean_dm:
            print("已删除 {} 个残留映射".format(len(result.get("removed") or [])))
            for name in result.get("removed") or []:
                print("  删除 " + name)
            for item in result.get("failed") or []:
                print("  失败 {}：{}".format(item.get("dm"), item.get("error")))
        else:
            dm = result.get("orphanDm") or []
            stale = result.get("staleRows") or []
            failed = result.get("failedMounts") or []
            print("残留 dm 映射：{} 个".format(len(dm)))
            for name in dm:
                print("  " + name)
            print("mount 表里映射已不存在的行：{} 条".format(len(stale)))
            for item in stale:
                print("  id={} uuid={}".format(item["id"], item["uuid"]))
            print("映射在但没挂载的行：{} 条".format(len(failed)))
            for item in failed:
                print("  id={} uuid={}".format(item["id"], item["uuid"]))
            if dm and not stale:
                print("可以安全清理 dm 映射：--clean-dm")
    else:
        if result.get("error"):
            print("读取失败：{}".format(result["error"]))
        print("现有 {} 条，推导出 {} 条".format(
            result.get("existing", result.get("written", 0)),
            result.get("derived", result.get("written", 0))))
        for label, key in (("新增", "added"), ("移除", "removed"), ("变更", "changed")):
            items = result.get(key) or []
            if items:
                print("{}：{}".format(label, "、".join(items)))
        for warning in result.get("warnings") or []:
            print("注意：" + warning)
        if not args.apply:
            print("（只读；加 --apply 写回）")
    return 0


if __name__ == "__main__":
    sys.exit(main())