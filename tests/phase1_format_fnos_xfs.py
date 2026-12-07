#!/usr/bin/env python3
"""Phase 1: format VEGBH9EY (sde) as a fnos-xfs storage space, then verify.

Runs on the NAS as root.  Calls exactly the function the HTTP endpoint calls
(force_initialize.initialize), with the same var/root and the same disk lock, so
what is verified here is the shipped code path, not a copy of it.

Read-only checks are printed before anything destructive happens; the run
refuses to continue unless the target disk is the one named below.
"""

import json
import os
import subprocess
import sys
import time

SERIAL = "VEGBH9EY"
# sysfs truncates the model to 16 characters ("HGST HSH721414AL"), so the
# by-id link name is what carries the full model string.
EXPECTED_MODEL = "HSH721414AL"
EXPECTED_BY_ID = "/dev/disk/by-id/ata-HGST_HSH721414ALE6M0_VEGBH9EY"
# Never hardcode /dev/sdX: the letters move on every boot.  Everything below
# goes through the by-id link, which is also what the app stores.
DEVICE = os.path.basename(os.path.realpath(EXPECTED_BY_ID))
VAR = "/usr/local/apps/@appdata/com-dawnings-hm-smr-helper"
ROOT = "/usr/local/apps/@appcenter/com-dawnings-hm-smr-helper"
STAMP = time.strftime("%Y%m%d-%H%M%S")
SAVE_DIR = "/tmp/smr-pre-fnos"

sys.path.insert(0, os.path.join(ROOT, "bin"))
import force_initialize as f  # noqa: E402


def sh(cmd):
    result = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    return (result.stdout or "").strip()


def mounts():
    """mountpoint -> (source, fstype) for /vol mounts."""
    out = {}
    with open("/proc/self/mounts") as handle:
        for line in handle:
            fields = line.split()
            if len(fields) < 4 or not fields[1].startswith("/vol"):
                continue
            out[fields[1]] = (fields[0], fields[2])
    return out


def dm_names():
    return sorted(line.split()[0] for line in sh("dmsetup ls").splitlines() if line.strip())


def kv(title, value):
    print("  %-34s %s" % (title + ":", value))


def blockers():
    """Return a list of reasons not to proceed."""
    problems = []
    model = sh("cat /sys/block/%s/device/model" % DEVICE)
    if EXPECTED_MODEL not in model:
        problems.append("sde 型号是 %r，不是 %s" % (model, EXPECTED_MODEL))
    if not os.path.exists(EXPECTED_BY_ID):
        problems.append("找不到 by-id 链接 %s" % EXPECTED_BY_ID)
    if os.path.realpath(EXPECTED_BY_ID) != os.path.realpath("/dev/%s" % DEVICE):
        problems.append("%s 没有指向 /dev/%s" % (EXPECTED_BY_ID, DEVICE))
    zoned = sh("cat /sys/block/%s/queue/zoned" % DEVICE)
    if zoned != "host-managed":
        problems.append("sde 的 zoned=%r，不是 host-managed" % zoned)
    serial = sh("lsblk -no SERIAL /dev/%s" % DEVICE)
    if serial != SERIAL:
        problems.append("sde 序列号是 %r，不是 %s" % (serial, SERIAL))
    return problems


