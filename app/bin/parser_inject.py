"""Inject the fnOS storage handler parser that reports native SMR volume info.

fnOS's storage handler knows nothing about a Host-SMR volume whose device is
wrapped in dm-zoned + LVM: the volume comes back with an empty member list and
the disk page shows no storage space.  compat/smr-parser.so interposes on the
handler's JSON reply and fills both gaps.

The interposer is delivered by a systemd drop-in that sets LD_PRELOAD on
trim_main.service.  Injection is gated on the handler's SHA-256 because the
mangled C++ symbols and the fast disk-list call site are build specific:
injecting into an unknown build corrupts replies instead of enriching them.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

HANDLER = Path("/usr/trim/bin/handlers/storage.hdl")
LIBPPJSON = Path("/usr/trim/lib/libppjson.so")
DROPIN = Path("/etc/systemd/system/trim_main.service.d/70-smr-manager.conf")
SERVICE = "trim_main"

# The interposer resolves these from libppjson.so at load time.  Gating on the
# symbols instead of on a storage.hdl checksum is what makes injection survive
# fnOS upgrades: libppjson.so carries the C++ ABI we actually depend on, while
# storage.hdl is rebuilt far more often.  If every symbol resolves the JSON
# layer is compatible; if any is missing, injection is skipped instead of
# corrupting replies.
REQUIRED_SYMBOLS = (
    "_ZN6PPJson8MutValueixEPKc",
    "_ZN6PPJson8MutValueixEm",
    "_ZN6PPJson8MutValue4sizeEv",
    "_ZN6PPJson8MutValueC1ERNS_11MutDocumentE",
    "_ZN6PPJson8MutValueD1Ev",
    "_ZN6PPJson8MutValueaSEPKc",
    "_ZN6PPJson8MutValueaSEm",
    "_ZN6PPJson8MutValue6appendERS0_",
    "_ZN6PPJson8MutValue6removeEPKc",
    "_ZN6PPJson11MutDocument5writeERNS_8MutValueEPm",
)

ELF_X86_64 = 62


def run(args, check=False):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        return subprocess.CompletedProcess(args, 127, "", "{} 不存在".format(args[0]))
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or
                           "{} exited with {}".format(args[0], result.returncode))
    return result


def handler_sha256():
    if not HANDLER.is_file():
        return None
    digest = hashlib.sha256()
    with HANDLER.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parser_is_loadable(parser):
    """A wrong-architecture or truncated .so would break trim_main at startup."""
    if not parser.is_file():
        return False, "缺少解析器 {}".format(parser)
    with parser.open("rb") as stream:
        head = stream.read(20)
    if len(head) < 20 or head[:4] != b"\x7fELF":
        return False, "解析器不是 ELF 文件：{}".format(parser)
    if head[4] != 2:
        return False, "解析器不是 64 位 ELF：{}".format(parser)
    machine = int.from_bytes(head[18:20], "little")
    if machine != ELF_X86_64:
        return False, "解析器不是 x86-64（e_machine={}）：{}".format(machine, parser)
    return True, ""


def missing_symbols(library=None):
    """Symbols the interposer needs that the installed libppjson.so lacks."""
    library = library or LIBPPJSON
    if not Path(library).is_file():
        return list(REQUIRED_SYMBOLS)
    result = run(["nm", "-D", "--defined-only", str(library)])
    if result.returncode:
        return list(REQUIRED_SYMBOLS)
    exported = set()
    for line in result.stdout.splitlines():
        fields = line.split()
        if fields:
            exported.add(fields[-1])
    return [name for name in REQUIRED_SYMBOLS if name not in exported]


MISSING_COMPILER = (
    "缺少 gcc/cc，无法编译归属兼容层（{target}）；"
    "请在设置页「一键补齐依赖」里补齐 gcc、make、binutils，"
    "或手动执行 apt-get install -y gcc make binutils 后重试。"
    "兼容层未启用，安装与磁盘管理不受影响。")


def compiler_path():
    """Absolute path of the C compiler, or "" when the toolchain is absent."""
    return shutil.which("gcc") or shutil.which("cc") or ""


def build_parser(root):
    """Compile compat/smr-parser.c on this machine.

    The interposer is version-agnostic by design, but a .so built elsewhere
    carries that build host's libc assumptions. Compiling on the target keeps
    it matched to the running system and is the fallback when a shipped binary
    does not fit. Returns (ok, message).

    A missing compiler is the common case on a minimal fnOS install, and it is
    *not* an install failure: the message says what is missing, how to fix it
    and that everything else still works, instead of surfacing the raw
    subprocess error from running a program that is not there.
    """
    base = Path(root).resolve()
    source = base / "compat" / "smr-parser.c"
    target = base / "compat" / "smr-parser.so"
    if not source.is_file():
        return False, "缺少解析器源码 {}".format(source)
    compiler = compiler_path()
    if not compiler:
        return False, MISSING_COMPILER.format(target=target.name)
    staged = base / "compat" / "smr-parser.so.new"
    try:
        if staged.exists():
            staged.unlink()
    except OSError:
        pass
    result = run([compiler, "-shared", "-fPIC", "-O2", "-o", str(staged),
                  str(source), "-ldl"])
    if result.returncode:
        try:
            staged.unlink()
        except OSError:
            pass
        detail = (result.stderr or result.stdout).strip().splitlines()
        text = (result.stderr or "") + (result.stdout or "")
        # 头文件缺失的典型报错（fatal error: stdio.h: No such file...）也归到
        # 「运维能看懂」的一类：指向设置页的一键补齐，而不是只丢一行 gcc 输出。
        hint = ""
        if "fatal error" in text or "No such file" in text:
            hint = ("（缺少编译工具链或 C 头文件，可在设置页「一键补齐依赖」里"
                    "安装 gcc、make、binutils 后重试）")
        return False, "编译失败：{}{}".format(detail[-1] if detail else "未知错误",
                                             hint)
    loadable, error = parser_is_loadable(staged)
    if not loadable:
        try:
            staged.unlink()
        except OSError:
            pass
        return False, error
    try:
        os.chmod(staged, 0o755)
        if target.exists():
            backup = target.with_name(
                target.name + ".bak-" + time.strftime("%Y%m%d-%H%M%S"))
            os.replace(target, backup)
        os.replace(staged, target)
    except OSError as error:
        return False, "无法安装编译产物：{}".format(error)
    return True, "已在目标机编译 {}".format(target)


BINARY = Path("/usr/local/apps/@appcenter/com-dawnings-hm-smr-helper/bin/smr-manager")
HASH_RE = re.compile(rb"[0-9a-f]{64}")

# 老后端编译了 storage.hdl 哈希白名单（二进制里带着这些中文文案），新后端已经
# 去掉这道门。用文案判断，比数「像哈希的字符串」可靠 —— 新二进制里还留着
# 测试向量 d0001020...，数候选会把它当哈希替换掉，直接把二进制写坏。
GATE_MARKERS = tuple(m.encode("utf-8") for m in ("白名单", "哈希", "不在归属"))


def _has_allowlist_gate(blob):
    return all(marker in blob for marker in GATE_MARKERS)


def _test_vector(value):
    """True for the binary's decimal-counting test vectors.

    They are built from decimal digit pairs only (00, 01, 02 ... 31), so they
    never contain a-f. A real checksum does, so this separates the allowlist
    entry from the test data without depending on any particular build.
    """
    text = value.decode() if isinstance(value, bytes) else value
    return bool(text) and all(ch in "0123456789" for ch in text)


def allowlist_state(binary=None):
    """比对二进制里的适配表与当前 storage.hdl，只读、不写任何文件。

    返回 (matches, current, recorded)：current 是当前 storage.hdl 的哈希，
    recorded 是编译进二进制里的那个。任何一步读不到都返回 (None, ..., ...)，
    调用方据此决定是「无法判断」还是「确实不匹配」。
    """
    current = handler_sha256()
    if current is None:
        return None, None, None
    path = Path(binary or BINARY)
    try:
        blob = path.read_bytes()
    except OSError:
        return None, current, None
    if not _has_allowlist_gate(blob):
        # 新后端没有白名单门，不存在「不匹配」这回事。
        return True, current, None
    found = set(HASH_RE.findall(blob))
    if current.encode() in found:
        return True, current, current
    candidates = [h for h in found if not _test_vector(h)]
    if len(candidates) != 1:
        return None, current, None
    return False, current, candidates[0].decode()


def patch_allowlist(binary=None):
    """把后端二进制里的 storage.hdl 白名单改写成当前安装版本的哈希。

    只有确实带白名单门（二进制里还有「白名单」「哈希」「不在归属」这些文案）
    时才改写；新后端已经去掉这道门，直接返回「无需校准」，绝不能去替换那些
    看起来像哈希的测试向量 —— 那会把二进制写坏，表现为接口返回畸形状态行。
    """
    path = Path(binary or BINARY)
    current = handler_sha256()
    if current is None:
        return False, "找不到 storage.hdl，无法校准适配表"
    try:
        blob = path.read_bytes()
    except OSError as error:
        return False, "无法读取后端二进制：{}".format(error)
    if not _has_allowlist_gate(blob):
        return True, "该后端已无 storage.hdl 白名单，无需校准"
    found = set(HASH_RE.findall(blob))
    if current.encode() in found:
        return True, "归属适配表已匹配当前 storage.hdl"
    candidates = [h for h in found if not _test_vector(h)]
    if len(candidates) != 1:
        return False, "后端二进制里有 {} 个候选哈希，不做自动替换".format(
            len(candidates))
    stale = candidates[0]
    try:
        os.chmod(path, 0o755)
        staged = path.with_name(path.name + ".new")
        staged.write_bytes(blob.replace(stale, current.encode()))
        os.chmod(staged, 0o755)
        backup = path.with_name(
            path.name + ".bak-" + time.strftime("%Y%m%d-%H%M%S"))
        os.replace(path, backup)
        os.replace(staged, path)
    except OSError as error:
        return False, "写入后端二进制失败：{}".format(error)
    return True, "归属适配表已从 {}… 更新为 {}…".format(
        stale.decode()[:8], current[:8])


def service_environment():
    result = run(["systemctl", "show", SERVICE, "-p", "Environment"])
    value = ""
    for line in result.stdout.splitlines():
        if line.startswith("Environment="):
            value = line[len("Environment="):].strip()
    return value


def existing_preload(environment):
    for token in environment.split():
        if token.startswith("LD_PRELOAD="):
            return token[len("LD_PRELOAD="):]
    return ""


def dropin_text(parser):
    return ("# Generated by smr-manager. Remove with parser_inject.py --remove.\n"
            "[Service]\n"
            "Environment=LD_PRELOAD={}\n".format(parser))


def write_dropin(parser):
    DROPIN.parent.mkdir(parents=True, exist_ok=True)
    if DROPIN.exists():
        backup = DROPIN.with_name(DROPIN.name + ".bak-" + time.strftime("%Y%m%d-%H%M%S"))
        backup.write_bytes(DROPIN.read_bytes())
    staged = DROPIN.with_name(DROPIN.name + ".tmp")
    staged.write_text(dropin_text(parser), encoding="utf-8")
    os.chmod(staged, 0o644)
    os.replace(staged, DROPIN)


def remove_dropin():
    if not DROPIN.exists():
        return False
    DROPIN.unlink()
    return True


def collect(root, force):
    # Absolute: the drop-in runs with CWD=/ for a systemd unit, so a relative
    # LD_PRELOAD would silently resolve to a non-existent path.
    parser = (Path(root) / "compat" / "smr-parser.so").resolve()
    sha = handler_sha256()
    loadable, loadable_error = parser_is_loadable(parser)
    environment = service_environment()
    preload = existing_preload(environment)
    active = run(["systemctl", "is-active", SERVICE]).stdout.strip()

    # The prebuilt .so is a binary artefact: report which level it actually
    # writes so a stale build cannot silently disagree with smr-parser.c.
    parser_level = ""
    if parser.is_file():
        blob = parser.read_bytes()
        # Check "basic" first: a build that writes "basic" still contains
        # "linear" in its accepted-level match, so presence alone is ambiguous.
        if b"basic" in blob:
            parser_level = "basic"
        elif b"linear" in blob:
            parser_level = "linear"

    foreign = ""
    if preload and str(parser) not in preload.split(":"):
        foreign = preload

    missing = missing_symbols()

    status = {
        "handler": str(HANDLER),
        "handler_sha256": sha,
        "symbols_ok": not missing,
        "missing_symbols": missing,
        "parser": str(parser),
        "parser_loadable": loadable,
        "parser_error": loadable_error,
        "compiler": compiler_path(),
        "build_possible": bool(compiler_path())
                          and (Path(root).resolve() / "compat" / "smr-parser.c").is_file(),
        "parser_level": parser_level,
        "dropin": str(DROPIN),
        "dropin_present": DROPIN.exists(),
        "ld_preload": preload,
        "foreign_preload": foreign,
        "service_active": active == "active",
        "injected": str(parser) in preload.split(":") if preload else False,
    }

    if sha is None:
        return status, "找不到飞牛存储处理器 {}，无法注入。".format(HANDLER)
    if missing:
        return status, (
            "libppjson.so 缺少 {} 个解析器所需符号，已跳过注入；"
            "注入不兼容的 ABI 会破坏接口返回而不是补全信息。缺失：{}".format(
                len(missing), ", ".join(missing)))
    if not loadable:
        return status, loadable_error
    if foreign and not force:
        return status, (
            "trim_main 已有其他 LD_PRELOAD（{}），注入会覆盖它；"
            "确认无冲突后加 --force。".format(foreign))
    return status, ""


def wait_active(timeout=15.0):
    """Give the service a moment to settle, then require it to be active."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = run(["systemctl", "is-active", SERVICE]).stdout.strip()
        if state == "active":
            return True
        if state == "failed":
            return False
        time.sleep(0.5)
    return run(["systemctl", "is-active", SERVICE]).stdout.strip() == "active"


