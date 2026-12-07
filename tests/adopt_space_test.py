#!/usr/bin/env python3
"""重装系统后的恢复：把盘上已有文件系统重新登记成飞牛空间。

这是唯一一个会「接管已有数据」的功能，所以它最重要的性质不是功能多全，
而是**绝不写盘**：只建 dm 映射、插 mount 行、挂载。任何一格出现 mkfs、
wipefs、pvcreate、dd 都是灾难。这里用静态检查把这条钉死。
"""

import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app", "bin"))

import force_initialize as fi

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


src = io.open(os.path.join(ROOT, "app", "bin", "force_initialize.py"),
              encoding="utf-8").read()
lines = src.split(chr(10))
start = next(i for i, l in enumerate(lines) if l.startswith("def adopt_fnos_space"))
end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("def "))
body = chr(10).join(lines[start:end])

print("== 绝不写盘 ==")
for bad in ("mkfs.", "wipefs", "pvcreate", "vgcreate", "mdadm", "dd ",
            "sgdisk", "parted", "blkdiscard"):
    check("函数体内没有 " + bad, bad not in body)

print()
print("== 只做这三件事 ==")
check("建 dm 映射", "dmsetup" in body and "create" in body)
check("插 mount 行", "_insert_mount_row" in body)
check("挂载", '"mount"' in body)
check("不卸载他人挂载（只有回滚才 umount）",
      body.count("umount") <= 2, body.count("umount"))

print()
print("== 拒绝危险输入 ==")
check("拒绝 LVM 成员盘", "LVM2_member" in body)
check("拒绝 RAID 成员盘", "linux_raid_member" in body)
check("模式与实际文件系统不符时拒绝", "和指定的" in body)
check("已登记过则拒绝", "已经有登记了" in body)
check("已有映射则引导去恢复映射", "恢复映射" in body)

print()
print("== 失败要回滚 ==")
check("定义了 rollback", "def rollback()" in body)
check("异常路径调用 rollback", body.count("rollback()") >= 2, body.count("rollback()"))
check("回滚会删 mount 行", "delete from mount" in body)
check("回滚会移除 dm", '"dmsetup", "remove"' in body)

print()
print("== 文件系统反查表 ==")
check("FNOS_BY_FSTYPE 三种齐全",
      set(fi.FNOS_BY_FSTYPE.values()) == set(fi.FNOS_MODES), fi.FNOS_BY_FSTYPE)
check("xfs -> fnos-xfs", fi.FNOS_BY_FSTYPE.get("xfs") == fi.FNOS_XFS)
check("f2fs -> fnos-f2fs", fi.FNOS_BY_FSTYPE.get("f2fs") == fi.FNOS_F2FS)
check("btrfs -> fnos-btrfs", fi.FNOS_BY_FSTYPE.get("btrfs") == fi.FNOS_BTRFS)

print()
print("== 网关已接线 ==")
gw = io.open(os.path.join(ROOT, "app", "bin", "usb-gateway.py"),
             encoding="utf-8").read()
check("导入了 adopt_fnos_space", "adopt_fnos_space" in gw)
check("有 adopt-space action", '"adopt-space"' in gw)

print()
print("{}/{} passed, {} failed".format(passed, passed, failed))
sys.exit(0 if failed == 0 else 1)