def main():
    print("=" * 78)
    print("阶段 1：把 %s (%s) 格式化为飞牛原生空间（XFS）" % (SERIAL, DEVICE))
    print("时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S %Z"))
    print("=" * 78)

    before_mounts = mounts()
    before_dm = dm_names()
    before_rows = f._mount_rows()
    before_volumes = f.volumes(VAR)
    print("\n[before] /vol 挂载：")
    for point in sorted(before_mounts):
        kv(point, "%s %s" % before_mounts[point])
    print("[before] dmsetup：%d 个" % len(before_dm))
    print("[before] mount 表：%s" % before_rows)
    print("[before] volumes.json：%s" % sorted(before_volumes))

    problems = blockers()
    if problems:
        print("\n拒绝继续：")
        for item in problems:
            print("  -", item)
        return 2

    probe = {m["id"]: m for m in f.format_options()["modes"]}
    if not probe["fnos-xfs"]["available"]:
        print("\n拒绝继续：fnos-xfs 能力探测不可用：%s" % probe["fnos-xfs"]["reason"])
        return 2
    kv("fnos-xfs available", True)
    kv("mkfs.xfs", "%s %s" % (probe["fnos-xfs"]["tool_path"],
                              probe["fnos-xfs"]["tool_version"]))
    kv("sectors", sh("blockdev --getsz %s" % EXPECTED_BY_ID))
    kv("mount 表行数（格式化前）", len(before_rows))
    kv("下一个 id", f._next_vol_id(before_rows))

    os.makedirs(SAVE_DIR, exist_ok=True)
    with open(os.path.join(SAVE_DIR, "phase1-before-%s.json" % STAMP), "w") as handle:
        json.dump({"serial": SERIAL, "device": DEVICE, "mounts": before_mounts,
                   "dmsetup": before_dm, "rows": {str(k): v for k, v in before_rows.items()},
                   "volumes": before_volumes}, handle, ensure_ascii=False, indent=2)
    print("\n[before] 快照已写 %s/phase1-before-%s.json" % (SAVE_DIR, STAMP))

    print("\n[run] force_initialize.initialize(mode=fnos-xfs) …")
    started = time.time()
    result = f.initialize(VAR, ROOT, SERIAL, DEVICE, "HGST_HSH721414ALE6M0",
                          "fnos-xfs", SERIAL)
    elapsed = time.time() - started
    print("  result: %s" % json.dumps(result, ensure_ascii=False))
    print("  耗时: %.1fs" % elapsed)

    after_mounts = mounts()
    after_dm = dm_names()
    after_rows = f._mount_rows()
    after_volumes = f.volumes(VAR)
    entry = after_volumes.get(SERIAL) or {}
    vol_id = entry.get("mount_id")
    mountpoint = entry.get("mountpoint") or result.get("mountpoint")
    dm = entry.get("dm") or ""

    print("\n[after] 结果核对")
    failures = []

    def want(label, ok, detail=""):
        print("  %s %-46s %s" % ("OK  " if ok else "FAIL", label, detail))
        if not ok:
            failures.append(label + " " + str(detail))

    want("volumes.json 记录了 mode=fnos-xfs", entry.get("mode") == "fnos-xfs", entry.get("mode"))
    want("volumes.json 有 dm 名", bool(dm) and bool(f.DM_NAME_RE.match(dm)), dm)
    want("volumes.json 有 mount_id", isinstance(vol_id, int), vol_id)
    want("挂载点 = /vol<id>", mountpoint == "/vol%s" % vol_id, mountpoint)
    want("dm 设备存在", os.path.exists("/dev/mapper/" + dm) if dm else False,
         "/dev/mapper/" + dm)
    want("mount 表新增且 uuid 一致", after_rows.get(vol_id) == dm,
         after_rows.get(vol_id))
    mounted = after_mounts.get(mountpoint)
    want("已挂载且类型是 xfs", bool(mounted) and mounted[1] == "xfs", mounted)
    want("挂载源是 /dev/mapper/%s" % dm,
         bool(mounted) and os.path.realpath(mounted[0]) == os.path.realpath("/dev/mapper/" + dm),
         mounted[0] if mounted else "")
    options = sh("findmnt -no OPTIONS %s" % mountpoint) if mounted else ""
    want("挂载选项含 noquota,max_open_zones=128",
         "noquota" in options and "max_open_zones=128" in options, options)

    kernel = f._dm_kernel_name(dm) if dm else ""
    zoned = sh("cat /sys/block/%s/queue/zoned" % kernel) if kernel else ""
    want("dm 设备的 zoned 仍是 host-managed", zoned == "host-managed",
         "%s -> %s" % (kernel, zoned))
    want("XFS 在飞牛眼里可见（blkid 在 dm 上是 xfs）",
         sh("blkid -o value -s TYPE /dev/mapper/%s" % dm) == "xfs" if dm else False, "")
    want("飞牛 mount 表行数 = 原 +1", len(after_rows) == len(before_rows) + 1,
         "%d -> %d" % (len(before_rows), len(after_rows)))

    print("\n[after] 原有 4 个存储空间未被影响")
    for point in ["/vol1", "/vol2", "/vol3", "/vol4"]:
        old = before_mounts.get(point)
        new = after_mounts.get(point)
        want("%s 仍挂载且来源/类型不变" % point, old == new, "%s -> %s" % (old, new))
    missing = [name for name in before_dm if name not in after_dm]
    want("4 个原有 dm 映射都在", not missing, missing or "全部在位")

    print("\n[after] 飞牛日志证据")
    # The monitor logs a second or two after the mount; poll instead of racing it.
    log = ""
    for _ in range(15):
        log = sh("journalctl --no-pager --since '-4 min' 2>/dev/null | "
                 "grep -E 'MountsMonitor|trim_mounts|fstype' | tail -20")
        if mountpoint and ("added:[%s]" % mountpoint) in log:
            break
        time.sleep(1.0)
    print(log or "  （没有匹配的日志行）")
    want("日志出现 MountsMonitor added:%s" % mountpoint,
         ("added:[%s]" % mountpoint) in log, "")
    want("日志里 fstype 是 xfs", "fstype: xfs" in log, "")
    btrfs = sh("journalctl --no-pager --since '-4 min' 2>/dev/null | "
               "grep -iE 'mount -t btrfs|wrong fs type' | tail -5")
    print("\n[after] 有没有人试图 mount -t btrfs：")
    print(btrfs or "  （没有）")
    want("没有触发 mount -t btrfs", not btrfs, "")

    with open(os.path.join(SAVE_DIR, "phase1-after-%s.json" % STAMP), "w") as handle:
        json.dump({"serial": SERIAL, "vol_id": vol_id, "dm": dm,
                   "mountpoint": mountpoint, "fs_uuid": entry.get("uuid"),
                   "kernel_dm": kernel, "rows": {str(k): v for k, v in after_rows.items()},
                   "mounts": after_mounts, "dmsetup": after_dm,
                   "elapsed_seconds": round(elapsed, 1)}, handle,
                  ensure_ascii=False, indent=2)
    print("\n[after] 快照已写 %s/phase1-after-%s.json" % (SAVE_DIR, STAMP))

    print("\n" + "=" * 78)
    if failures:
        print("阶段 1 失败：%d 项未通过" % len(failures))
        for item in failures:
            print("  -", item)
        return 1
    print("阶段 1 通过：/vol%s 是 xfs，dm=%s，飞牛已接受（MountsMonitor added）。" % (vol_id, dm))
    return 0


if __name__ == "__main__":
    sys.exit(main())
