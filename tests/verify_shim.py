#!/usr/bin/env python3
"""Is the mount shim actually changing fnOS's behaviour?

automount.py mounts every fnos-xfs volume before trim_main starts, so at boot
fnOS finds the space already mounted and never calls mount at all.  That means
a quiet shim log after a reboot proves nothing.  To find out whether fnOS's
"damaged" handling goes through the mount command, this script takes the space
away while fnOS is running and watches what it does about it.

Modes:
  --status   read-only: is the shim loaded into trim_main, is the space up
  --probe    drop /vol<N> for a moment, watch fnOS react, then restore it

The probe restores the mount through the app's own code path, so a failure
leaves the volume exactly as the boot script would have left it.  It refuses to
run unless the volume is currently mounted and the mapping exists.
"""

import argparse
import glob
import json
import os
import subprocess
import sys
import time

VAR = "/usr/local/apps/@appdata/com-dawnings-hm-smr-helper"
ROOT = "/usr/local/apps/@appcenter/com-dawnings-hm-smr-helper"
SHIM_NAME = "fnos-mountshim.so"
LOG_PATH = "/var/log/smr-manager/mountshim.log"


def sh(command, timeout=120):
    try:
        result = subprocess.run(command, shell=True, capture_output=True,
                                text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as error:
        return "", str(error), 1
    return (result.stdout or "").strip(), (result.stderr or "").strip(), \
        result.returncode


def note(label, value):
    print("  %-46s %s" % (label + ":", value))


def mounts():
    table = {}
    try:
        handle = open("/proc/self/mounts")
    except OSError:
        return table
    with handle:
        for line in handle:
            fields = line.split()
            if len(fields) > 3 and fields[1].startswith("/vol"):
                table[fields[1]] = (fields[0], fields[2])
    return table


def trim_pid():
    out, _, code = sh("pgrep -f '/usr/trim/bin/trim$' | head -1")
    return out.strip() if code == 0 and out.strip() else ""


def shim_loaded(pid):
    if not pid:
        return False, "trim_main 没在运行"
    try:
        with open("/proc/%s/maps" % pid) as handle:
            text = handle.read()
    except OSError as error:
        return False, str(error)
    return SHIM_NAME in text, "在 /proc/%s/maps 里" % pid


def fnos_xfs_records():
    path = os.path.join(VAR, "volumes.json")
    try:
        with open(path) as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    return [(serial, entry) for serial, entry in data.items()
            if isinstance(entry, dict) and entry.get("mode") == "fnos-xfs"]


def report_status():
    print("=" * 78)
    print("shim 状态")
    print("=" * 78)
    pid = trim_pid()
    loaded, detail = shim_loaded(pid)
    out, _err, code = sh("systemctl show trim_main.service -p Environment")
    environment = out.split("=", 1)[-1] if out else ""
    configured = "fnos-mountshim.so" in environment
    note("trim_main pid", pid or "(未运行)")
    note("1) 单元配置里有 shim", "是" if configured else "否（drop-in 没写或没 daemon-reload）")
    note("   systemd Environment", environment or "(未知)")
    note("2) 运行中的进程已加载", "是" if loaded else "否")
    note("   依据", detail)
    if configured and not loaded:
        print("   说明：配置已就位，但运行中的 trim_main 还是安装前的进程。")
        print("         重启（或 systemctl restart trim_main）后才会真正加载，")
        print("         所以装完包、重启之前看到「否」是正常的。")
    elif not configured:
        print("   说明：drop-in 没生效。检查 /etc/systemd/system/trim_main.service.d/75-smr-mountshim.conf")
        print("         和安装日志里的「mount 改写 shim 未启用」一行。")
    if os.path.isfile(LOG_PATH):
        note("shim 日志行数", len(open(LOG_PATH).read().strip().splitlines()))
        for line in open(LOG_PATH).read().strip().splitlines()[-5:]:
            print("    " + line)
    else:
        note("shim 日志", "%s 不存在（还没改写或未设置 SMR_SHIM_LOG）" % LOG_PATH)
    print("\n  fnos-xfs 卷：")
    for serial, entry in fnos_xfs_records():
        point = entry.get("mountpoint") or ""
        mounted = mounts().get(point)
        note(serial, "%s dm=%s 挂载=%s" % (
            point, entry.get("dm"), "%s %s" % mounted if mounted else "未挂载"))
    return 0


def restore(entry, run=sh):
    """Bring one volume back the way the boot script would."""
    dm = entry["dm"]
    point = entry["mountpoint"]
    mapper = "/dev/mapper/" + dm
    if not os.path.exists(mapper):
        disk = entry.get("disk") or ""
        sectors = entry.get("sectors") or 0
        if not sectors:
            out, _, _ = run("blockdev --getsz %s" % disk)
            try:
                sectors = int(out.strip())
            except ValueError:
                sectors = 0
        run("dmsetup create %s --table '0 %d linear %s 0'" % (dm, sectors, disk))
        run("udevadm settle --timeout=10")
    run("mkdir -p %s" % point)
    if not mounts().get(point):
        run("mount -o noquota,max_open_zones=128 %s %s" % (mapper, point))
    return mounts().get(point)


def probe(serial_filter="", settle=40):
    records = [(s, e) for s, e in fnos_xfs_records()
               if (not serial_filter or s == serial_filter)]
    if not records:
        print("没有 fnos-xfs 卷可测")
        return 2
    serial, entry = records[0]
    point = entry["mountpoint"]
    dm = entry["dm"]
    mapper = "/dev/mapper/" + dm

    print("=" * 78)
    print("shim 有效性探针：serial=%s dm=%s 挂载点=%s" % (serial, dm, point))
    print("=" * 78)
    if not mounts().get(point):
        print("拒绝：%s 现在没挂载。先让自动挂载把它挂起来再测。" % point)
        return 2
    if not os.path.exists(mapper):
        print("拒绝：映射 %s 不存在，状态不干净。" % mapper)
        return 2

    pid = trim_pid()
    loaded, detail = shim_loaded(pid)
    note("trim_main pid", pid or "(未运行)")
    note("shim 是否已加载", "是" if loaded else "否 —— 没加载就别测了")
    if not loaded:
        print("\n结论：shim 没加载进 trim_main，先修注入再测。")
        return 1

    since = time.strftime("%Y-%m-%d %H:%M:%S")
    print("\n[1] 把 %s 卸掉（保留 dm 映射）" % point)
    out, err, code = sh("umount -l %s" % point)
    note("umount -l", "rc=%d" % code)
    time.sleep(2)
    note("现在是否仍挂载", "是" if mounts().get(point) else "否")

    print("\n[2] 观察 %d 秒，看飞牛有没有去调 mount" % settle)
    time.sleep(settle)
    journal = sh("journalctl --no-pager --since '%s' 2>/dev/null | "
                 "grep -iE 'mount -t btrfs|mount -t ext4|smr-mountshim|"
                 "MountsMonitor|wrong fs type|can.t find|damaged' | tail -30"
                 % since)[0]
    print(journal or "  （没有相关日志）")

    rewrites = [line for line in journal.splitlines() if "smr-mountshim" in line]
    attempts = [line for line in journal.splitlines()
                if ("mount -t btrfs" in line or "mount -t ext4" in line)
                and "grep" not in line and "COMMAND=" not in line]
    came_back = bool(mounts().get(point))

    print("\n[3] 判断")
    note("飞牛尝试过 mount", "是" if attempts else "否")
    note("shim 改写过", "是（%d 次）" % len(rewrites) if rewrites else "否")
    note("卷自己回来了", "是" if came_back else "否")
    if rewrites:
        print("\n  => 结论：飞牛的挂载/修复确实走 mount 命令，shim 生效。")
    elif attempts:
        print("\n  => 结论：飞牛调了 mount 但 shim 没改写（检查设备形态门禁与日志）。")
    else:
        print("\n  => 结论：飞牛完全没调 mount。说明它判断「损坏」不走 mount 命令，")
        print("             shim 这条路解决不了，需要换思路（看它的 state 字段/接口）。")

    if not came_back:
        print("\n[4] 恢复挂载")
        restored = restore(entry)
        note("恢复结果", "%s %s" % restored if restored else "失败")
        if not restored:
            print("  请手动执行 /root/smr-rescue/rollback_vol5.sh")
            return 1
    else:
        print("\n[4] 卷已自行回来，无需恢复")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="验证 mount shim 是否生效")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--serial", default="")
    parser.add_argument("--settle", type=int, default=40)
    options = parser.parse_args(argv)
    if options.probe:
        return probe(options.serial, options.settle)
    return report_status()


if __name__ == "__main__":
    sys.exit(main())
