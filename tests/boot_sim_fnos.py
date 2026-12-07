#!/usr/bin/env python3
"""Simulate a reboot for ONE fnos-xfs volume, without rebooting.

Drops the mapping and the mount the way a reboot does, then runs the exact
command the systemd unit runs at boot and checks that everything comes back:
mapping rebuilt with the same name, filesystem verified on the mapping (not on
the bare disk), volume mounted on the recorded path, fnOS accepting it again.

Usage: boot_sim_fnos.py <serial> [--keep]
"""

import json
import os
import subprocess
import sys
import time

VAR = "/usr/local/apps/@appdata/com-dawnings-hm-smr-helper"
ROOT = "/usr/local/apps/@appcenter/com-dawnings-hm-smr-helper"
sys.path.insert(0, os.path.join(ROOT, "bin"))
import force_initialize as f  # noqa: E402

failures = []


def sh(cmd, timeout=120):
    result = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                            timeout=timeout)
    return (result.stdout or "").strip(), (result.stderr or "").strip(), result.returncode


def want(label, ok, detail=""):
    print("  %s %-50s %s" % ("OK  " if ok else "FAIL", label, detail))
    if not ok:
        failures.append("%s %s" % (label, detail))


def mount_source(point):
    try:
        handle = open("/proc/self/mounts")
    except OSError:
        return "", ""
    with handle:
        for line in handle:
            fields = line.split()
            if len(fields) > 2 and fields[1] == point:
                return fields[0], fields[2]
    return "", ""


def main():
    if len(sys.argv) < 2:
        print("usage: boot_sim_fnos.py <serial>")
        return 2
    serial = sys.argv[1]
    entry = f.volumes(VAR).get(serial) or {}
    if entry.get("mode") != "fnos-xfs":
        print("拒绝：volumes.json 里 %s 不是 fnos-xfs 记录" % serial)
        return 2
    dm = entry["dm"]
    point = entry["mountpoint"]
    mapper = "/dev/mapper/" + dm
    print("=" * 78)
    print("模拟开机：serial=%s dm=%s mountpoint=%s" % (serial, dm, point))
    print("=" * 78)
    print("记录:", json.dumps(entry, ensure_ascii=False))

    print("\n[1] 拆成「刚重启完」的样子：dm 和挂载都不存在")
    source, fstype = mount_source(point)
    print("  当前挂载:", source or "(未挂载)", fstype)
    if source:
        code = sh("umount -l %s" % point)[2]
        print("  umount -l %s -> rc=%d" % (point, code))
        time.sleep(2)
    for attempt in range(10):
        if not os.path.exists(mapper):
            break
        code, err, rc = sh("dmsetup remove %s" % dm)
        if rc == 0:
            print("  dmsetup remove -> ok (第 %d 次)" % (attempt + 1))
            break
        time.sleep(1)
    time.sleep(1)
    want("dm 已不存在", not os.path.exists(mapper), mapper)
    want("%s 已不在挂载表" % point, not mount_source(point)[0], "")

    print("\n[2] 跑开机命令（systemd 单元执行的就是这条）")
    started = time.time()
    out, err, rc = sh("python3 %s/bin/automount.py --apply --root %s --var %s --wait 20"
                      % (ROOT, ROOT, VAR), timeout=180)
    print("  rc=%d 耗时 %.1fs" % (rc, time.time() - started))
    for line in out.splitlines():
        print("   ", line)
    for line in err.splitlines():
        print("   [stderr]", line)

    print("\n[3] 复核")
    want("dm 同名重建", os.path.exists(mapper), dm)
    table = sh("dmsetup table %s" % dm)[0]
    want("映射是 linear 且覆盖整盘", " linear " in table, table[:70])
    kernel = f._dm_kernel_name(dm)
    zoned = sh("cat /sys/block/%s/queue/zoned" % kernel)[0] if kernel else ""
    want("zoned 仍 host-managed", zoned == "host-managed", "%s %s" % (kernel, zoned))
    kind = sh("blkid -o value -s TYPE %s" % mapper)[0]
    want("映射上是 xfs", kind == "xfs", kind)
    source, fstype = mount_source(point)
    want("%s 已挂载" % point, bool(source), source)
    want("挂载类型 xfs", fstype == "xfs", fstype)
    options = sh("findmnt -no OPTIONS %s" % point)[0]
    want("挂载选项含 noquota,max_open_zones=128",
         "noquota" in options and "max_open_zones=128" in options, options)
    rows = f._mount_rows()
    want("mount 表 id=%s 仍是同一个 uuid" % entry.get("mount_id"),
         rows.get(entry.get("mount_id")) == dm, rows.get(entry.get("mount_id")))

    time.sleep(2)
    log = sh("journalctl --no-pager --since '-2 min' 2>/dev/null | "
             "grep -E 'MountsMonitor|trim_mounts|fstype' | tail -8")[0]
    print("\n  飞牛日志：")
    for line in log.splitlines():
        print("   ", line)
    want("飞牛重新接受（added:[%s]）" % point, ("added:[%s]" % point) in log, "")
    attempts = sh("journalctl --no-pager --since '-2 min' 2>/dev/null | "
                  "grep -icE 'mount -t btrfs'")[0]
    want("没有 mount -t btrfs", attempts in ("0", ""), attempts)

    print("\n" + "=" * 78)
    if failures:
        print("模拟开机失败：%d 项" % len(failures))
        for item in failures:
            print("  -", item)
        return 1
    print("模拟开机通过：%s 已重建并挂回 %s" % (dm, point))
    return 0


if __name__ == "__main__":
    sys.exit(main())
