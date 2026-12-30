#!/usr/bin/env python3
"""Unit tests for the compiler toolchain as a *soft* dependency.

The compat layer (smr-parser / fnos-mountshim / fnos-trimaclshim) is compiled on
the target box, so a box without gcc/make/binutils installs the package fine and
then silently loses attribution, member-disk display and trimacl.  The point of
these checks is exactly that story:

  * the toolchain is probed and auto-installable like every other dependency;
  * a missing toolchain is only a *warning*: status/degraded, rc=0, and the
    FPK install keeps going (nothing here may ever abort it);
  * the two compile entry points (parser_inject / mountshim_inject) say what is
    missing in readable Chinese instead of leaking a subprocess error;
  * the backend's --check-deps tier table (hard vs compat) still classifies the
    compiler tools as compat, which is what keeps its exit code 0.

Everything runs against a fake host, like deps_test.py: no apt, no network, no
real compiler, no root.
"""

import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "app", "bin"))
import deps          # noqa: E402
import mountshim_inject  # noqa: E402
import parser_inject  # noqa: E402


# The 64-bit x86-64 ELF header "ELF" + ELFCLASS64 ... e_machine = 0x3e.
FAKE_ELF = (b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 10 + b"\x3e\x00")

COMPILER_TOOLS = ("gcc", "make", "ld")

FORMAT_TOOLS = {
    "mkfs.ext4": ("/usr/sbin/mkfs.ext4", "mke2fs 1.47.0"),
    "mkfs.xfs": ("/usr/sbin/mkfs.xfs", "mkfs.xfs version 6.16.0"),
    "mkfs.btrfs": ("/usr/sbin/mkfs.btrfs", "btrfs-progs v6.9"),
    "mkzonefs": ("/usr/sbin/mkzonefs", "mkzonefs, part of zonefs-tools v1.6.0"),
    "mkfs.f2fs": ("/usr/sbin/mkfs.f2fs", "mkfs.f2fs 1.15.0 (2022-05-13)"),
    "dmzadm": ("compat/dmzadm", ""),
}
SYSTEM_TOOLS = {
    "dmsetup": ("/usr/sbin/dmsetup", "dmsetup version 2.03.16"),
    "psql": ("/usr/bin/psql", "psql (PostgreSQL) 15.8"),
    "lvs": ("/usr/sbin/lvs", "LVM version: 2.03.16(2) (2022-05-18)"),
}
# The same box without mkfs.xfs: the only way to get it is a source build.
NO_XFS_TOOLS = dict({name: value for name, value in FORMAT_TOOLS.items()
                     if name != "mkfs.xfs"}, **SYSTEM_TOOLS)

VERSIONS = {
    "mkfs.xfs": "mkfs.xfs version 6.16.0",
    "mkfs.btrfs": "btrfs-progs v6.9",
    "mkzonefs": "mkzonefs, part of zonefs-tools v1.6.0",
    "mkfs.ext4": "mke2fs 1.47.0",
    "mkfs.f2fs": "mkfs.f2fs 1.15.0 (2022-05-13)",
    "dmsetup": "dmsetup version 2.03.16",
    "psql": "psql (PostgreSQL) 15.8",
    "lvs": "LVM version: 2.03.16(2) (2022-05-18)",
    "gcc": "gcc (Debian 12.2.0-14) 12.2.0",
    "make": "GNU Make 4.3",
    "ld": "GNU ld (GNU Binutils for Debian) 2.40",
}

# Binary name each apt package provides, so an apt install can materialise it.
PACKAGES = {"gcc": "gcc", "make": "make", "binutils": "ld",
            "xfsprogs": "mkfs.xfs"}


