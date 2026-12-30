#!/usr/bin/env python3
"""跨文件一致性检查：同一套存储常量散落在 Python / C / JS 里。

为什么需要这个测试：
  挂载选项、模式清单、mkfs 特性这几样东西分散在四个文件里：
    bin/force_initialize.py    格式化 / 恢复映射
    bin/automount.py           开机挂载
    compat/fnos-mountshim.c    拦截飞牛自己的 mount 命令
    www/app.js                 界面
  改一处漏一处不会报错，只会在运行时表现为「开机后 ACL 坏了」或
  「恢复映射报 NameError」这类难查的问题。实测踩过两次：
    - 恢复映射把 dict 当选项字符串传给 mount；
    - 补了挂载选项却漏了同文件里的 FNOS_FSTYPES 常量。
  所以这里把「必须一致」的部分钉死。
"""

import io
import os
import re
import sys

CHR10 = chr(10)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")
sys.path.insert(0, os.path.join(APP, "bin"))

passed = 0
failed = 0


def check(name, condition, detail=""):
    global passed, failed
    if condition:
        passed += 1
        print("PASS " + name)
    else:
        failed += 1
        print("FAIL " + name + ("  " + detail if detail else ""))


def read(path):
    return io.open(os.path.join(APP, path), encoding="utf-8").read()


import force_initialize as fi
import automount as am
import reconcile as rc

print("== 挂载选项三处一致 ==")
check("force_initialize 与 automount 的挂载选项相同",
      fi.FNOS_MOUNT_OPTIONS == am.FNOS_MOUNT_OPTIONS,
      repr(fi.FNOS_MOUNT_OPTIONS) + " vs " + repr(am.FNOS_MOUNT_OPTIONS))

for mode in fi.FNOS_MODES:
    opts = fi.FNOS_MOUNT_OPTIONS.get(mode, "")
    if fi.FNOS_FSTYPES.get(mode) == "btrfs":
        # btrfs 的配额走 qgroups，挂 prjquota 没有意义；它需要的是 trimacl。
        check(mode + " 的挂载选项带 trimacl", "trimacl" in opts, opts)
        check(mode + " 的挂载选项不带 prjquota", "prjquota" not in opts, opts)
    else:
        check(mode + " 的挂载选项带 prjquota", "prjquota" in opts, opts)

check("XFS 挂载选项不带 noquota",
      "noquota" not in fi.FNOS_MOUNT_OPTIONS[fi.FNOS_XFS],
      fi.FNOS_MOUNT_OPTIONS[fi.FNOS_XFS])
check("F2FS 挂载选项保留 mode=lfs",
      "mode=lfs" in fi.FNOS_MOUNT_OPTIONS[fi.FNOS_F2FS],
      fi.FNOS_MOUNT_OPTIONS[fi.FNOS_F2FS])

shim = read("compat/fnos-mountshim.c")
check("shim 的基础选项与 Python 一致（prjquota）",
      'SHIM_OPT_BASE = "prjquota"' in shim)
check("shim 没有把 noquota 当实际选项",
      'SHIM_OPT_BASE = "noquota"' not in shim)
check("shim 的区带选项与 Python 一致（max_open_zones=128）",
      'SHIM_OPT_ZONED = "max_open_zones=128"' in shim)

print()
print("== 模式清单一致 ==")
check("force_initialize 与 automount 的 FNOS_MODES 相同",
      set(fi.FNOS_MODES) == set(am.FNOS_MODES),
      repr(fi.FNOS_MODES) + " vs " + repr(am.FNOS_MODES))
check("reconcile 认得全部 FNOS 模式",
      set(fi.FNOS_MODES) <= set(rc.KNOWN_MODES), repr(rc.KNOWN_MODES))
check("force_initialize 与 automount 的 fstype 映射相同",
      fi.FNOS_FSTYPES == am.FNOS_FSTYPES,
      repr(fi.FNOS_FSTYPES) + " vs " + repr(am.FNOS_FSTYPES))

app_js = read("www/app.js")
for mode in fi.FNOS_MODES:
    check("app.js 认得模式 " + mode, ("'" + mode + "'") in app_js)

print()
print("== f2fs 的 project_quota 特性 ==")
check("F2FS_FEATURES 含 project_quota",
      "project_quota" in fi.F2FS_FEATURES, fi.F2FS_FEATURES)
check("F2FS_FEATURES 含 extra_attr",
      "extra_attr" in fi.F2FS_FEATURES, fi.F2FS_FEATURES)

force_src = read("bin/force_initialize.py")
for mode in (fi.F2FS_ZONED, fi.BARE_FSTYPES[fi.FNOS_FSTYPES[fi.FNOS_F2FS]]):
    command = fi._mkfs_command(mode, "test-device")
    check("区带 F2FS 命令带特性参数", "-m" in command and fi.F2FS_FEATURES in command, repr(command))
check("普通 F2FS 不带区带参数", "-m" not in fi._mkfs_command("f2fs", "test-device"))

