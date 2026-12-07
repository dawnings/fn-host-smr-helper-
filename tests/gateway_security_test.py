#!/usr/bin/env python3
"""网关暴露面的安全不变量。

这个 socket 前面是 root 级操作（dmsetup、mount、psql），一旦漏掉鉴权就是
本地提权。用静态检查把几条关键性质钉住，避免以后加接口时漏掉。
"""

import io
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GW = os.path.join(ROOT, "app", "bin", "usb-gateway.py")
src = io.open(GW, encoding="utf-8").read()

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


print("== 只监听本地 Unix socket，不占 TCP 端口 ==")
check("没有 AF_INET", "AF_INET" not in src)
check("没有 TCPServer/HTTPServer", "TCPServer" not in src and "HTTPServer" not in src)
check("只有 AF_UNIX", src.count("socket.AF_UNIX") >= 1)

print()
print("== 每个改状态的接口都校验 CSRF ==")
MUTATING = {
    "enable_association": "association-enable",
    "release_empty_mapping": "release-empty-mapping",
    "format_mount_route": "format-mount",
    "reconcile_apply_route": "reconcile-apply",
    "deps_install_route": "deps-install",
    "repair_mapping_route": "repair-mapping",
    "link_policy_route": "link-policy",
}
lines = src.split(chr(10))
for name in MUTATING:
    start = next((i for i, l in enumerate(lines)
                  if l.strip().startswith("def " + name + "(")), None)
    if start is None:
        check(name + " 存在", False)
        continue
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].strip().startswith("def ") and len(lines[i]) - len(lines[i].lstrip()) <= 4),
               len(lines))
    body = chr(10).join(lines[start:end])
    check(name + " 校验 CSRF", "compare_digest" in body)
    check(name + " 拒绝不对的方法", "send_error(405)" in body)

print()
print("== 请求体积有上限，防请求走私 ==")
check("拒绝 Transfer-Encoding", src.count('headers.get("Transfer-Encoding")') >= 5)
check("Content-Length 必须唯一", src.count('get_all("Content-Length", [])') >= 5)
check("有 413 上限", "413" in src and "65536" in src)

print()
print("== 没有命令注入面 ==")
check("没有 shell=True", "shell=True" not in src)
check("没有 os.system", "os.system" not in src)

print()
print("== 只收紧自己的 socket ==")
check("bind 前收紧 umask", "os.umask(0o077)" in src)
check("目标权限是 0600", "ROOT_ONLY_SOCKET_MODE = 0o600" in src)
check("有收紧函数", "def restrict_socket" in src)
check("收紧的是网关 socket", 'restrict_socket(gateway' in src)
# 上游 app.sock 归后端，不能改别人的权限：只允许 describe（只读）。
check("不 chmod 上游 socket", 'restrict_socket(upstream' not in src)
check("不 chmod 上游 socket（reload 里也一样）",
      'restrict_socket(self.upstream' not in src)
check("reload 里只做只读观察", 'describe_socket(self.upstream' in src)
check("有只读观察函数", "def describe_socket" in src)
check("只读观察不改权限", "chmod" not in src[src.index("def describe_socket"):src.index("def peer_credential")])
check("不再继承上游权限", "gateway.chmod(mode)" not in src)

print()
print("== 请求层也校验 uid（权限被改宽时的第二道锁）==")
check("有 peer_allowed", "def peer_allowed" in src)
check("dispatch 先校验", "if not self.peer_allowed():" in src)
check("非 root 返回 403", 'send_error(403, "This socket is root only")' in src)
check("拒绝时留审计", 'audit("denied-nonroot"' in src)
check("有逃生阀", '"allow-nonroot"' in src)

print()
print("== 有对端身份与审计 ==")
check("读取 SO_PEERCRED", "SO_PEERCRED" in src)
check("有 peer_credential", "def peer_credential" in src)
check("setup 记录凭据", "self.peer = peer_credential" in src)
audits = re.findall(r'self\.audit\("([a-z-]+)"\)', src)
for label in MUTATING.values():
    check("审计覆盖 " + label, label in audits, audits)

print()
print("== 仅管理员可写 ==")
check("识别 isadmin 头", "ADMIN_HEADER = \"X-Trim-Isadmin\"" in src)
check("识别 userid 头", "USER_HEADER = \"X-Trim-Userid\"" in src)
check("有 is_admin 解析", "def is_admin" in src)
check("写方法集合完整", all(m in src for m in ['"POST"', '"PUT"', '"DELETE"']))
check("有 admin_allowed", "def admin_allowed" in src)
check("dispatch 在路由前校验", "if not self.admin_allowed():" in src)
check("非管理员写操作 403", "Only administrators may change anything" in src)
check("拒绝时留审计", 'audit("denied-nonadmin"' in src)
check("有逃生阀", '"allow-nonadmin-write"' in src)
# 只读不限制：写方法集合之外直接放行
admin_body = src[src.index("def admin_allowed"):src.index("def peer_allowed")]
check("只读请求不受限", "if self.command not in WRITE_METHODS:\n            return True" in admin_body)
# 缺头必须拒绝，不能当成放行
check("缺头不放行", "is_admin(self.headers)" in admin_body)
check("审计记录用户身份", "user={} role={}" in src)
print()
print("== 关连接，凭据才对得上 ==")
check("close_connection 关闭", "self.close_connection = True" in src)
check("有请求超时", "settimeout(30)" in src)

print()
print("{}/{} passed, {} failed".format(passed, passed, failed))
sys.exit(0 if failed == 0 else 1)