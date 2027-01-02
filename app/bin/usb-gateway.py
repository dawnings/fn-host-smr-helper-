#!/usr/bin/env python3
"""Serve the USB scan and forward the existing UI/API to the SATA backend."""

import argparse
import hmac
import http.client
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import stat
import subprocess
import time
from threading import RLock
from urllib.parse import parse_qs, urlsplit

# Unix socket 没有网络层的身份，getpeereid 那一套在 Linux 上要走 SO_PEERCRED。
# 拿到的 uid/gid/pid 用来做审计日志：这个 socket 的前面是 root 权限的磁盘操作，
# 「谁调用的」必须留痕，否则出事后无法回溯。
SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)


# 本应用自己的 socket 前面是 root 级操作（dmsetup、mount、psql、apt），只允许
# root 连接。权限和请求层两道都做：权限被误改时 SO_PEERCRED 那一道还能拦住。
#
# 上游 app.sock 由后端自己创建，权限归它，本应用只读不改 —— 见
# describe_socket()。
ROOT_ONLY_SOCKET_MODE = 0o600


def restrict_socket(path, label):
    """Make a socket root-only and say what actually happened."""
    try:
        path.chmod(ROOT_ONLY_SOCKET_MODE)
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as error:
        print("无法收紧 {} 的权限：{}".format(label, error), flush=True)
        return
    print("{} {} 权限 {:04o}".format(label, path, mode), flush=True)


def describe_socket(path, label):
    """Report a socket file mode without touching it.

    app.sock 是后端自己建的，权限归它 —— 我们不改别人的东西，但要把它的
    实际状态记进日志：如果它世界可写，本机任何用户都能绕开网关直接连上游，
    这条信息必须让运维看见。
    """
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError as error:
        print("读不到 {} 的权限：{}".format(label, error), flush=True)
        return
    if mode & 0o007:
        print("提示：{} {} 权限 {:04o}，其他用户可写。它不由本应用创建，"
              "本应用不改它；如需收紧请在上游处理。"
              .format(label, path, mode), flush=True)
    else:
        print("{} {} 权限 {:04o}（其他用户不可写）。".format(label, path, mode),
              flush=True)


# 飞牛门户在转发前注入的身份头（从生产后端的二进制里取到的确切名字）：
# x-trim-isadmin 取值 true/1 表示当前登录用户是管理员，x-trim-userid 是用户 id。
# 磁盘操作全是管理员级别的动作，所以写操作要求 isadmin，只读不限制。
ADMIN_HEADER = "X-Trim-Isadmin"
USER_HEADER = "X-Trim-Userid"
ADMIN_VALUES = {"true", "1", "yes"}
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def is_admin(headers):
    """Whether the portal says the caller is an administrator."""
    value = (headers.get(ADMIN_HEADER) or "").strip().lower()
    return value in ADMIN_VALUES


def peer_credential(sock):
    """Return (uid, gid, pid) of the process on the other end, or None."""
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, SO_PEERCRED, 12)
    except (OSError, AttributeError):
        return None
    import struct
    try:
        pid, uid, gid = struct.unpack("3i", raw)
    except struct.error:
        return None
    return uid, gid, pid


from scan import scan
from native_registry import rebuild
import link_policy
from release_empty_vg import release_empty_vg
from automount import status as automount_status
import reconcile
from force_initialize import (initialize as force_initialize, inventory, remove_mapping,
                              format_options as format_options,
                              mount_external as format_mount,
                              adopt_external,
                              adopt_fnos_space,
                              adopt_candidates,
                              release_fnos_xfs as release_fnos_volume,
                              remount_volume,
                              MODE_INFO as FORMAT_MODE_INFO)
from zoned_status import mappings, reclaim
from ahci_abi import probe as probe_ahci
import boot_identify
from port_identify import identify, ports
from repair_mapping import repair as repair_mapping, status as mapping_status
import deps
from parser_inject import patch_allowlist


# fnOS 把 /app/<包名> 原样带到 socket 上，而预编译后端只认编译期写死的
# /app/smr-manager。前缀统一在这里剥掉，包名怎么改都不用动二进制。
def strip_gateway_prefix(path, appname):
    segments = [part for part in path.split("/") if part]
    if len(segments) >= 2 and segments[0] == "app":
        segments = segments[2:]
    elif segments and segments[0] == appname:
        segments = segments[1:]
    return "/" + "/".join(segments) if segments else "/"


HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "proxy-connection",
}
ZONED_ROUTES = {"/api/zoned-status", "/app/com-dawnings-hm-smr-helper/api/zoned-status"}
REGISTRY_ROUTES = {"/api/native-registry", "/app/com-dawnings-hm-smr-helper/api/native-registry"}
ASSOCIATION_ROUTES = {"/api/association-enable", "/app/com-dawnings-hm-smr-helper/api/association-enable"}
PORT_ROUTES = {"/api/port-identify", "/app/com-dawnings-hm-smr-helper/api/port-identify"}
USB_ROUTES = {"/api/usb-scan", "/app/com-dawnings-hm-smr-helper/api/usb-scan"}
RELEASE_ROUTES = {"/api/release-empty-vg", "/app/com-dawnings-hm-smr-helper/api/release-empty-vg"}
INITIALIZE_ROUTES = {"/api/initialize-selected", "/app/com-dawnings-hm-smr-helper/api/initialize-selected"}
REPAIR_ROUTES = {"/api/repair-mapping", "/app/com-dawnings-hm-smr-helper/api/repair-mapping"}
LINK_ROUTES = {"/api/link-policy", "/app/com-dawnings-hm-smr-helper/api/link-policy"}
FORMAT_ROUTES = {"/api/format-options", "/app/com-dawnings-hm-smr-helper/api/format-options"}
FORMAT_MOUNT_ROUTES = {"/api/format-mount", "/app/com-dawnings-hm-smr-helper/api/format-mount"}
AUTOMOUNT_ROUTES = {"/api/automount-status", "/app/com-dawnings-hm-smr-helper/api/automount-status"}
RECONCILE_STATUS_ROUTES = {"/api/reconcile-status", "/app/com-dawnings-hm-smr-helper/api/reconcile-status"}
# 重装系统后有哪些盘可以「恢复为飞牛空间」——只读查询，不建映射不挂载。
ADOPT_CANDIDATES_ROUTES = {"/api/adopt-candidates",
                           "/app/com-dawnings-hm-smr-helper/api/adopt-candidates"}