print()
print("== 挂载调用点不得把 dict 当字符串 ==")
bad = []
for path, label in (("bin/force_initialize.py", "force_initialize"),
                    ("bin/automount.py", "automount")):
    for number, line in enumerate(read(path).splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        # 出现 FNOS_MOUNT_OPTIONS 但既没下标也没 .get，就是把 dict 当字符串用了
        used_as_string = ("FNOS_MOUNT_OPTIONS" in line
                          and "FNOS_MOUNT_OPTIONS[" not in line
                          and "FNOS_MOUNT_OPTIONS.get" not in line
                          and "FNOS_MOUNT_OPTIONS =" not in line
                          and not stripped.startswith("#"))
        if used_as_string:
            bad.append("{}:{} {}".format(label, number, stripped))
check("没有地方直接把 FNOS_MOUNT_OPTIONS 当字符串用", not bad, "; ".join(bad))

print()
print("== 不得只认单一 FNOS 模式 ==")
# 踩过四次：release / teardown / records / mount_external 都写过
# "if mode == FNOS_XFS"，于是 fnos-f2fs 的拆除、清理、归属、挂载全部失效，
# 且不会有任何报错提示。所有模式判断都必须用 in FNOS_MODES。
single_mode = []
for path in ("bin/force_initialize.py", "bin/automount.py", "bin/reconcile.py"):
    for number, line in enumerate(read(path).splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if "== FNOS_XFS" in line or "!= FNOS_XFS" in line:
            single_mode.append("{}:{} {}".format(path, number, stripped))
        if "=== FNOS_XFS" in line:
            single_mode.append("{}:{} {}".format(path, number, stripped))
check("没有只认 FNOS_XFS 的模式判断", not single_mode, "; ".join(single_mode))

print()
print("== 外置区带卷的挂载选项 ==")
check("force_initialize 的 BARE_MOUNT_OPTIONS 含 xfs-zoned",
      "xfs-zoned" in fi.BARE_MOUNT_OPTIONS)
check("force_initialize 的 BARE_MOUNT_OPTIONS 含 f2fs-zoned",
      "f2fs-zoned" in fi.BARE_MOUNT_OPTIONS)
check("automount 与 force_initialize 的 BARE_MOUNT_OPTIONS 相同",
      fi.BARE_MOUNT_OPTIONS == am.BARE_MOUNT_OPTIONS,
      repr(fi.BARE_MOUNT_OPTIONS) + " vs " + repr(am.BARE_MOUNT_OPTIONS))
check("xfs-zoned 带 max_open_zones",
      "max_open_zones" in fi.BARE_MOUNT_OPTIONS.get("xfs-zoned", ""),
      fi.BARE_MOUNT_OPTIONS.get("xfs-zoned", ""))
check("f2fs-zoned 带 mode=lfs",
      "mode=lfs" in fi.BARE_MOUNT_OPTIONS.get("f2fs-zoned", ""),
      fi.BARE_MOUNT_OPTIONS.get("f2fs-zoned", ""))

# 每个 mount -t 调用都必须带选项。踩过：外置卷三处挂载点全裸调 mount，
# 开发机上看着有 max_open_zones（旧版本挂的），重启就退化。
no_option = []
for path in ("bin/force_initialize.py", "bin/automount.py"):
    lines = read(path).splitlines()
    for number, line in enumerate(lines, 1):
        if 'mount", "-t"' not in line:
            continue
        window = CHR10.join(lines[number - 1:number + 2])
        if "extra" not in window and "FNOS_MOUNT_OPTIONS" not in window:
            no_option.append("{}:{}".format(path, number))
check("每个 mount -t 调用都带挂载选项", not no_option, ", ".join(no_option))

print()
print("== pvs 注入覆盖全部 FNOS 模式 ==")
decoy = read("bin/pvs_decoy.py")
for mode in fi.FNOS_MODES:
    check("pvs_decoy 覆盖 " + mode,
          ("'" + mode + "'") in decoy or ('"' + mode + '"') in decoy)


# 状态表里出现的每个动作类型都必须有处理函数，否则界面上是一个点了没反应的
# 按钮。「恢复为飞牛空间」这类新入口最容易漏接线。
import re as _re
_js = open('app/www/app.js', encoding='utf-8').read()
_types = sorted(set(_re.findall(r"type: '([a-z-]+)'", _js)))
_dispatch = _js[_js.index('async function runDiskAction'):]
_dispatch = _dispatch[:_dispatch.index('function unmountFailure')]
_handled = set(_re.findall(r"type === '([a-z-]+)'", _dispatch))
_pair = _re.findall(r"\['([a-z-]+)', '([a-z-]+)'\]\.includes\(type\)", _dispatch)
if _pair:
    _handled |= set(_pair[0])
_detail_like = {'detail', 'service', 'policy'}
_missing = [t for t in _types if t not in _handled and t not in _detail_like]
check('状态表里的动作类型都有处理函数', not _missing, _missing)


# apiFetch 不能把「业务状态 ok:false」当成请求失败。deps-status 的 ok 表示
# 工具是否全部就绪，缺工具时是 false 但响应完全正常；一律抛错会让界面显示
# 「请求失败（HTTP 200）」，把可用的报告丢掉。
_js2 = open('app/www/app.js', encoding='utf-8').read()
check('ok:false 只在带 error 时才抛错',
      'data.ok === false && data.error' in _js2)
check('apiFetch 仍按 HTTP 状态抛错', '!response.ok ||' in _js2)

print()
print("{}/{} passed, {} failed".format(passed, passed, failed))
sys.exit(0 if failed == 0 else 1)