class FakeHost:
    """A fake fnOS host with the formatting tools present.

    toolchain=False removes gcc/make/binutils, which is the case these tests
    are about.  apt=True (default) makes apt_get able to provide every package
    in PACKAGES; apt_update_ok=False simulates a box with no usable mirror.
    """

    def __init__(self, tools=None, packages=None, apt=True, apt_update_ok=True,
                 toolchain=True, download_ok=False, build_ok=False):
        self.tools = dict(tools if tools is not None else
                          dict(FORMAT_TOOLS, **SYSTEM_TOOLS))
        self.packages = dict(PACKAGES if packages is None else packages)
        self.apt = apt
        self.apt_update_ok = apt_update_ok
        self.download_ok = download_ok
        self.build_ok = build_ok
        self.binaries = {"apt-get": "/usr/bin/apt-get",
                         "dpkg-query": "/usr/bin/dpkg-query",
                         "tar": "/usr/bin/tar"}
        if toolchain:
            self.binaries.update({name: "/usr/bin/" + name
                                  for name in COMPILER_TOOLS})
            self.binaries["cc"] = "/usr/bin/cc"
        self.calls = []

    def which(self, name):
        if name in self.tools:
            return self.tools[name][0]
        return self.binaries.get(name, "")

    def disk_free(self, path):
        return (100 << 30, 1 << 30, 99 << 30)

    def download(self, url, path):
        self.calls.append(["download", url])
        return (True, "") if self.download_ok else (False, "下载失败：网络不可达")

    def runner(self, command, timeout=None, cwd=None, env=None):
        command = [str(part) for part in command]
        self.calls.append(command)
        base = os.path.basename(command[0])
        if base == "apt-get":
            return self._apt_get(command)
        if base in self.tools:
            return 0, self.tools[base][1]
        if base in VERSIONS and command[1:2] in (["--version"], ["-V"], []):
            return 0, VERSIONS[base]
        if base == "tar":
            return 0, "tar: ok"
        if base == "make":
            # A source build only works when make is already on the box; that is
            # exactly the coupling the install order has to respect.
            if not self.which("make"):
                return 127, "make: command not found"
            if command[1:2] == ["install"] and self.build_ok:
                self.tools["mkfs.xfs"] = ("/usr/sbin/mkfs.xfs",
                                          "mkfs.xfs version 6.16.0")
            return 0, ""
        if command[0].endswith("configure"):
            return 0, ""
        return 127, "没有这个命令"

    def _apt_get(self, command):
        if command[1:2] == ["clean"]:
            return 0, ""
        if command[1:2] == ["update"]:
            return (0, "已更新") if self.apt_update_ok else (100, "E: 无法连接软件源")
        if command[1:2] != ["install"]:
            return 0, ""
        package = command[-1]
        binary = self.packages.get(package)
        if not self.apt or not binary:
            return 100, "E: 无法定位软件包 {}".format(package)
        self.binaries.setdefault(binary, "/usr/bin/" + binary)
        if package == "gcc":
            # Debian's gcc package provides /usr/bin/cc too.
            self.binaries.setdefault("cc", "/usr/bin/cc")
        return 0, "已安装 {}".format(package)

    # -- helpers ----------------------------------------------------------

    def worker(self, **kwargs):
        return deps.Deps(which=self.which, runner=self.runner,
                         disk_free=self.disk_free, download=self.download,
                         echo=False, align=False, **kwargs)

    def status(self, **kwargs):
        return self.worker(**kwargs).status()

    def install(self, **kwargs):
        worker = self.worker(**kwargs)
        return worker, worker.install()

    def commands(self, head):
        return [call for call in self.calls if call[:len(head)] == head]


def tool_of(report, name):
    for tool in report["tools"]:
        if tool["name"] == name:
            return tool
    raise AssertionError("no tool record for " + name)


def result_of(report, name):
    for item in report["results"]:
        if item["name"] == name:
            return item
    raise AssertionError("no install result for " + name)


ok = 0
total = 0


def check(name, fn):
    global ok, total
    total += 1
    try:
        fn()
        print("PASS " + name)
        ok += 1
    except AssertionError as error:
        print("FAIL " + name + " :: " + str(error))
    except Exception as error:
        print("ERROR " + name + " :: " + repr(error))


class no_compiler:
    """Context manager: make shutil.which pretend the toolchain is absent."""

    def __enter__(self):
        self.original = shutil.which

        def fake(name, *args, **kwargs):
            if name in ("gcc", "cc", "make", "ld"):
                return None
            return self.original(name, *args, **kwargs)

        shutil.which = fake
        return self

    def __exit__(self, *exc_info):
        shutil.which = self.original
        return False