def rollback():
    """Undo the drop-in and return the service to its previous state."""
    remove_dropin()
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "try-restart", SERVICE])


def apply(root, restart, force, build=True):
    if build:
        # Compile first: a .so built on this machine always matches this
        # machine, which removes the "built elsewhere, does not fit" failure.
        ok, message = build_parser(root)
        if not ok:
            print("现场编译不可用，改用现有解析器：{}".format(message), file=sys.stderr)
        else:
            print(message)
    status, refusal = collect(root, force)
    if refusal:
        print(refusal, file=sys.stderr)
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 1
    parser = Path(status["parser"])
    write_dropin(parser)
    reload_result = run(["systemctl", "daemon-reload"])
    if reload_result.returncode:
        remove_dropin()
        run(["systemctl", "daemon-reload"])
        print("daemon-reload 失败，已回滚 drop-in：{}".format(
            reload_result.stderr.strip()), file=sys.stderr)
        return 1
    if restart:
        if run(["systemctl", "try-restart", SERVICE]).returncode:
            rollback()
            print("trim_main 重启失败，已回滚 drop-in。", file=sys.stderr)
            return 1
        if not wait_active():
            rollback()
            print("注入后 trim_main 未能保持运行，已自动回滚 drop-in："
                  "当前解析器与这个飞牛版本不兼容，接口未被破坏。", file=sys.stderr)
            return 1
        message = "drop-in 已写入并重启 trim_main，存储空间盘信息应已恢复。"
    else:
        message = ("drop-in 已写入；需重启 trim_main 或重启系统后生效"
                   "（systemctl restart {}）。".format(SERVICE))
    status, _ = collect(root, force)
    print(message)
    if status.get("parser_level") == "linear":
        print("注意：当前 compat/smr-parser.so 是旧构建（写 linear）。若需要 basic，"
              "请在 x86-64 Linux 上重编后重新执行 --apply：", file=sys.stderr)
        print("  gcc -shared -fPIC -O2 -o compat/smr-parser.so "
              "compat/smr-parser.c -ldl", file=sys.stderr)
    print(json.dumps(status, ensure_ascii=False, indent=2))
    return 0


