#!/usr/bin/env python3
"""适配表校准必须由用户明确触发，不能是安装/升级时的自动行为。

校准会改写本应用自己的可执行文件。自动跑意味着每次装应用都静默改二进制；
用户要求改为：设置页可手动校准，打开归属开关时动态校准。
"""

import io
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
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


def read(rel):
    return io.open(os.path.join(ROOT, rel), encoding="utf-8").read()


gw = read("app/bin/usb-gateway.py")
js = read("app/www/app.js")
install = read("cmd/install_callback")
upgrade = read("cmd/upgrade_callback")

print("== 安装/升级回调不再自动校准 ==")
check("install_callback 不再调用 patch-allowlist", "patch-allowlist" not in install)
check("upgrade_callback 不再调用 patch-allowlist", "patch-allowlist" not in upgrade)
check("install_callback 不再调用 parser_inject", "parser_inject.py --patch" not in install)
check("upgrade_callback 不再调用 parser_inject", "parser_inject.py --patch" not in upgrade)

check("install_callback 只做只读检查", "--check-allowlist" in install)
check("upgrade_callback 只做只读检查", "--check-allowlist" in upgrade)

pi = read("app/bin/parser_inject.py")
check("有只读比对函数", "def allowlist_state" in pi)
check("CLI 有 --check-allowlist", "--check-allowlist" in pi)
# 只读：allowlist_state 函数体内不能出现写文件调用
ls_body = pi[pi.index("def allowlist_state"):pi.index("def patch_allowlist")]
check("allowlist_state 不写文件", "write_bytes" not in ls_body and "os.replace" not in ls_body)
check("allowlist_state 不 chmod", "chmod" not in ls_body)

check("安装日志会提示哈希变化", "storage.hdl 已变化" in pi)
check("提示里指出了校准入口", "校准适配表" in pi)
print()
print("== 网关提供手动校准入口 ==")
check("有路由常量", "PATCH_ALLOWLIST_ROUTES" in gw)
check("有处理函数", "def patch_allowlist_route" in gw)
check("已分派", "self.patch_allowlist_route(path)" in gw)
check("导入 patch_allowlist", "from parser_inject import patch_allowlist" in gw)

body = gw[gw.index("def patch_allowlist_route"):]
body = body[:body.index("def enable_association")]
check("只接受 POST", 'if self.command != "POST":' in body)
check("校验 CSRF", "compare_digest" in body)
check("限制请求体积", "1024" in body)
check("有磁盘任务时不校准", "磁盘任务正在运行" in body)
check("留审计", 'audit("patch-allowlist")' in body)

print()
print("== 开关时动态校准 ==")
assoc = gw[gw.index("def enable_association"):]
assoc = assoc[:assoc.index("def start_association_job")]
check("不支持时先校准", "calibrate_allowlist()" in assoc)
check("校准后重新取状态", "state = self.backend_state(path)" in assoc)
# 校准必须在 association_supported 判断之内、抛错之前
idx_check = assoc.index('association_supported") is False')
idx_calib = assoc.index("calibrate_allowlist()")
check("校准在支持判断之后执行", idx_calib > idx_check, (idx_check, idx_calib))

print()
print("== 校准会重载后端 ==")
calib = gw[gw.index("def calibrate_allowlist"):]
calib = calib[:calib.index("def patch_allowlist_route")]
check("比较文件是否真被改", "st_mtime_ns" in calib)
check("改过才重载", "backend.reload()" in calib)
check("重载失败有明确报错", "重载后端失败" in calib)

print()
print("== 设置页有手动按钮 ==")
check("归属行有校准按钮", "data-calibrate" in js)
check("按钮文案", "校准适配表" in js)
check("点击已路由", "'[data-calibrate]'" in js)
check("有动作函数", "async function calibrateAllowlist" in js)
check("调用新接口", "'api/patch-allowlist'" in js)
check("不支持时有提示", "需校准适配表" in js)

fn = js[js.index("async function calibrateAllowlist"):]
fn = fn[:fn.index("async function installToolDeps")]
check("改过要提示已更新", "已更新为当前版本" in fn or "data.changed" in fn)
check("未改要说明无需改动", "无需改动" in fn)

print()
print("{}/{} passed, {} failed".format(passed, passed, failed))
sys.exit(0 if failed == 0 else 1)