def fake_compiler(directory):
    """An executable that pretends to be gcc and writes a valid ELF header."""
    path = os.path.join(directory, "gcc")
    body = ("#!/bin/sh\n"
            "out=\"\"\n"
            "prev=\"\"\n"
            "for arg in \"$@\"; do\n"
            "  if [ \"$prev\" = \"-o\" ]; then out=\"$arg\"; fi\n"
            "  prev=\"$arg\"\n"
            "done\n"
            "printf '\\177ELF\\002\\001\\001\\000' > \"$out\"\n"
            "printf '\\000\\000\\000\\000\\000\\000\\000\\000"
            "\\000\\000' >> \"$out\"\n"
            "printf '\\076\\000' >> \"$out\"\n")
    with open(path, "w") as handle:
        handle.write(body)
    os.chmod(path, 0o755)
    return path


class with_compiler:
    """Context manager: PATH lookup resolves gcc to the fake compiler."""

    def __init__(self, directory):
        self.path = fake_compiler(directory)

    def __enter__(self):
        self.original = shutil.which

        def fake(name, *args, **kwargs):
            if name in ("gcc", "cc"):
                return self.path
            if name == "make":
                return "/usr/bin/make"
            return self.original(name, *args, **kwargs)

        shutil.which = fake
        return self.path

    def __exit__(self, *exc_info):
        shutil.which = self.original
        return False


# ---------------------------------------------------------------------------
# the toolchain is part of the dependency system, in the soft tier
# ---------------------------------------------------------------------------

def t_toolchain_specs_are_compat_tier():
    specs = {spec["name"]: spec for spec in deps.DEFAULT_SPECS}
    for name, package in (("gcc", "gcc"), ("make", "make"), ("ld", "binutils")):
        spec = specs[name]
        assert spec["tier"] == "compat", spec
        assert spec["modes"] == ("compat-compile",), spec
        assert package in spec["packages"], spec
        assert spec["source"] is None, "no source fallback for a compiler"
        assert not spec.get("system"), "must be installable, not system-only"
        # "compat": True already means "ships in app/compat" upstream; the new
        # tier key must not collide with it or dmzadm would be treated as soft.
        assert specs["dmzadm"]["compat"] is True, specs["dmzadm"]
        assert specs["dmzadm"].get("tier") in (None, "format"), specs["dmzadm"]
check("specs: gcc/make/binutils are compat-tier, installable, no source build",
      t_toolchain_specs_are_compat_tier)


def t_missing_toolchain_is_a_warning_not_a_failure():
    report = FakeHost(toolchain=False).status()
    # The formatting tools are all there, so the report stays ok.
    assert report["ok"] is True, report["missing"]
    assert report["degraded"] is True, report
    assert report["compat_missing"] == list(COMPILER_TOOLS), report["compat_missing"]
    for name in COMPILER_TOOLS:
        tool = tool_of(report, name)
        assert tool["state"] == "missing", tool
        assert tool["tier"] == "compat" and tool["blocking"] is False, tool
        assert tool["installable"] is True, tool
        assert name in report["installable"], report["installable"]
    text = deps.render_status(report)
    assert "兼容层" in text, text
    assert "不中止安装" in text, text
    assert "兼容层降级" in text, text
check("status: a box without gcc is ok=true, degraded=true, one-click installable",
      t_missing_toolchain_is_a_warning_not_a_failure)


def t_toolchain_present_is_plain_normal():
    report = FakeHost().status()
    assert report["ok"] is True, report["missing"]
    assert report["degraded"] is False, report
    assert report["compat_missing"] == [], report["compat_missing"]
    for name in COMPILER_TOOLS:
        tool = tool_of(report, name)
        assert tool["state"] == "ok", tool
        assert tool["tier"] == "compat", tool
        assert tool["version"], "a --version probe must report a version: " + name
    text = deps.render_status(report)
    assert "兼容层降级" not in text, text
    assert "兼容层编译工具" in text, text
check("status: a compiler-equipped machine reports nothing degraded",
      t_toolchain_present_is_plain_normal)