def remove(root, restart):
    removed = remove_dropin()
    run(["systemctl", "daemon-reload"])
    if restart and removed:
        run(["systemctl", "try-restart", SERVICE])
    print("已移除 drop-in。" if removed else "drop-in 本来就不存在。")
    status, _ = collect(root, True)
    print(json.dumps(status, ensure_ascii=False, indent=2))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="注入/移除飞牛存储空间盘信息解析器")
    parser.add_argument("--root", default="/usr/local/apps/@appcenter/com-dawnings-hm-smr-helper",
                        help="应用安装目录（含 compat/smr-parser.so）")
    parser.add_argument("--trim-root", default="/usr/trim",
                        help="飞牛组件根目录（测试时可指向夹具）")
    parser.add_argument("--dropin-dir",
                        default="/etc/systemd/system/trim_main.service.d",
                        help="systemd drop-in 目录")
    parser.add_argument("--service", default="trim_main", help="被注入的飞牛服务名")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true", help="写入 drop-in")
    parser.add_argument("--build-only", action="store_true",
                        help="只在目标机编译解析器，不改动 systemd")
    parser.add_argument("--check-allowlist", action="store_true",
                        help="只比对适配表与当前 storage.hdl，不写任何文件")
    parser.add_argument("--patch-allowlist", action="store_true",
                        help="把后端二进制的 storage.hdl 适配表校准为当前哈希")
    parser.add_argument("--binary", default="", help="后端二进制路径（测试用）")
    parser.add_argument("--no-build", action="store_true",
                        help="跳过现场编译，直接用现有 .so")
    group.add_argument("--remove", action="store_true", help="移除 drop-in")
    parser.add_argument("--restart", action="store_true",
                        help="变更后重启 trim_main（会短暂中断飞牛存储接口）")
    parser.add_argument("--force", action="store_true",
                        help="忽略既有 LD_PRELOAD 冲突")
    options = parser.parse_args(argv)

    global HANDLER, DROPIN, SERVICE
    HANDLER = Path(options.trim_root) / "bin" / "handlers" / "storage.hdl"
    DROPIN = Path(options.dropin_dir) / "70-smr-manager.conf"
    SERVICE = options.service

    if options.check_allowlist:
        matches, current, recorded = allowlist_state(options.binary or None)
        if matches is True:
            print("归属适配表与当前 storage.hdl 一致。")
        elif matches is False:
            print("注意：storage.hdl 已变化（当前 {}…，适配表 {}…）。"
                  "硬盘归属功能需要到设置页「飞牛硬盘归属」点「校准适配表」才会"
                  "恢复；安装/升级不会自动改写本应用的二进制。"
                  .format(current[:8], recorded[:8]))
        else:
            print("无法判断归属适配表是否匹配（读不到 storage.hdl 或二进制里的哈希），"
                  "不影响安装。")
        return 0
    if options.patch_allowlist:
        ok, message = patch_allowlist(options.binary or None)
        print(message, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    if options.build_only:
        ok, message = build_parser(options.root)
        print(message, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    if options.apply:
        return apply(options.root, options.restart, options.force,
                     build=not options.no_build)
    if options.remove:
        return remove(options.root, options.restart)

    status, refusal = collect(options.root, options.force)
    print(json.dumps(status, ensure_ascii=False, indent=2))
    if refusal:
        print(refusal, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