# 手动校准后端二进制里的 storage.hdl 适配表（设置页按钮）。
PATCH_ALLOWLIST_ROUTES = {"/api/patch-allowlist",
                          "/app/com-dawnings-hm-smr-helper/api/patch-allowlist"}
RECONCILE_APPLY_ROUTES = {"/api/reconcile-apply", "/app/com-dawnings-hm-smr-helper/api/reconcile-apply"}
DEPS_STATUS_ROUTES = {"/api/deps-status", "/app/com-dawnings-hm-smr-helper/api/deps-status"}
DEPS_LOG_ROUTES = {"/api/deps-log", "/app/com-dawnings-hm-smr-helper/api/deps-log"}
DEPS_INSTALL_ROUTES = {"/api/deps-install", "/app/com-dawnings-hm-smr-helper/api/deps-install"}

# Only one dependency install at a time.  A source build can take ten minutes,
# and two concurrent apt runs would fight over dpkg's lock.
DEPS_INSTALL_LOCK = RLock()

# Every path this gateway answers itself instead of proxying to the SATA
# backend.  Kept in one place so the package checks can diff it against the
# routes the UI actually calls.
ROUTES = (ZONED_ROUTES | REGISTRY_ROUTES | ASSOCIATION_ROUTES | PORT_ROUTES |
          USB_ROUTES | RELEASE_ROUTES | INITIALIZE_ROUTES | REPAIR_ROUTES |
          LINK_ROUTES | FORMAT_ROUTES | FORMAT_MOUNT_ROUTES |
          AUTOMOUNT_ROUTES | RECONCILE_STATUS_ROUTES | RECONCILE_APPLY_ROUTES |
          DEPS_STATUS_ROUTES | DEPS_INSTALL_ROUTES)


def link_error_status(error):
    """Expected rejections answer 409; possible loss of kernel protection 500.

    link_policy marks a failure that left smr_policy unloaded with critical=True:
    that is not a 4xx, the box needs attention.
    """
    if getattr(error, "critical", False):
        return 500
    if isinstance(error, (ValueError, OSError, http.client.HTTPException)):
        return 409
    if type(error).__name__ in ("PolicyError", "ModuleUnavailable"):
        return 409
    return 500


def format_options_fallback(reason):
    """Describe every mode as unavailable so the dialog can still render.

    The mode list, labels and warnings come from force_initialize, so a probe
    failure degrades to "everything disabled, here is why" instead of an empty
    page or a missing endpoint.
    """
    modes = []
    for mode, info in FORMAT_MODE_INFO.items():
        modes.append({"id": mode, "ordinary": info.get("ordinary", False), "label": info["label"], "desc": info["desc"],
                      "perf": info["perf"], "warning": info["warning"],
                      "available": False, "reason": reason,
                      "tool": info["tool"], "tool_path": "", "tool_version": ""})
    return {"modes": modes, "recommended": "", "error": reason}


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout=30):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