def t_missing_toolchain_install_keeps_ok_and_rc():
    # No usable mirror and no source fallback: apt cannot provide the compiler.
    host = FakeHost(toolchain=False, apt_update_ok=False)
    worker, report = host.install()
    for name in COMPILER_TOOLS:
        item = result_of(report, name)
        assert item["action"] == "failed", item
        assert item["tier"] == "compat", item
        assert "只影响兼容层" in item["message"], item["message"]
    # Nothing about a missing compiler may mark the run failed: --install still
    # has to exit 0, because install_callback calls it through "set -e".
    assert report["ok"] is True, report["counts"]
    assert report["hard_failed"] == [], report["hard_failed"]
    assert report["degraded"] is True, report
    assert report["counts"]["soft_failed"] == 3, report["counts"]
    assert report["counts"]["failed"] == 3, report["counts"]
    assert "兼容层" in report["compat_warning"], report["compat_warning"]
    assert "一键补齐依赖" in report["compat_warning"], report["compat_warning"]
    text = deps.render_install(report)
    assert "核心依赖就绪" in text, text
    assert "兼容层" in text, text
    assert "只降级" in text, text
    assert "仍然中止" not in text, text
    assert worker is not None
check("install: a compiler that cannot be installed is a warning, ok stays true",
      t_missing_toolchain_install_keeps_ok_and_rc)


def t_missing_toolchain_is_installed_by_apt():
    host = FakeHost(toolchain=False)
    worker, report = host.install()
    for name in COMPILER_TOOLS:
        item = result_of(report, name)
        assert item["action"] == "installed", item
        assert item["method"] == "apt", item
    assert report["ok"] is True, report["counts"]
    assert report["degraded"] is False, report["compat_missing"]
    assert report["counts"]["installed"] == 3, report["counts"]
    installed = [call[-1] for call in host.commands(["apt-get", "install"])]
    for package in ("gcc", "make", "binutils"):
        assert package in installed, installed
    # A plain package, never a backports tier: the compiler carries no minimum.
    for call in host.commands(["apt-get", "install"]):
        assert "-t" not in call, call
check("install: a missing compiler is pulled in by apt without a version pin",
      t_missing_toolchain_is_installed_by_apt)


def t_hard_failure_still_fails_the_run():
    """The soft tier must not swallow a real failure."""
    # No usable mirror: the compiler cannot be installed and the formatting
    # tools are missing, so both tiers report a failure — the run must be red.
    host = FakeHost(toolchain=False, apt_update_ok=False,
                    tools=dict(SYSTEM_TOOLS,
                               **{"dmzadm": ("compat/dmzadm", "")}))
    worker, report = host.install()
    assert report["ok"] is False, report["counts"]
    assert "mkfs.btrfs" in report["hard_failed"], report["hard_failed"]
    for name in COMPILER_TOOLS:
        assert name not in report["hard_failed"], report["hard_failed"]
    assert report["counts"]["soft_failed"] == 3, report["counts"]
check("install: a missing formatting tool still fails the run (tiers stay apart)",
      t_hard_failure_still_fails_the_run)


def t_compiler_installed_before_the_source_build():
    """空机器上一轮补齐：先装 make/gcc，源码兜底才可能成功。

    mkfs.xfs 在表里排在编译工具链前面，源码兜底又要用 make/cc。若 install()
    照表顺序跑，这一轮必然停在「缺少 make，无法编译」，得跑第二次才成功；排序
    后一次就能装好。
    """
    host = FakeHost(toolchain=False, tools=NO_XFS_TOOLS,
                    packages={"gcc": "gcc", "make": "make", "binutils": "ld"},
                    download_ok=True, build_ok=True)
    worker, report = host.install()
    xfs = result_of(report, "mkfs.xfs")
    assert xfs["action"] == "installed" and xfs["method"] == "source", xfs
    installs = [call[-1] for call in host.commands(["apt-get", "install"])]
    assert installs[:3] == ["gcc", "make", "binutils"], \
        "编译工具链必须先装：" + str(installs)
    steps = [step["step"] for step in xfs["steps"]]
    assert "编译" in steps and "安装" in steps, steps
    assert report["ok"] is True and report["degraded"] is False, report["counts"]
check("install: the toolchain is installed before a formatter's source build",
      t_compiler_installed_before_the_source_build)


