#!/usr/bin/env python3
"""reconcile 的记录重建：模式必须按实际文件系统推导，映射丢了也要能补回。

为什么重要：
  volumes.json 丢失是真实会发生的（应用数据目录被清、重装、手滑删除）。
  重建记录时如果把 fnos-f2fs / fnos-btrfs 一律写成 fnos-xfs，重启后
  automount 会拿 mount -t xfs 去挂 f2fs/btrfs 盘，直接失败——而这时正是
  最需要它工作的时候。
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app", "bin"))

import reconcile as rc

passed = 0
failed = 0


def check(name, condition, detail=""):
    global passed, failed
    if condition:
        passed += 1
        print("PASS " + name)
    else:
        failed += 1
        print("FAIL " + name + ("  " + str(detail) if detail else ""))


DISKS = {
    "VEGB6D7Y": {"by_id": "/dev/disk/by-id/ata-HGST_VEGB6D7Y",
                 "device": "/dev/sde", "model": "HGST HSH721414ALE6M0",
                 "fstype": "", "uuid": "", "sectors": 27344764928},
    "VEGBH9EY": {"by_id": "/dev/disk/by-id/ata-HGST_VEGBH9EY",
                 "device": "/dev/sdb", "model": "HGST HSH721414ALE6M0",
                 "fstype": "", "uuid": "", "sectors": 27344764928},
    "VEGDW3MY": {"by_id": "/dev/disk/by-id/ata-HGST_VEGDW3MY",
                 "device": "/dev/sdd", "model": "HGST HSH721414ALN6M0",
                 "fstype": "xfs", "uuid": "1a1b94f1", "sectors": 27344764928},
}


def make_env(mapper_fs, dms, rows, mounts, vgs=None):
    rc.disks = lambda: {k: dict(v) for k, v in DISKS.items()}
    rc.lvm_vgs = lambda: (vgs or {})
    rc.mount_rows = lambda: dict(rows)
    rc.mount_table = lambda: dict(mounts)
    rc.dm_details = lambda: dict(dms)
    rc.mapper_fstype = lambda dm: mapper_fs.get(dm, "")
    rc.read_text = lambda path: ""


DM = "trim_5ac1ab96_a907_4503_9fd8_4a3a49f2fb25-0"

print("== fnos 空间的模式按实际文件系统推导 ==")

for fstype, want in (("xfs", "fnos-xfs"), ("f2fs", "fnos-f2fs"),
                     ("btrfs", "fnos-btrfs")):
    make_env({DM: fstype},
             {DM: {"kernel": "dm-4", "slaves": ["/dev/sde"]}},
             {5: (DM, "SMR-VEGB6D7Y")},
             {"/dev/mapper/" + DM: ["/vol5"]})
    records, warnings = rc.derive("/tmp/nonexist")
    rec = records.get("VEGB6D7Y") or {}
    check("mapper 是 %-5s 时记为 %s" % (fstype, want),
          rec.get("mode") == want, rec.get("mode"))
    check("  挂载点与 dm 正确",
          rec.get("mountpoint") == "/vol5" and rec.get("dm") == DM, rec)

print()
print("== 读不出文件系统时给出警告，不静默猜测 ==")
make_env({}, {DM: {"kernel": "dm-4", "slaves": ["/dev/sde"]}},
         {5: (DM, "SMR-VEGB6D7Y")}, {"/dev/mapper/" + DM: ["/vol5"]})
records, warnings = rc.derive("/tmp/nonexist")
check("回退为 fnos-xfs", (records.get("VEGB6D7Y") or {}).get("mode") == "fnos-xfs")
check("有警告提示核对模式", any("文件系统类型" in w for w in warnings), warnings)

print()
print("== dm 映射丢失但 mount 行还在时，从行补回记录 ==")
make_env({}, {}, {5: (DM, "SMR-VEGB6D7Y")}, {})
records, warnings = rc.derive("/tmp/nonexist")
rec = records.get("VEGB6D7Y") or {}
check("记录被补回", bool(rec), records)
check("dm 取自 mount 行的 uuid", rec.get("dm") == DM, rec.get("dm"))
check("挂载点按 vol id 推出", rec.get("mountpoint") == "/vol5", rec.get("mountpoint"))
check("mount_id 记下行号", rec.get("mount_id") == 5, rec.get("mount_id"))
check("提示重装后点恢复映射", any("恢复映射" in w for w in warnings), warnings)

print()
print("== 行里的盘不在了就跳过并警告 ==")
make_env({}, {}, {7: (DM, "SMR-NOTEXIST")}, {})
records, warnings = rc.derive("/tmp/nonexist")
check("不产生记录", "NOTEXIST" not in records, records)
check("有警告说明盘不在了", any("不在了" in w for w in warnings), warnings)

print()
print("== 极端场景：volumes.json 完全丢失，一次重建出三种形态 ==")
DM2 = "trim_11111111_2222_3333_4444_555555555555-0"
DM3 = "trim_66666666_7777_8888_9999_aaaaaaaaaaaa-0"
DISKS["VEGBH9EY"]["fstype"] = "xfs"          # 外置卷
make_env({"trim_x-0": "xfs"}, {},
         {5: (DM, "SMR-VEGB6D7Y"), 6: (DM2, "SMR-VEGBH9EY")},
         {"/vol5": []})
# 用真实 dm 结构重建
DISKS["VEGBH9EY"]["fstype"] = "xfs"
make_env({DM: "f2fs"},
         {DM: {"kernel": "dm-4", "slaves": ["/dev/sde"]}},
         {5: (DM, "SMR-VEGB6D7Y")},
         # VEGDW3MY 是 /dev/sdd，外置卷挂在 /vol00/media2
         {"/dev/mapper/" + DM: ["/vol5"],
          "/dev/sdd": ["/vol00/media2"]})
records, warnings = rc.derive("/tmp/nonexist")
check("fnos 空间重建为 fnos-f2fs", (records.get("VEGB6D7Y") or {}).get("mode") == "fnos-f2fs", records.get("VEGB6D7Y"))
check("外置卷重建为 xfs-zoned", (records.get("VEGDW3MY") or {}).get("mode") == "xfs-zoned", records.get("VEGDW3MY"))
check("两块盘都重建出来", len([k for k in records if k in ("VEGB6D7Y", "VEGDW3MY")]) == 2, list(records))

print()
print("{}/{} passed, {} failed".format(passed, passed, failed))
sys.exit(0 if failed == 0 else 1)