class Gateway(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, gateway, upstream, sysfs, root, var, backend):
        self.upstream = upstream
        self.sysfs = sysfs
        self.root = root
        self.var = var
        self.backend = backend
        super().__init__(str(gateway), Handler)


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(30)
        # 必须在 accept 之后立刻取：SO_PEERCRED 只在连接存活时有效。
        self.peer = peer_credential(self.request)
        # 越来越懒的服务：keep-alive 关闭，一个连接一个请求，凭据才对得上。
        self.close_connection = True
        super().setup()

    def address_string(self):
        return "fnOS gateway"

    def log_request(self, code="-", size="-"):
        pass

    def audit(self, action, detail=""):
        """Record who asked for a privileged operation.

        The socket front-ends root-level work (dmsetup, mount, psql).  Without
        this line there is no way to tell afterwards whether a change came from
        the fnOS web tier or from some other local process.
        """
        uid, gid, pid = self.peer if self.peer else ("?", "?", "?")
        # 门户注入的登录用户：要知道是哪个人点的，不只是哪个进程。
        user = (self.headers.get(USER_HEADER) or "-").strip() or "-"
        role = "admin" if is_admin(self.headers) else "user"
        print("audit: action={} user={} role={} uid={} gid={} pid={} {}".format(
            action, user, role, uid, gid, pid, detail), flush=True)

    def admin_allowed(self):
        """Only administrators may write.

        飞牛门户会在转发的每个请求上注入 X-Trim-Isadmin / X-Trim-Userid。写操作
        全是管理员级别的（格式化、挂载、重建映射、装依赖），所以要求 isadmin。
        只读请求不限制，普通用户仍然能看状态。

        两种情况都拒绝，没有「缺头就放行」：
          - 头存在但不是管理员值；
          - 头缺失。fnOS 每个代理请求都会带，缺了说明不是从门户来的。

        逃生阀：飞牛版本差异导致门户不注入时，界面会完全无法保存。放一个
        allow-nonadmin-write 标记文件可以临时放行，并逐条告警。
        """
        if self.command not in WRITE_METHODS:
            return True
        if is_admin(self.headers):
            return True
        if (self.server.var / "allow-nonadmin-write").exists():
            print("警告：{} 以非管理员身份尝试写操作，因存在 allow-nonadmin-write "
                  "标记而放行。".format(self.address_string()), flush=True)
            return True
        self.audit("denied-nonadmin", "method={} path={}".format(
            self.command, urlsplit(self.path).path))
        return False

    def peer_allowed(self):
        """Only root may drive this socket.

        The socket fronts dmsetup/mount/psql/apt as root, so an unprivileged
        caller would be a local privilege escalation.  The file mode already
        says 0600; this is the second lock for the case where something widens
        it later.  If the platform cannot report peer credentials, fall back to
        the file mode alone rather than locking the UI out.
        """
        if self.peer is None:
            return True
        uid = self.peer[0]
        if uid == 0:
            return True
        # 逃生阀：飞牛 Web 层如果不是以 root 连接，管理员可以在应用数据目录
        # 里放一个 allow-nonroot 标记文件，避免整个界面被锁死。
        if (self.server.var / "allow-nonroot").exists():
            print("警告：{} 以 uid={} 连接到 root-only socket，因存在"
                  " allow-nonroot 标记而放行。".format(self.address_string(), uid),
                  flush=True)
            return True
        self.audit("denied-nonroot", "uid={}".format(uid))
        return False

    def do_GET(self):
        self.dispatch()

    def do_HEAD(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def dispatch(self):
        if not self.peer_allowed():
            self.send_error(403, "This socket is root only")
            return
        if not self.admin_allowed():
            self.send_error(403, "Only administrators may change anything")
            return
        path = urlsplit(self.path).path
        raw = self.path
        path = strip_gateway_prefix(path, self.server.root.name)
        query = urlsplit(raw).query
        self.path = path + ("?" + query if query else "")
        if path in ASSOCIATION_ROUTES:
            self.enable_association(path)
            return
        if path in RELEASE_ROUTES:
            self.release_empty_mapping(path)
            return
        if path in INITIALIZE_ROUTES:
            self.initialize_selected(path)
            return
        if path in REPAIR_ROUTES:
            self.repair_mapping_route(path)
            return
        if path in LINK_ROUTES:
            self.link_policy_route(path)
            return
        if path in FORMAT_ROUTES:
            self.format_options_route(path)
            return
        if path in FORMAT_MOUNT_ROUTES:
            self.format_mount_route(path)
            return
        if path in AUTOMOUNT_ROUTES:
            self.automount_status_route(path)
            return
        if path in RECONCILE_STATUS_ROUTES:
            self.reconcile_status_route(path)
            return
        if path in ADOPT_CANDIDATES_ROUTES:
            self.adopt_candidates_route(path)
            return
        if path in PATCH_ALLOWLIST_ROUTES:
            self.patch_allowlist_route(path)
            return
        if path in RECONCILE_APPLY_ROUTES:
            self.reconcile_apply_route(path)
            return
        if path in DEPS_STATUS_ROUTES:
            self.deps_status_route(path)
            return
        if path in DEPS_LOG_ROUTES:
            self.deps_log_route(path)
            return
        if path in DEPS_INSTALL_ROUTES:
            self.deps_install_route(path)
            return
        if path in PORT_ROUTES | REGISTRY_ROUTES | ZONED_ROUTES:
            self.port_identify(path)
            return
        if path in USB_ROUTES:
            if self.command not in {"GET", "HEAD"}:
                self.send_error(405)
                return
            try:
                result = scan(self.server.sysfs)
                status = 200
            except (OSError, ValueError) as error:
                result = {"error": str(error)}
                status = 503
            body = json.dumps(result, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(body)
            return
        with self.server.backend.lock:
            self.forward()

    def calibrate_allowlist(self):
        """把后端二进制里的 storage.hdl 适配表校准到当前安装的版本。

        patch_allowlist 是原地替换二进制文件（同长度、有 .bak 备份）。正在运行的
        后端仍然映射着旧 inode，所以文件真被改过时必须重载后端才生效 —— 否则
        association_supported 还是旧值，开关照样打不开。

        返回 (ok, message, changed)。
        """
        binary = self.server.root / "bin" / "smr-manager"
        try:
            before = binary.stat().st_mtime_ns
        except OSError:
            before = None
        ok, message = patch_allowlist(str(binary))
        if not ok:
            return False, message, False
        try:
            changed = binary.stat().st_mtime_ns != before
        except OSError:
            changed = False
        if changed:
            try:
                self.server.backend.reload()
            except (RuntimeError, OSError) as error:
                return False, "适配表已更新，但重载后端失败：{}".format(error), True
        return True, message, changed

    def patch_allowlist_route(self, path):
        """手动校准适配表（设置页按钮）。需要 CSRF，写操作因此要求管理员。"""
        if self.command != "POST":
            self.send_error(405)
            return
        self.audit("patch-allowlist")
        status, data = 200, {"ok": False, "error": "校准失败。"}
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
                raise ValueError("请求长度无效。")
            length = int(lengths[0])
            if not 0 <= length <= 1024:
                raise ValueError("请求长度无效。")
            if length:
                if not isinstance(json.loads(self.rfile.read(length)), dict):
                    raise ValueError("请求格式无效。")
            with self.server.backend.lock:
                state = self.backend_state(path)
                token = state.get("csrf")
                supplied = self.headers.get("X-CSRF-Token", "")
                if not isinstance(token, str) or not token or not hmac.compare_digest(
                        token.encode(), supplied.encode()):
                    self.send_error(403)
                    return
                if (state.get("job") or {}).get("status") == "running":
                    raise ValueError("有磁盘任务正在运行，请等待完成。")
                ok, message, changed = self.calibrate_allowlist()
                fresh = self.backend_state(path) if ok else {}
            if not ok:
                status, data = 409, {"ok": False, "error": message, "changed": False}
            else:
                data = {"ok": True, "changed": changed, "message": message,
                        "association_supported":
                            (fresh.get("association_supported") is not False)}
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError,
                http.client.HTTPException) as error:
            status, data = 409, {"ok": False, "error": str(error)}
        self._send_json(status, data)

    def enable_association(self, path):
        if self.command != "POST":
            self.send_error(405)
            return
        self.audit("association-enable")
        if (self.headers.get("Transfer-Encoding") or
                self.headers.get_all("Content-Length", []) != ["0"]):
            self.send_error(400)
            return
        try:
            with self.server.backend.lock:
                state = self.backend_state(path)
                token = state.get("csrf")
                supplied = self.headers.get("X-CSRF-Token", "")
                if not isinstance(token, str) or not token or not hmac.compare_digest(
                        token.encode(), supplied.encode()):
                    raise PermissionError("Invalid CSRF token")
                if state.get("association_supported") is False:
                    # 适配表过期是「不支持」最常见的原因（飞牛换了 storage.hdl）。
                    # 开关动作本身就是校准时机：先就地校准、重载后端，再判一次。
                    # 不做成安装/升级时的自动行为 —— 改自己的二进制应该由用户
                    # 明确触发，要么点开关，要么点设置页的按钮。
                    fixed, why, _changed = self.calibrate_allowlist()
                    if fixed:
                        state = self.backend_state(path)
                        if state.get("association_supported") is not False:
                            why = ""
                    if state.get("association_supported") is False:
                        detail = ("（校准适配表未解决：{}）".format(why) if why
                                  else "，校准适配表后仍不可用")
                        raise ValueError("当前飞牛版本不支持硬盘归属" + detail + "。")
                if (state.get("job") or {}).get("status") == "running":
                    raise ValueError("有磁盘任务正在运行，请等待完成。")
                marker = self.server.var / "association.enabled"
                if marker.exists():
                    raise ValueError("硬盘归属已开启，请刷新服务状态。")
                self.start_association_job(path, supplied)
                deadline = time.monotonic() + 20
                while True:
                    job = self.backend_state(path).get("job") or {}
                    if job.get("status") == "failed":
                        raise ValueError(job.get("output") or "硬盘归属开启失败。")
                    if job.get("status") == "done" and marker.is_file():
                        break
                    if time.monotonic() >= deadline:
                        raise ValueError("未能确认硬盘归属已开启，未安排重启。请刷新服务状态。")
                    time.sleep(0.25)
                result = subprocess.run([
                    "systemd-run", "--unit=smr-manager-restart-trim", "--collect",
                    "--on-active=3s", "/usr/bin/systemctl", "restart", "trim_main.service",
                ], check=False, capture_output=True, text=True, timeout=5)
                if result.returncode:
                    print(result.stderr.strip(), flush=True)
                    raise ValueError("硬盘归属已开启，但未能安排重启 trim_main。")
            status, data = 202, {"restart_queued": True}
        except PermissionError:
            self.send_error(403)
            return
        except (OSError, http.client.HTTPException, subprocess.SubprocessError, ValueError) as error:
            status, data = 409, {"error": str(error)}
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def start_association_job(self, path, token):
        headers = {key: value for key, value in self.headers.items()
                   if key.lower() not in HOP_HEADERS | {"content-length", "x-csrf-token", "content-type"}}
        headers.update({"X-CSRF-Token": token, "Content-Type": "application/json"})
        body = json.dumps({"action": "service", "feature": "association", "enabled": True})
        connection = UnixHTTPConnection(self.server.upstream)
        try:
            connection.request("POST", path.rsplit("/", 1)[0] + "/action", body, headers)
            response = connection.getresponse()
            response.read()
            if not 200 <= response.status < 300:
                raise ValueError(f"后端拒绝开启硬盘归属（HTTP {response.status}）。")
        finally:
            connection.close()

    def port_identify(self, path):
        if self.command not in {"GET", "POST"}:
            self.send_error(405)
            return
        if self.command == "POST" and path in REGISTRY_ROUTES:
            # Starting dm-zoned targets and waiting for LVM/Btrfs probing can
            # legitimately take over the generic request timeout.
            self.connection.settimeout(180)
        try:
            with self.server.backend.lock:
                state = self.backend_state(path)
            token = state.get("csrf")
        except PermissionError:
            self.send_error(403)
            return
        except (OSError, ValueError, http.client.HTTPException):
            self.send_error(502, "SATA backend unavailable")
            return
        if not isinstance(token, str) or not token:
            self.send_error(403)
            return

        status = 200
        try:
            if self.command == "GET":
                if path in ZONED_ROUTES:
                    data = {"disks": mappings(self.server.var)}
                elif path in REGISTRY_ROUTES:
                    data = {"records": rebuild(self.server.var, root=self.server.root)}
                else:
                    data = {"ports": ports(self.server.sysfs),
                            "abi": probe_ahci(self.server.root, self.server.var, self.server.sysfs)}
            else:
                supplied = self.headers.get("X-CSRF-Token", "")
                if not hmac.compare_digest(token.encode(), supplied.encode()):
                    self.send_error(403)
                    return
                lengths = self.headers.get_all("Content-Length", [])
                if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
                    raise ValueError("请求长度无效。")
                length = int(lengths[0])
                if not 0 < length <= (65536 if path in REGISTRY_ROUTES else 1024):
                    raise ValueError("请求长度无效。")
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("请选择 SATA 端口。")
                if path in ZONED_ROUTES:
                    data = {"mapping": reclaim(self.server.var, payload.get("serial"))}
                elif path in REGISTRY_ROUTES:
                    expected = payload.get("records")
                    if not isinstance(expected, list):
                        raise ValueError("请先预览待重建的登记。")
                    with self.server.backend.lock:
                        state = self.backend_state(path)
                        fresh_token = state.get("csrf")
                        if not isinstance(fresh_token, str) or not hmac.compare_digest(
                                fresh_token.encode(), supplied.encode()):
                            self.send_error(403)
                            return
                        if (state.get("job") or {}).get("status") == "running":
                            raise ValueError("有磁盘任务正在运行，请等待完成。")
                        records = rebuild(self.server.var, expected, root=self.server.root)
                        try:
                            self.server.backend.reload()
                            saved = (self.backend_state(path).get("config") or {}).get("disks", [])
                            if not all(record in saved for record in records):
                                raise ValueError("后端尚未读到全部登记")
                        except (RuntimeError, OSError, ValueError, http.client.HTTPException) as error:
                            raise ValueError(f"登记已保存，但后端重载验证失败：{error}") from error
                        data = {"records": records}
                else:
                    data = identify(self.server.root, self.server.var,
                                    self.server.sysfs, payload.get("port"))
                boot_identify.remember(self.server.var, self.server.sysfs)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"Port identification: {error}", flush=True)
            status, data = 409, {"error": str(error)}
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def release_empty_mapping(self, path):
        if self.command != "POST":
            self.send_error(405)
            return
        self.audit("release-empty-mapping")
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
                raise ValueError("请求长度无效。")
            length = int(lengths[0])
            if not 0 < length <= 1024:
                raise ValueError("请求长度无效。")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("请求格式无效。")
            with self.server.backend.lock:
                state = self.backend_state(path)
                token = state.get("csrf")
                supplied = self.headers.get("X-CSRF-Token", "")
                if not isinstance(token, str) or not token or not hmac.compare_digest(
                        token.encode(), supplied.encode()):
                    self.send_error(403)
                    return
                if (state.get("job") or {}).get("status") == "running":
                    raise ValueError("有磁盘任务正在运行，请等待完成。")
                message = release_empty_vg(self.server.var, payload.get("serial"))
            data = {"handled": message is not None, "message": message or ""}
            status = 200
        except PermissionError:
            self.send_error(403)
            return
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, http.client.HTTPException) as error:
            status, data = 409, {"error": str(error)}
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def initialize_selected(self, path):
        if self.command != "POST":
            self.send_error(405)
            return
        # Formatting can take much longer than the normal API read timeout.
        self.connection.settimeout(3600)
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
                raise ValueError("请求长度无效。")
            length = int(lengths[0])
            if not 0 < length <= 4096:
                raise ValueError("请求长度无效。")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("请求格式无效。")
            with self.server.backend.lock:
                state = self.backend_state(path)
                token = state.get("csrf")
                supplied = self.headers.get("X-CSRF-Token", "")
                if not isinstance(token, str) or not token or not hmac.compare_digest(
                        token.encode(), supplied.encode()):
                    self.send_error(403)
                    return
                result = force_initialize(
                    self.server.var, self.server.root,
                    payload.get("serial"), payload.get("device"),
                    payload.get("model") or "Host-SMR", payload.get("mode"),
                    payload.get("confirm"), payload.get("mount_name"),
                    confirmed_mounts=payload.get("confirmed_mounts"),
                )
                reload_error = ""
                try:
                    self.server.backend.reload()
                except (RuntimeError, OSError) as error:
                    reload_error = str(error)
                if reload_error:
                    result["message"] += f"（后端刷新失败：{reload_error}）"
            status, data = 200, result
        except PermissionError:
            self.send_error(403)
            return
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError,
                http.client.HTTPException) as error:
            status, data = 409, {"error": str(error)}
        except Exception as error:
            # Formatting drives destructive disk steps: never answer with an
            # empty body, the page has to be able to say what went wrong.
            print("Initialize selected failed: {!r}".format(error), flush=True)
            status, data = 500, {"error": "格式化失败：{}".format(error)}
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def format_options_route(self, path):
        """Report which formatting modes this machine can create right now.

        GET only.  The probe only runs mkfs --version, so it never touches a
        disk and does not need the SATA backend: the dialog stays usable while
        the backend is restarting.  A probe failure is still answered as JSON
        with every mode disabled, because a blank dialog would leave the user
        unable to tell why nothing can be selected.
        """
        if self.command not in {"GET", "HEAD"}:
            self.send_error(405)
            return
        status = 200
        try:
            data = format_options()
        except Exception as error:
            print("Format options: {!r}".format(error), flush=True)
            status = 500
            data = format_options_fallback("读取格式化能力失败：{}".format(error))
        body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)

    def format_mount_route(self, path):
        """Mount, unmount or release an app-managed volume.

        action=mount|unmount handles the /vol00 bare-zoned volumes;
        action=release turns a fnos-xfs storage space back into a plain disk
        (delete our mount row, lazy unmount, drop the dm mapping, forget it).

        The compiled backend mounts dm-zoned + Btrfs only, so an xfs-zoned or
        zonefs volume has to be mounted here or not at all. Every failure is
        answered as JSON: the page has to be able to say why a disk stays
        unmounted.
        """
        if self.command != "POST":
            self.send_error(405)
            return
        self.audit("format-mount")
        self.connection.settimeout(300)
        status, data = 200, {"ok": False, "error": "挂载请求处理失败。"}
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
                raise ValueError("请求长度无效。")
            length = int(lengths[0])
            if not 0 < length <= 1024:
                raise ValueError("请求长度无效。")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("请求格式无效。")
            with self.server.backend.lock:
                state = self.backend_state(path)
                token = state.get("csrf")
                supplied = self.headers.get("X-CSRF-Token", "")
                if not isinstance(token, str) or not token or not hmac.compare_digest(
                        token.encode(), supplied.encode()):
                    self.send_error(403)
                    return
                if (state.get("job") or {}).get("status") == "running":
                    raise ValueError("有磁盘任务正在运行，请等待完成。")
                action = str(payload.get("action") or "mount")
                if action == "remove-mapping":
                    data = remove_mapping(self.server.var, payload)
                elif action == "adopt":
                    # 登记一块已经在 /vol00 下挂载、但本应用还没有记录的盘。
                    # 只读事实、只写记录，不挂载也不卸载。
                    data = adopt_external(self.server.var, payload.get("serial"))
                elif action == "remount":
                    # 把外置卷挂到用户指定的目录名（/vol00/<name>）。
                    data = remount_volume(self.server.var, payload.get("serial"),
                                          payload.get("mount_name"))
                elif action == "adopt-space":
                    # 重装系统后恢复：盘上的文件系统还在，把它重新登记成飞牛
                    # 空间（建映射、插 mount 行、挂载）。不格式化、不写盘上数据。
                    data = adopt_fnos_space(self.server.var,
                                            payload.get("serial"),
                                            payload.get("mode"))
                elif action == "release":
                    # 拆回裸盘：删除本应用自己登记的 mount 行、lazy umount、
                    # 移除 dm 映射，再从 volumes.json 里删掉这块盘的记录。
                    data = release_fnos_volume(self.server.var,
                                               payload.get("serial"))
                else:
                    data = format_mount(self.server.var, payload.get("serial"),
                                        action)
                boot_identify.remember(self.server.var, self.server.sysfs)
                data["ok"] = True
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError,
                http.client.HTTPException) as error:
            print("Format mount: {}".format(error), flush=True)
            status, data = 409, {"ok": False, "error": str(error)}
        except Exception as error:
            print("Format mount failed: {!r}".format(error), flush=True)
            status, data = 500, {"ok": False, "error": "挂载失败：{}".format(error)}
        body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def automount_status_route(self, path):
        """Read-only mount state of every app-managed bare-zoned volume.

        GET only.  The answer comes from volumes.json, blkid and
        /proc/self/mounts, so it needs neither the SATA backend nor its lock:
        the page keeps working while the backend restarts.  Every failure is
        answered as JSON, never as an empty body.
        """
        if self.command not in {"GET", "HEAD"}:
            self.send_error(405)
            return
        status = 200
        try:
            data = automount_status(self.server.var)
            data["boot_identify"] = boot_identify.status(self.server.var)
            try:
                data.update(inventory())
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
                data["ordinary_error"] = str(error)
        except Exception as error:
            # Read-only endpoint: a broken record must not take the page down.
            print("Automount status failed: {!r}".format(error), flush=True)
            status = 500
            data = {"ok": False, "error": "读取自动挂载状态失败：{}".format(error),
                    "records": [], "counts": {"total": 0}}
        try:
            body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        except (TypeError, ValueError) as error:
            status = 500
            body = json.dumps({"ok": False,
                               "error": "自动挂载状态无法序列化：{}".format(error),
                               "records": []},
                              ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)

    def adopt_candidates_route(self, path):
        """列出盘上有文件系统、但没有本应用记录的盘。

        重装系统后就是这个状态：数据完好、记录全丢。页面靠它决定是否在某块
        盘上显示「恢复为飞牛空间」，否则一块装着 12 TB 数据的盘会只显示
        「格式化」——那是灾难性的引导。只读，不建映射、不挂载、不写文件。
        """
        if self.command not in {"GET", "HEAD"}:
            self.send_error(405)
            return
        status = 200
        try:
            data = adopt_candidates(self.server.var)
            data["ok"] = True
        except Exception as error:
            print("Adopt candidates failed: {!r}".format(error), flush=True)
            status = 500
            data = {"ok": False, "candidates": [], "warnings": [],
                    "error": "读取可恢复硬盘失败：{}".format(error)}
        self._send_json(status, data)

    def reconcile_status_route(self, path):
        """Report what volumes.json should contain, derived from the machine.

        Read-only.  When the sidecar is lost or corrupt every app-managed volume
        silently stops being managed, so the page needs a way to show the derived
        records and the difference against what is on disk.
        """
        if self.command not in {"GET", "HEAD"}:
            self.send_error(405)
            return
        status = 200
        try:
            data = reconcile.status(self.server.var)
        except Exception as error:
            print("Reconcile status failed: {!r}".format(error), flush=True)
            status = 500
            data = {"ok": False, "error": "读取卷记录失败：{}".format(error),
                    "warnings": [], "records": {}}
        self._send_json(status, data)

    def reconcile_apply_route(self, path):
        """Rewrite volumes.json from derived facts.  Needs the CSRF token."""
        if self.command != "POST":
            self.send_error(405)
            return
        self.audit("reconcile-apply")
        status, data = 200, {"ok": False, "error": "重建卷记录失败。"}
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
                raise ValueError("请求长度无效。")
            length = int(lengths[0])
            if not 0 <= length <= 1024:
                raise ValueError("请求长度无效。")
            payload = json.loads(self.rfile.read(length)) if length else {}
            if not isinstance(payload, dict):
                raise ValueError("请求格式无效。")
            with self.server.backend.lock:
                state = self.backend_state(path)
                token = state.get("csrf")
                supplied = self.headers.get("X-CSRF-Token", "")
                if not isinstance(token, str) or not token or not hmac.compare_digest(
                        token.encode(), supplied.encode()):
                    self.send_error(403)
                    return
                data = reconcile.apply(self.server.var,
                                       keep_unknown=not payload.get("dropUnknown"))
                data["ok"] = True
        except (OSError, ValueError, RuntimeError,
                subprocess.SubprocessError, http.client.HTTPException) as error:
            print("Reconcile apply: {}".format(error), flush=True)
            status, data = 409, {"ok": False, "error": str(error)}
        except Exception as error:
            print("Reconcile apply failed: {!r}".format(error), flush=True)
            status, data = 500, {"ok": False, "error": "重建失败：{}".format(error)}
        self._send_json(status, data)

    def deps_status_route(self, path):
        """Read-only: which formatting tools exist here, and how old they are.

        GET only.  deps.status() runs --version style probes and reads disk
        usage; it never calls apt, never touches the network and never writes.
        The answer therefore stays available while the SATA backend restarts,
        and the settings page can show the version next to "can be installed
        automatically".
        """
        if self.command not in {"GET", "HEAD"}:
            self.send_error(405)
            return
        status = 200
        try:
            data = deps.status(root=self.server.root, var=self.server.var)
            # 补齐进行中时把实时进度一起带出去，页面据此显示正在跑哪条命令。
            try:
                progress = json.loads(
                    (self.server.var / "deps-install.progress.json").read_text(
                        encoding="utf-8"))
            except (OSError, ValueError):
                progress = {}
            if isinstance(data, dict):
                data["progress"] = progress
        except Exception as error:
            # Read-only endpoint: a broken probe must not take the page down.
            print("Deps status failed: {!r}".format(error), flush=True)
            status = 500
            data = {"ok": False, "tools": [], "missing": [], "installable": [],
                    "error": "读取依赖状态失败：{}".format(error)}
        self._send_json(status, data)

    def deps_log_route(self, path):
        """增量返回补齐过程的实时输出。

        页面带着上次读到的 offset 轮询，只取新增部分，边跑边刷。文件不存在
        （还没开始过）时返回空文本，不是错误。
        """
        if self.command not in {"GET", "HEAD"}:
            self.send_error(405)
            return
        # 只读方法默认放行给所有登录用户，但这条会暴露 root 命令的原始输出
        # （软件源、路径、编译日志），所以额外要求管理员。
        if not is_admin(self.headers) and not (
                self.server.var / "allow-nonadmin-write").exists():
            self.send_error(403, "Only administrators may read the install log")
            return
        query = parse_qs(urlsplit(self.path).query)
        try:
            offset = max(0, int((query.get("offset") or ["0"])[0]))
        except (TypeError, ValueError):
            offset = 0
        target = self.server.var / "deps-install.stream.log"
        try:
            blob = target.read_bytes()
        except OSError:
            blob = b""
        if offset > len(blob):
            offset = 0
        self._send_json(200, {
            "offset": len(blob),
            "text": blob[offset:].decode("utf-8", "replace"),
        })

    def deps_install_route(self, path):
        """Install the missing formatting tools; needs the CSRF token.

        A source build can take ten minutes, so the socket timeout is raised and
        the page has to show a progress hint.  Only one install runs at a time.
        The backend lock is taken just to read the CSRF token and the job state:
        holding it for the whole install would block disk actions for minutes.
        """
        if self.command != "POST":
            self.send_error(405)
            return
        self.audit("deps-install")
        self.connection.settimeout(3600)
        status, data = 200, {"ok": False, "error": "补齐依赖失败。"}
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
                raise ValueError("请求长度无效。")
            length = int(lengths[0])
            if not 0 <= length <= 1024:
                raise ValueError("请求长度无效。")
            if length:
                if not isinstance(json.loads(self.rfile.read(length)), dict):
                    raise ValueError("请求格式无效。")
            with self.server.backend.lock:
                state = self.backend_state(path)
            token = state.get("csrf")
            supplied = self.headers.get("X-CSRF-Token", "")
            if not isinstance(token, str) or not token or not hmac.compare_digest(
                    token.encode(), supplied.encode()):
                self.send_error(403)
                return
            if (state.get("job") or {}).get("status") == "running":
                raise ValueError("有磁盘任务正在运行，请等待完成后再补齐依赖。")
            if not DEPS_INSTALL_LOCK.acquire(blocking=False):
                raise ValueError("已有补齐依赖任务正在运行，请等待完成。")
            print("Deps install: 开始补齐（结果与命令见 deps-install.json / 本日志）",
                  flush=True)
            try:
                data = deps.install(root=self.server.root, var=self.server.var)
            finally:
                DEPS_INSTALL_LOCK.release()
            data["ok"] = bool(data.get("ok"))
            # 逐工具把结果打一行，页面不展开时也能从日志看清装了什么、失败在哪。
            for item in data.get("results") or []:
                print("Deps install: {name} {action} {method} {version} {message}".format(
                    name=item.get("name", "?"),
                    action=item.get("action", "?"),
                    method=item.get("method") or "-",
                    version=item.get("version") or "-",
                    message=item.get("message") or ""), flush=True)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError,
                http.client.HTTPException) as error:
            print("Deps install: {}".format(error), flush=True)
            status, data = 409, {"ok": False, "error": str(error)}
        except Exception as error:
            print("Deps install failed: {!r}".format(error), flush=True)
            status, data = 500, {"ok": False,
                                 "error": "补齐依赖失败：{}".format(error)}
        self._send_json(status, data)

    def _send_json(self, status, data):
        """Serialise one JSON answer, degrading to a JSON error instead of a crash."""
        try:
            body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        except (TypeError, ValueError) as error:
            status = 500
            body = json.dumps({"ok": False,
                               "error": "结果无法序列化：{}".format(error)},
                              ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def repair_mapping_route(self, path):
        """Report mapping health, or rebuild the mapping of one disk.

        GET is the read-only status view. POST runs the repair script with
        --apply. Every failure is returned as JSON: the endpoint drives
        destructive disk steps, so an empty or HTML-only reply would leave the
        UI unable to say what happened.
        """
        if self.command not in {"GET", "POST"}:
            self.send_error(405)
            return
        if self.command == "POST":
            self.audit("repair-mapping")
        if self.command == "POST":
            # Unmounting the volume and rebuilding the mapping takes longer
            # than the generic request timeout.
            self.connection.settimeout(900)
        status = 200
        data = {"error": "修复请求处理失败。"}
        try:
            try:
                with self.server.backend.lock:
                    state = self.backend_state(path)
            except PermissionError:
                self.send_error(403)
                return
            except (OSError, http.client.HTTPException, ValueError):
                self.send_error(502, "SATA backend unavailable")
                return

            token = state.get("csrf")
            if not isinstance(token, str) or not token:
                self.send_error(403)
                return

            if self.command == "GET":
                data = mapping_status(self.server.var)
            else:
                supplied = self.headers.get("X-CSRF-Token", "")
                if not hmac.compare_digest(token.encode(), supplied.encode()):
                    self.send_error(403)
                    return
                lengths = self.headers.get_all("Content-Length", [])
                if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
                    raise ValueError("请求长度无效。")
                length = int(lengths[0])
                if not 0 < length <= 4096:
                    raise ValueError("请求长度无效。")
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict) or not isinstance(payload.get("serial"), str):
                    raise ValueError("请选择要修复的硬盘。")
                # Re-read the token and the job state inside the lock, as the
                # other destructive endpoints do, so a backend reload cannot
                # invalidate the check between validation and execution.
                with self.server.backend.lock:
                    fresh = self.backend_state(path)
                    fresh_token = fresh.get("csrf")
                    if not isinstance(fresh_token, str) or not hmac.compare_digest(
                            fresh_token.encode(), supplied.encode()):
                        self.send_error(403)
                        return
                    if (fresh.get("job") or {}).get("status") == "running":
                        raise ValueError("有磁盘任务正在运行，请等待完成。")
                    data = repair_mapping(self.server.var, self.server.root,
                                          payload["serial"], apply=True)
                    try:
                        self.server.backend.reload()
                    except (RuntimeError, OSError) as error:
                        message = str(data.get("message") or "")
                        data["message"] = message + "（后端刷新失败：{}）".format(error)
        except ValueError as error:
            print("Repair mapping: {}".format(error), flush=True)
            status, data = 409, {"error": str(error)}
        except (OSError, RuntimeError, subprocess.SubprocessError,
                http.client.HTTPException) as error:
            print("Repair mapping: {}".format(error), flush=True)
            status, data = 409, {"error": str(error)}
        except Exception as error:
            # Last resort: never answer with an empty body.
            print("Repair mapping failed: {!r}".format(error), flush=True)
            status, data = 500, {"error": "修复映射失败：{}".format(error)}
        try:
            body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        except (TypeError, ValueError) as error:
            status = 500
            body = json.dumps({"error": "修复结果无法序列化：{}".format(error)},
                              ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def link_policy_route(self, path):
        """Read or change the SATA link policy: ALPM and the link speed cap.

        GET reports the saved policy, the live scsi_host/ata_link state and the
        module parameters.  POST writes /etc/smr-manager/{speed,alpm} and then
        reloads smr_policy with the new parameters; that reload is the risky
        part, so it is rolled back inside link_policy.apply_policy and every
        failure is answered with JSON — an empty body would leave the UI unable
        to say whether the kernel still carries NCQ protection.
        """
        if self.command not in {"GET", "POST"}:
            self.send_error(405)
            return
        if self.command == "POST":
            self.audit("link-policy")
        status = 200
        data = {"ok": False, "error": "链路策略请求处理失败。"}
        try:
            if self.command == "GET":
                # No backend call: reading config files and sysfs cannot break
                # the page even when the SATA backend is restarting.
                data = link_policy.link_state(sysfs=self.server.sysfs)
            else:
                # rmmod + modprobe can take a moment longer than a plain read.
                self.connection.settimeout(120)
                try:
                    with self.server.backend.lock:
                        state = self.backend_state(path)
                except PermissionError:
                    self.send_error(403)
                    return
                except (OSError, http.client.HTTPException, ValueError):
                    self.send_error(502, "SATA backend unavailable")
                    return
                token = state.get("csrf")
                if not isinstance(token, str) or not token:
                    self.send_error(403)
                    return
                supplied = self.headers.get("X-CSRF-Token", "")
                if not hmac.compare_digest(token.encode(), supplied.encode()):
                    self.send_error(403)
                    return

                lengths = self.headers.get_all("Content-Length", [])
                if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
                    raise ValueError("请求长度无效。")
                length = int(lengths[0])
                if not 0 < length <= 4096:
                    raise ValueError("请求长度无效。")
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("请求格式无效。")

                with self.server.backend.lock:
                    # Re-read the token and job state inside the lock, like the
                    # other write paths: a reload must not race a disk task.
                    fresh = self.backend_state(path)
                    fresh_token = fresh.get("csrf")
                    if not isinstance(fresh_token, str) or not hmac.compare_digest(
                            fresh_token.encode(), supplied.encode()):
                        self.send_error(403)
                        return
                    if (fresh.get("job") or {}).get("status") == "running":
                        raise ValueError("有磁盘任务正在运行，请等待完成。")
                    result = link_policy.apply_policy(
                        payload.get("speed_mbps"), payload.get("alpm"),
                        sysfs=self.server.sysfs)

                data = link_policy.link_state(sysfs=self.server.sysfs)
                data["ok"] = True
                data["backups"] = result.get("backups") or []
                data["alpm_applied"] = result.get("alpm_applied") or {}
                data["module"] = result.get("module") or {}
                data["message"] = result.get("message") or "链路策略已保存。"
                warnings = list(data.get("warnings") or []) + \
                    list(result.get("warnings") or [])
                deduped = []
                for warning in warnings:
                    if warning not in deduped:
                        deduped.append(warning)
                data["warnings"] = deduped
        except Exception as error:
            # Every failure becomes JSON: an empty body would leave the UI
            # unable to say whether the kernel still carries NCQ protection.
            status = link_error_status(error)
            if status >= 500:
                print("Link policy failed: {!r}".format(error), flush=True)
            else:
                print("Link policy: {}".format(error), flush=True)
            data = {"ok": False, "error": str(error) or "链路策略处理失败。"}
        try:
            body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        except (TypeError, ValueError) as error:
            status = 500
            body = json.dumps({"ok": False,
                               "error": "链路策略结果无法序列化：{}".format(error)},
                              ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def backend_state(self, path):
        connection = UnixHTTPConnection(self.server.upstream)
        try:
            headers = {key: value for key, value in self.headers.items()
                       if key.lower() not in HOP_HEADERS | {"content-length", "x-csrf-token"}}
            connection.request("GET", path.rsplit("/", 1)[0] + "/state", headers=headers)
            response = connection.getresponse()
            if response.status != 200:
                raise PermissionError("Original backend rejected the request")
            return json.loads(response.read())
        finally:
            connection.close()

    def forward(self):
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) > 1:
            self.send_error(400)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400)
            return
        if not 0 <= length <= 65536:
            self.send_error(413)
            return

        body = self.rfile.read(length)
        if len(body) != length:
            self.send_error(400)
            return

        if self.command == "POST" and urlsplit(self.path).path in {
                "/api/action", "/app/com-dawnings-hm-smr-helper/api/action"}:
            try:
                action = json.loads(body)
            except (ValueError, UnicodeError):
                action = None
            if (isinstance(action, dict) and action.get("action") == "service" and
                    action.get("feature") == "association" and action.get("enabled") is True):
                self.send_error(409, "Use the confirmed association enable action")
                return

        connection = UnixHTTPConnection(self.server.upstream)
        try:
            try:
                request_skip = HOP_HEADERS | {
                    name.strip().lower()
                    for name in self.headers.get("Connection", "").split(",")
                }
                connection.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
                for key, value in self.headers.items():
                    if key.lower() not in request_skip:
                        connection.putheader(key, value)
                connection.endheaders(body)
                response = connection.getresponse()
                data = response.read()
            except (OSError, http.client.HTTPException):
                self.send_error(502, "SATA backend unavailable")
                return

            response_skip = HOP_HEADERS | {"content-length", "server", "date"} | {
                name.strip().lower()
                for name in response.getheader("Connection", "").split(",")
            }
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in response_skip:
                    self.send_header(key, value)
            if self.command == "HEAD":
                reported = response.getheader("Content-Length")
                if reported is not None:
                    self.send_header("Content-Length", reported)
            elif response.status not in {204, 304}:
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        finally:
            connection.close()