def t_source_build_reports_missing_make():
    """make 补不上时，源码兜底要明说缺少 make，而不是只甩 make 的报错。"""
    host = FakeHost(toolchain=False, tools=NO_XFS_TOOLS,
                    packages={"gcc": "gcc"}, download_ok=True, build_ok=True)
    worker, report = host.install()
    xfs = result_of(report, "mkfs.xfs")
    assert xfs["action"] == "failed", xfs
    detail = " ".join(step["detail"] for step in xfs["steps"])
    assert "缺少 make" in detail, xfs["steps"]
check("install: a missing make is named explicitly when a source build cannot run",
      t_source_build_reports_missing_make)


def t_journal_records_degradation():
    with tempfile.TemporaryDirectory() as var:
        FakeHost(toolchain=False, apt_update_ok=False).worker(var=var).install()
        record = json.loads(open(os.path.join(var, deps.JOURNAL)).read())
    assert record["ok"] is True, record
    assert record["degraded"] is True, record
    assert sorted(record["compat_missing"]) == sorted(COMPILER_TOOLS), record
    tiers = {item["name"]: item.get("tier") for item in record["results"]}
    assert tiers["gcc"] == "compat", tiers
check("install: deps-install.json keeps the degradation for the page",
      t_journal_records_degradation)


def t_cli_never_aborts():
    """--install and --status must both exit 0, degraded or not.

    This is the contract install_callback relies on: it runs the script directly
    (not under set +e) in the earlier step, so a non-zero exit would abort the
    FPK install.
    """
    for argv in (["--status", "--json", "--no-apt", "--no-build"],
                 ["--install", "--json", "--no-apt", "--no-build"]):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = deps.main(argv)
        assert code == 0, (argv, code)
        payload = json.loads(buffer.getvalue())
        assert "ok" in payload, payload
check("cli: --status and --install both exit 0 (never aborts the FPK install)",
      t_cli_never_aborts)


# ---------------------------------------------------------------------------
# the compile step explains a missing compiler instead of leaking subprocess
# ---------------------------------------------------------------------------

def _root_with_sources(*names):
    root = tempfile.mkdtemp(prefix="smr-compat-")
    compat = os.path.join(root, "compat")
    os.makedirs(compat)
    for name in names:
        with open(os.path.join(compat, name), "w") as handle:
            handle.write("/* test */\n")
    return root


def t_parser_inject_reports_missing_compiler():
    root = _root_with_sources("smr-parser.c")
    with no_compiler():
        ok_flag, message = parser_inject.build_parser(root)
    assert ok_flag is False, message
    assert "gcc" in message, message
    assert "一键补齐依赖" in message, message
    assert "兼容层" in message, message
    assert "不受影响" in message, message
    assert "No such file" not in message, message
    assert "Errno" not in message, message
    assert not os.path.exists(os.path.join(root, "compat", "smr-parser.so")), \
        "a failed build must not leave a .so behind"
    shutil.rmtree(root, ignore_errors=True)
check("parser_inject: missing compiler yields a readable reason, no subprocess error",
      t_parser_inject_reports_missing_compiler)


def t_parser_inject_builds_with_compiler():
    root = _root_with_sources("smr-parser.c")
    with tempfile.TemporaryDirectory() as scratch, with_compiler(scratch):
        ok_flag, message = parser_inject.build_parser(root)
    assert ok_flag is True, message
    target = os.path.join(root, "compat", "smr-parser.so")
    assert os.path.isfile(target), message
    with open(target, "rb") as handle:
        assert handle.read(4) == b"\x7fELF", "the compiled output must be an ELF"
    shutil.rmtree(root, ignore_errors=True)
check("parser_inject: a present compiler still compiles and installs the .so",
      t_parser_inject_builds_with_compiler)


def t_mountshim_reports_missing_compiler():
    root = _root_with_sources("fnos-mountshim.c", "fnos-trimaclshim.c")
    with no_compiler():
        try:
            mountshim_inject.build(root)
            raise AssertionError("build() must report a missing compiler")
        except RuntimeError as error:
            message = str(error)
    assert "gcc" in message, message
    assert "一键补齐依赖" in message, message
    assert "兼容层" in message, message
    # One paragraph, not the same one twice for both libraries.
    assert message.count("缺少 gcc") == 1, message
    assert "Errno" not in message and "No such file" not in message, message
    shutil.rmtree(root, ignore_errors=True)
