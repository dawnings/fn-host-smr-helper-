#!/usr/bin/env python3
"""Phase 2: verify a fnos-xfs storage space survives a reboot.

Runs on the NAS as root right after the reboot.  It answers, in order:
  1. did the automount unit rebuild the dm-linear mapping?
  2. is /vol<id> mounted again, as XFS?
  3. did fnOS accept it (mount table row + its own logs), and did trim_main
     ever fall back to "mount -t btrfs" on it?
  4. are the pre-existing storage spaces and mappings untouched?
  5. did the unit run BEFORE trim_main, which is the whole point of the
     Before=trim_main.service ordering?
"""

import glob
import json
import os
import re
import subprocess
import sys
import time

VAR = "/usr/local/apps/@appdata/com-dawnings-hm-smr-helper"
ROOT = "/usr/local/apps/@appcenter/com-dawnings-hm-smr-helper"
SNAP_DIRS = ["/var/lib/smr-manager/fnos-test", "/tmp/smr-pre-fnos"]

sys.path.insert(0, os.path.join(ROOT, "bin"))
import force_initialize as f  # noqa: E402

failures = []


def sh(cmd):
    result = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    return (result.stdout or "").strip()


def want(label, ok, detail=""):
    print("  %s %-52s %s" % ("OK  " if ok else "FAIL", label, detail))
    if not ok:
        failures.append("%s %s" % (label, detail))
    return ok


def note(label, value):
    print("  %-52s %s" % (label + ":", value))


def mounts():
    out = {}
    try:
        handle = open("/proc/self/mounts")
    except OSError:
        return out
    with handle:
        for line in handle:
            fields = line.split()
            if len(fields) < 4 or not fields[1].startswith("/vol"):
                continue
            out[fields[1]] = (fields[0], fields[2])
    return out


def dm_names():
    return sorted(line.split()[0] for line in sh("dmsetup ls").splitlines() if line.strip())


def load_snapshot():
    for directory in SNAP_DIRS:
        paths = sorted(glob.glob(os.path.join(directory, "phase1-after-*.json")))
        if paths:
            with open(paths[-1]) as handle:
                return paths[-1], json.load(handle)
    return "", {}


def unit_times(name):
    out = {}
    for field, key in (("ExecMainStartTimestamp", "start"),
                       ("ExecMainExitTimestamp", "exit"),
                       ("ActiveEnterTimestamp", "active"),
                       ("Result", "result")):
        out[key] = sh("systemctl show -p %s --value %s" % (field, name))
    out["active_state"] = sh("systemctl show -p ActiveState --value %s" % name)
    out["sub_state"] = sh("systemctl show -p SubState --value %s" % name)
    return out