def wait_for_upstream(child, upstream, stopping):
    deadline = time.monotonic() + 20
    while not stopping() and child.poll() is None and time.monotonic() < deadline:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.2)
            try:
                probe.connect(str(upstream))
                return True
            except OSError:
                time.sleep(0.1)
    if stopping():
        return False
    raise RuntimeError("SATA backend did not open its socket")


class Backend:
    def __init__(self, command, upstream, stopping):
        self.command = command
        self.upstream = upstream
        self.stopping = stopping
        self.lock = RLock()
        self.child = None

    def start(self):
        self.child = subprocess.Popen(self.command)
        return wait_for_upstream(self.child, self.upstream, self.stopping)

    def stop(self):
        if self.child is not None and self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()

    def reload(self):
        self.stop()
        self.upstream.unlink(missing_ok=True)
        if not self.start():
            raise RuntimeError("Application is stopping")
        # 后端重启会重建 app.sock，权限回到它自己的默认值。那是上游的事，
        # 本应用不改；重记一次，让日志里始终是最新的实际状态。
        describe_socket(self.upstream, "backend socket (reload)")

    def running(self):
        with self.lock:
            return self.child is not None and self.child.poll() is None


def queue_startup_identify(command):
    # Keep identification independent of the web process, including on app stop.
    try:
        result = subprocess.run([
            "systemd-run", "--unit=smr-manager-startup-identify",
            "--collect", "--no-block",
            "--property=After=smr-manager-identify.service",
            "--property=TimeoutStartSec=300",
            *command, "--task", "identify",
        ], timeout=5, check=False)
        if result.returncode:
            print(f"Could not queue startup identification (exit {result.returncode})",
                  flush=True)
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"Could not queue startup identification: {error}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--var", type=Path, required=True)
    parser.add_argument("--sysfs", type=Path, default=Path("/sys"))
    args = parser.parse_args()
    upstream = args.root / "app.sock"
    gateway = args.root / "usb-gateway.sock"
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    command = [
        str(args.root / "bin/smr-manager"), "--root", str(args.root), "--var", str(args.var)
    ]
    backend = Backend(command, upstream, lambda: stopping)
    try:
        if not backend.start():
            return
        # 上游 app.sock 是后端自己建的，权限归它，本应用不修改，只记录实际
        # 权限 —— 它要是世界可写，那是上游的暴露面，需要让运维看见。
        describe_socket(upstream, "backend socket")
        # Unix socket 的初始权限来自 umask。默认 022 得到 0755（别人没有写位，
        # 连不上）；但若进程 umask 是 0，socket 会先是 0777 —— 在下面 chmod 生效
        # 之前的那段时间里，任何本地用户都能连上来发指令。收紧到 077，让这个
        # 窗口期最坏也只有 0700。
        os.umask(0o077)
        with Gateway(gateway, upstream, args.sysfs, args.root, args.var, backend) as server:
            try:
                restrict_socket(gateway, "gateway socket")
                if not stopping and os.environ.get("SMR_SKIP_STARTUP_IDENTIFY") != "1":
                    queue_startup_identify(command)
                server.timeout = 0.25
                while not stopping and backend.running():
                    server.handle_request()
                if not stopping:
                    raise RuntimeError(f"SATA backend exited with status {backend.child.returncode}")
            finally:
                gateway.unlink(missing_ok=True)
    finally:
        with backend.lock:
            backend.stop()


if __name__ == "__main__":
    main()