check("mountshim_inject: missing compiler yields one readable reason, not Errno",
      t_mountshim_reports_missing_compiler)


def t_mountshim_cli_degrades_instead_of_crashing():
    root = _root_with_sources("fnos-mountshim.c", "fnos-trimaclshim.c")
    out, err = io.StringIO(), io.StringIO()
    with no_compiler(), redirect_stdout(out), redirect_stderr(err):
        code = mountshim_inject.main(["--build", "--apply", "--root", root,
                                      "--unit-dir", os.path.join(root, "units")])
    text = out.getvalue() + err.getvalue()
    assert code == 1, (code, text)
    assert "兼容层编译未完成（安装继续）" in err.getvalue(), text
    assert "一键补齐依赖" in text, text
    assert "Traceback" not in text, text
    shutil.rmtree(root, ignore_errors=True)
check("mountshim_inject: --build --apply degrades with a reason and exit code 1",
      t_mountshim_cli_degrades_instead_of_crashing)


def t_mountshim_builds_and_writes_dropin_with_compiler():
    root = _root_with_sources("fnos-mountshim.c", "fnos-trimaclshim.c")
    with tempfile.TemporaryDirectory() as scratch, with_compiler(scratch):
        built = mountshim_inject.build(root)
        assert built["problems"] == [], built["problems"]
        assert len(built["outputs"]) == 2, built
        for item in built["outputs"]:
            assert item["bytes"] == len(FAKE_ELF), item
        units = os.path.join(root, "units")
        result = mountshim_inject.apply(root, unit_dir=units,
                                        run=lambda *args, **kwargs: (0, ""))
    assert result["ok"] is True, result
    text = result["text"]
    assert "fnos-mountshim.so" in text and "fnos-trimaclshim.so" in text, text
    assert "LD_PRELOAD=" in text, text
    shutil.rmtree(root, ignore_errors=True)
check("mountshim_inject: a present compiler builds both libraries and writes the drop-in",
      t_mountshim_builds_and_writes_dropin_with_compiler)


# ---------------------------------------------------------------------------
# the backend's --check-deps tier table (source guard)
# ---------------------------------------------------------------------------

def t_check_deps_keeps_the_compiler_in_the_compat_tier():
    """--check-deps returns 0 unless a *hard* item is missing.

    The decision lives in the Rust backend, which cannot run on macOS, so the
    rule is guarded at its source: the compiler tools have to stay "compat",
    and the exit code must keep depending on hard_ok alone.
    """
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "..", "..", "host-smr-rs", "crates", "fn-host-smr",
                        "src")
    data = os.path.join(base, "backend", "data.rs")
    main = os.path.join(base, "main.rs")
    if not (os.path.isfile(data) and os.path.isfile(main)):
        print("     (skipped: Rust backend source not present next to the FPK)")
        return
    with open(data, encoding="utf-8") as handle:
        source = handle.read()
    start = source.find("pub const DEP_CHECKS")
    assert start >= 0, "DEP_CHECKS 应当作为常量存在，测试才能钉住分级"
    table = source[start:source.find("];", start)]
    for name in ("gcc", "make", "ld"):
        # 条目可能跨行排版，正则必须容忍空白与换行。
        categories = re.findall(r'\(\s*"' + name + r'",\s*"(hard|compat)"', table)
        assert categories, "依赖表里缺少 {} 的分级".format(name)
        assert set(categories) == {"compat"}, \
            "{} 只能是 compat，否则一台没装编译器的机器就装不上包：{}".format(
                name, categories)
    with open(main, encoding="utf-8") as handle:
        entry = handle.read()
    assert "if report.hard_ok" in entry, "rc must depend on hard_ok only"
    assert "compat_ok" in entry, "compat_ok should still be reported"
check("check-deps: compiler tools are compat, and rc depends on hard_ok only",
      t_check_deps_keeps_the_compiler_in_the_compat_tier)


print("\n{}/{} passed".format(ok, total))
sys.exit(0 if ok == total else 1)