def to_epoch(text):
    match = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", text or "")
    if not match:
        return None
    try:
        return time.mktime(time.strptime(match.group(1), "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None


def main():
    print("=" * 78)
    print("阶段 2：重启后验证飞牛原生空间（XFS）")
    print("时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S %Z"))
    print("=" * 78)

    snapshot_path, snap = load_snapshot()
    note("快照", snapshot_path or "（找不到阶段 1 的快照）")
    dm = snap.get("dm", "")
    vol_id = snap.get("vol_id")
    mountpoint = snap.get("mountpoint") or ("/vol%s" % vol_id if vol_id else "")
    before_mounts = snap.get("mounts") or {}
    before_dm = snap.get("dmsetup") or []
    before_rows = snap.get("rows") or {}

    # The snapshot may describe a volume that no longer exists (it was released,
    # or the disk was re-used for another test).  volumes.json is the live
    # truth, so prefer it and say so.
    live = {serial: entry for serial, entry in f.volumes(VAR).items()
            if isinstance(entry, dict) and entry.get("mode") == "fnos-xfs"}
    live_dms = {entry.get("dm") for entry in live.values()}
    if dm and dm not in live_dms:
        chosen = next(iter(live.values()), None)
        if chosen:
            note("快照已过期", "快照里的 dm 不在 volumes.json，改用当前记录")
            snap = dict(snap)
            snap["dm"] = chosen.get("dm", "")
            snap["vol_id"] = chosen.get("mount_id")
            snap["mountpoint"] = chosen.get("mountpoint", "")
            snap["serial"] = next(iter(live))
            dm = snap["dm"]
            vol_id = snap["vol_id"]
            mountpoint = snap["mountpoint"] or ""
            before_mounts = {}
            before_dm = []
            before_rows = {}
    if not dm and live:
        serial, chosen = next(iter(live.items()))
        dm = chosen.get("dm", "")
        vol_id = chosen.get("mount_id")
        mountpoint = chosen.get("mountpoint", "")
        snap = dict(snap, serial=serial)
    note("验证目标", "dm=%s vol_id=%s mountpoint=%s" % (dm, vol_id, mountpoint))

    print("\n[1] 开机时间与自动挂载服务")
    note("uptime", sh("uptime -p"))
    note("内核", os.uname().release)
    automount = unit_times("smr-manager-automount.service")
    note("automount 状态", "%s/%s result=%s" % (
        automount["active_state"], automount["sub_state"], automount["result"]))
    note("automount start", automount["start"])
    note("automount exit", automount["exit"])
    trim = unit_times("trim_main.service")
    note("trim_main start", trim["start"])
    want("automount 服务执行成功", automount["result"] in ("success", ""), automount["result"])
    auto_epoch = to_epoch(automount["exit"]) or to_epoch(automount["start"])
    trim_epoch = to_epoch(trim["start"])
    want("automount 在 trim_main 之前完成（Before= 生效）",
         auto_epoch is not None and trim_epoch is not None and auto_epoch <= trim_epoch,
         "automount=%s trim_main=%s" % (auto_epoch, trim_epoch))

    print("\n[2] 自动挂载服务自己的输出")
    log = sh("journalctl --no-pager -u smr-manager-automount.service -b --output=cat 2>/dev/null | tail -25")
    print(log or "  （没有输出）")

    print("\n[3] dm 映射是否被重建")
    current_dm = dm_names()
    note("dmsetup 数量", "%d（重启前 %d）" % (len(current_dm), len(before_dm)))
    found = [name for name in current_dm if name == dm]
    want("本应用的 dm 映射已重建", bool(found), dm or "（快照里没有 dm 名）")
    if dm:
        mapper = "/dev/mapper/" + dm
        want("dm 设备节点存在", os.path.exists(mapper), mapper)
        table = sh("dmsetup table %s" % dm) if found else ""
        note("dmsetup table", table or "（无）")
        want("映射是 linear 且覆盖整盘", bool(table) and " linear " in table, table[:60])
        kernel = f._dm_kernel_name(dm)
        zoned = sh("cat /sys/block/%s/queue/zoned" % kernel) if kernel else ""
        want("zoned 仍是 host-managed", zoned == "host-managed", "%s -> %s" % (kernel, zoned))
        want("blkid 在 dm 上仍是 xfs",
             sh("blkid -o value -s TYPE %s" % mapper) == "xfs",
             sh("blkid -o value -s TYPE %s" % mapper))

    print("\n[4] 挂载状态")
    current_mounts = mounts()
    for point in sorted(current_mounts):
        note(point, "%s %s" % current_mounts[point])
    mounted = current_mounts.get(mountpoint) if mountpoint else None
    want("%s 已挂载" % mountpoint, bool(mounted), mounted)
    want("%s 是 xfs" % mountpoint, bool(mounted) and mounted[1] == "xfs",
         mounted[1] if mounted else "")
    if mounted:
        options = sh("findmnt -no OPTIONS %s" % mountpoint)
        want("挂载选项含 noquota,max_open_zones=128",
             "noquota" in options and "max_open_zones=128" in options, options)
        probe = os.path.join(mountpoint, ".smr-write-test")
        try:
            with open(probe, "w") as handle:
                handle.write("ok\n")
            size = os.path.getsize(probe)
            os.unlink(probe)
            want("可以写入（写一个文件再删掉）", size == 3, "%d bytes" % size)
        except OSError as error:
            want("可以写入（写一个文件再删掉）", False, repr(error))
        note("容量", sh("df -h %s | tail -1" % mountpoint))

    print("\n[5] 飞牛是否还认这个存储空间")
    rows = f._mount_rows()
    note("mount 表", rows)
    want("mount 表仍有本应用的行", bool(dm) and dm in rows.values(), dm)
    if vol_id is not None:
        want("行 id 未变", rows.get(int(vol_id)) == dm,
             "%s -> %s" % (vol_id, rows.get(int(vol_id))))
    want("mount 表行数未减少", len(rows) >= len(before_rows),
         "%d -> %d" % (len(before_rows), len(rows)))
    volumes = f.volumes(VAR)
    note("volumes.json", sorted(volumes))
    serial = snap.get("serial", "")
    entry = volumes.get(serial, {}) if serial else {}
    want("volumes.json 记录还在", entry.get("mode") == "fnos-xfs", entry.get("mode"))

    # Ask for the lines about THIS volume only: the boot journal is dominated by
    # system mounts, and a plain head -40 cuts our lines off.
    fnos_log = sh("journalctl --no-pager -b 2>/dev/null | "
                  "grep -E 'trim_mounts|MountsMonitor' | "
                  "grep -E '%s|%s' | tail -10" % (
                      dm or "SMR-no-dm", mountpoint or "/vol-none"))
    print("\n  飞牛关于本卷的日志：")
    print("\n".join("    " + line for line in fnos_log.splitlines()) or "    （没有）")
    want("飞牛日志出现本卷的 uuid/挂载点",
         bool(dm) and (dm in fnos_log or (mountpoint and mountpoint in fnos_log)),
         "dm 或 %s" % mountpoint)

    print("\n[6] 关键问题：trim_main 有没有尝试 mount -t btrfs")
    # Only OUR device matters.  BTRFS lines about vol2 are the real btrfs storage
    # space mounting normally; sudo audit lines merely contain the search text.
    plain = sh("journalctl --no-pager -b 2>/dev/null | grep 'mount -t btrfs' | "
               "grep -v 'COMMAND=' | grep -v 'grep ' | tail -10")
    failures = sh("journalctl --no-pager -b 2>/dev/null | grep -iE "
                  "'wrong fs type|not a btrfs|fs type btrfs not supported' | tail -10")
    ours = sh("journalctl --no-pager -b 2>/dev/null | grep -iE 'btrfs|wrong fs type' | "
              "grep -F '%s' | tail -10" % (dm or "SMR-no-dm"))
    print("  任何 mount -t btrfs 命令行：")
    print("\n".join("    " + line for line in plain.splitlines()) or "    （没有）")
    print("  与本卷相关的 btrfs/错误：")
    print("\n".join("    " + line for line in ours.splitlines()) or "    （没有）")
    want("没有 mount -t btrfs 命令行", not plain, plain[:80])
    want("没有 btrfs 挂载失败", not failures, failures[:80])
    want("本卷没有 btrfs 相关记录", not ours, ours[:80])

    print("\n[7] 原有存储空间未被影响")
    for point in ["/vol1", "/vol2", "/vol3", "/vol4"]:
        new = current_mounts.get(point)
        # Without a matching snapshot, "still mounted with a sane type" is the
        # meaningful check; the exact source string is compared when we have it.
        old = before_mounts.get(point)
        if old:
            want("%s 仍挂载且来源/类型不变" % point, old == new, "%s -> %s" % (old, new))
        else:
            want("%s 仍挂载" % point, bool(new) and new[1] in
                 ("ext4", "btrfs", "xfs"), new)
    missing = [name for name in before_dm if name not in current_dm]
    want("原有 dm 映射都在", not missing, missing or "全部在位")

    print("\n[8] /vol00 外置卷")
    vol00 = {k: v for k, v in current_mounts.items() if k.startswith("/vol00")}
    for point in sorted(vol00):
        note(point, "%s %s" % vol00[point])
    note("/vol00 挂载数", len(vol00))
    shared = [point for point in before_mounts
              if point.startswith("/vol00") and point not in current_mounts]
    note("重启前有、现在没有的 /vol00 挂载", shared or "无")

    print("\n" + "=" * 78)
    if failures:
        print("阶段 2 有 %d 项未通过：" % len(failures))
        for item in failures:
            print("  -", item)
        return 1
    print("阶段 2 通过：dm=%s 已重建，%s 挂载为 xfs，飞牛接受，trim_main 没有回退 btrfs。"
          % (dm, mountpoint))
    return 0


if __name__ == "__main__":
    sys.exit(main())
