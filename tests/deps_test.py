#!/usr/bin/env python3
"""Unit tests for app/bin/deps.py.

These lock down the install policy, not the tools: every case runs against a
fake machine, so nothing here needs root, apt, a network or a zoned disk.  Each
check answers one requirement of the FPK dependency work:

  * a machine that already has the tools must not run apt at all;
  * a too-old tool must be upgraded, and an apt release that is still too old
    must fall through to backports (and stop as soon as it is good enough);
  * a missing tool with an apt package must be installed by apt;
  * a failed apt must fall back to a source build, and a failed build must be
    reported, never raised;
  * too little free space must skip the build and say why;
  * a timeout must abort the attempt instead of hanging the installer;
  * system components (dmsetup / psql / lvs) must be probed only.
"""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "app", "bin"))
import deps  # noqa: E402


MB = 1024 * 1024
FAT = 20 * 1024 * MB

XFS_OK = ("/usr/sbin/mkfs.xfs", "mkfs.xfs version 6.15.0")
XFS_OLD = ("/usr/sbin/mkfs.xfs", "mkfs.xfs version 6.1.0")
BTRFS_OK = ("/usr/sbin/mkfs.btrfs", "btrfs-progs v6.2")
ZONEFS_OK = ("/usr/sbin/mkzonefs", "mkzonefs, part of zonefs-tools v1.6.0")
EXT4_OK = ("/usr/sbin/mkfs.ext4", "mke2fs 1.47.0")
F2FS_OK = ("/usr/sbin/mkfs.f2fs", "mkfs.f2fs 1.15.0 (2022-05-13)")
DMZADM = ("app/compat/dmzadm", "")
DMSETUP = ("/usr/sbin/dmsetup", "dmsetup version 2.03.16")
PSQL = ("/usr/bin/psql", "psql (PostgreSQL) 15.8")
LVS = ("/usr/sbin/lvs", "LVM version: 2.03.16(2) (2022-05-18)")

HEALTHY = {"mkfs.xfs": XFS_OK, "mkfs.btrfs": BTRFS_OK, "mkzonefs": ZONEFS_OK,
           "mkfs.ext4": EXT4_OK, "mkfs.f2fs": F2FS_OK,
           "dmzadm": DMZADM, "dmsetup": DMSETUP, "psql": PSQL, "lvs": LVS}
# Everything except mkfs.xfs, for the upgrade cases.
WITHOUT_XFS = {"mkfs.btrfs": BTRFS_OK, "mkzonefs": ZONEFS_OK,
               "mkfs.ext4": EXT4_OK, "mkfs.f2fs": F2FS_OK, "dmzadm": DMZADM,
               "dmsetup": DMSETUP, "psql": PSQL, "lvs": LVS}
# Only the shipped binary, so both mkfs paths get exercised.
BARE = {"dmzadm": DMZADM, "dmsetup": DMSETUP, "psql": PSQL, "lvs": LVS}


class Machine:
    """A fake host: which/runner/disk_free/download all injected into Deps.

    tools    name -> (path, --version output)
    packages (package, tier or None) -> (path, output) that apt can provide
    build    keyword found in the tarball URL -> (path, output) materialised
             when that source build passes
    """

    def __init__(self, tools=None, packages=None, apt=True, apt_update_ok=True,
                 free_bytes=FAT, download_ok=False, build_ok=False,
                 build_tools=None, timeouts=(), toolchain=True):
        self.tools = {name: {"path": value[0], "output": value[1]}
                      for name, value in (tools or {}).items()}
        self.packages = dict(packages or {})
        self.apt = apt
        self.apt_update_ok = apt_update_ok
        self.free_bytes = free_bytes
        self.download_ok = download_ok
        self.build_ok = build_ok
        # keyed by a word that appears in the tarball URL (xfsprogs, zonefs),
        # so a build only materialises the tool whose source was just fetched
        self.build_tools = dict(build_tools or {})
        self.building = None
        self.timeouts = set(timeouts)
        # The C toolchain is a soft dependency: the default machine has one so
        # the formatting cases stay focused on formatting, and a case that
        # simulates a bare fnOS box passes toolchain=False.
        self.binaries = {"apt-get": "/usr/bin/apt-get",
                         "dpkg-query": "/usr/bin/dpkg-query",
                         "tar": "/usr/bin/tar", "make": "/usr/bin/make",
                         "cc": "/usr/bin/cc"}
        if toolchain:
            self.binaries.update({"gcc": "/usr/bin/gcc", "ld": "/usr/bin/ld"})
        self.calls = []
        self.envs = []

    # -- injected collaborators -------------------------------------------

    def which(self, name):
        if name in self.tools:
            return self.tools[name]["path"]
        if name == "apt-get" and not self.apt:
            return ""
        return self.binaries.get(name, "")

    def disk_free(self, path):
        return (FAT + self.free_bytes, FAT, self.free_bytes)

    def download(self, url, path):
        self.calls.append(["download", url])
        self.building = None
        for keyword in self.build_tools:
            if keyword in url:
                self.building = keyword
        if self.download_ok:
            return True, ""
        return False, "下载失败：网络不可达"

    def runner(self, command, timeout=None, cwd=None, env=None):
        command = [str(part) for part in command]
        self.calls.append(command)
        self.envs.append(dict(env or {}))
        base = os.path.basename(command[0])
        if base == "apt-get":
            return self._apt_get(command)
        if base in self.tools:
            return 0, self.tools[base]["output"]
        if base == "tar":
            return self._answer("解压源码", 0, "tar: ok")
        if base in ("gcc", "ld", "cc") and command[1:] in (["--version"], ["-V"]):
            return 0, {"gcc": "gcc (Debian 12.2.0-14) 12.2.0",
                       "cc": "cc (Debian 12.2.0-14) 12.2.0",
                       "ld": "GNU ld (GNU Binutils for Debian) 2.40"}[base]
        if base == "make" and command[1:2] == ["--version"]:
            return 0, "GNU Make 4.3"
        if base == "make":
            installing = command[1:2] == ["install"]
            label = "安装" if installing else "编译"
            if self.build_ok and installing:
                self._materialise()
            return self._answer(label, 0 if self.build_ok else 2,
                                "" if self.build_ok else
                                "make: *** [Makefile:12: mkzonefs] Error 1")
        if command[0].endswith("autogen.sh"):
            return self._answer("生成 configure", 0, "")
        if base == "cc" or command[0].endswith("configure"):
            return self._answer("配置编译", 0, "")
        return 127, "没有这个命令"

    def _materialise(self):
        entry = self.build_tools.get(self.building)
        if not entry:
            return
        path, output = entry
        self.tools[os.path.basename(path)] = {"path": path, "output": output}

    def _answer(self, label, code, detail):
        if label in self.timeouts:
            return deps.TIMEOUT_RC, "命令超时"
        return code, detail

    def _apt_get(self, command):
        if command[1:2] == ["clean"]:
            return 0, ""
        if command[1:2] == ["update"]:
            if "apt-get update" in self.timeouts:
                return deps.TIMEOUT_RC, "命令超时"
            if not self.apt:
                return 127, "apt-get: 没有这个命令"
            return (0, "已更新") if self.apt_update_ok else (100, "E: 无法连接软件源")
        if command[1:2] != ["install"]:
            return 0, ""
        if "apt-get install" in self.timeouts:
            return deps.TIMEOUT_RC, "命令超时"
        tier = None
        if "-t" in command:
            tier = command[command.index("-t") + 1]
        package = command[-1]
        entry = self.packages.get((package, tier))
        if not entry:
            return 100, "E: 无法定位软件包 {}".format(package)
        path, output = entry
        self.tools[os.path.basename(path)] = {"path": path, "output": output}
        return 0, "已安装 {}".format(package)

    # -- helpers -----------------------------------------------------------

    def commands(self, head):
        return [call for call in self.calls if call[:len(head)] == head]

    def worker(self, **kwargs):
        return deps.Deps(which=self.which, runner=self.runner,
                         disk_free=self.disk_free, download=self.download,
                         echo=False, align=False, **kwargs)

    def install(self, **kwargs):
        worker = self.worker(**kwargs)
        return worker, worker.install()

    def status(self, **kwargs):
        return self.worker(**kwargs).status()


def result_of(report, name):
    for item in report["results"]:
        if item["name"] == name:
            return item
    raise AssertionError("no result for " + name)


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


# ---------------------------------------------------------------------------
# probing
# ---------------------------------------------------------------------------

def t_parse_version():
    assert deps.parse_version("mkfs.xfs version 6.15.0") == (6, 15, 0)
    assert deps.parse_version("btrfs-progs v6.2") == (6, 2, 0)
    assert deps.parse_version("mkzonefs, part of zonefs-tools v1.6.0") == (1, 6, 0)
    assert deps.parse_version("dmsetup version 2.03.16") == (2, 3, 16)
    assert deps.parse_version("") is None
    assert deps.parse_version("no version here") is None
check("probe: the version line of every tool parses", t_parse_version)


def t_status_shape():
    machine = Machine(tools={"mkfs.btrfs": BTRFS_OK, "mkfs.ext4": EXT4_OK, "mkfs.f2fs": F2FS_OK,
                           "dmzadm": DMZADM,
                             "dmsetup": DMSETUP, "psql": PSQL, "lvs": LVS})
    report = machine.status()
    names = [tool["name"] for tool in report["tools"]]
    assert names == ["mkfs.ext4", "mkfs.xfs", "mkfs.btrfs", "mkzonefs", "mkfs.f2fs", "dmzadm",
                     "dmsetup", "psql", "lvs", "gcc", "make", "ld"], names
    assert report["ok"] is False, "a missing mkfs.xfs must not report ok"
    assert "mkfs.xfs" in report["installable"], report["installable"]
    assert "psql" not in report["installable"], "system tools are not installable"
    xfs = [tool for tool in report["tools"] if tool["name"] == "mkfs.xfs"][0]
    assert xfs["state"] == "missing" and xfs["version"] == "", xfs
    btrfs = [tool for tool in report["tools"] if tool["name"] == "mkfs.btrfs"][0]
    assert btrfs["state"] == "ok" and btrfs["version"] == "6.2.0", btrfs
    # The compiler toolchain is reported, but in the soft tier: it must not
    # make report["ok"] false nor be listed as blocking.
    for name in ("gcc", "make", "ld"):
        tool = [item for item in report["tools"] if item["name"] == name][0]
        assert tool["tier"] == "compat" and tool["blocking"] is False, tool
check("status: tool list, states and installable set", t_status_shape)


def t_status_flags_old_version():
    report = Machine(tools={"mkfs.xfs": XFS_OLD}).status()
    xfs = [tool for tool in report["tools"] if tool["name"] == "mkfs.xfs"][0]
    assert xfs["state"] == "old", xfs
    assert xfs["version"] == "6.1.0" and xfs["minimum"] == "6.15.0", xfs
    assert "6.15" in xfs["reason"], xfs["reason"]
check("status: a too-old tool reports both versions", t_status_flags_old_version)


def t_dmzadm_from_compat_directory():
    with tempfile.TemporaryDirectory() as root:
        compat = os.path.join(root, "compat")
        os.makedirs(compat)
        binary = os.path.join(compat, "dmzadm")
        with open(binary, "w") as handle:
            handle.write("#!/bin/sh\n")
        os.chmod(binary, 0o755)
        report = Machine(tools={}).status(root=root)
    dmzadm = [tool for tool in report["tools"] if tool["name"] == "dmzadm"][0]
    assert dmzadm["ok"] is True, dmzadm
    assert dmzadm["path"].endswith(os.path.join("compat", "dmzadm")), dmzadm["path"]
check("probe: dmzadm comes from the package before PATH", t_dmzadm_from_compat_directory)


# ---------------------------------------------------------------------------
# "already fine must stay cheap"
# ---------------------------------------------------------------------------

def t_source_built_tool_counts_as_satisfied():
    """A hand-built xfsprogs must count: no dpkg, no package, just --version.

    This is the real NAS case: xfsprogs 6.15 and zonefs-tools were compiled
    from source into /usr/local/sbin, so nothing in dpkg knows about them.
    """
    machine = Machine(tools={
        "mkfs.xfs": ("/usr/local/sbin/mkfs.xfs", "mkfs.xfs version 6.15.0"),
        "mkzonefs": ("/usr/local/sbin/mkzonefs",
                     "mkzonefs, part of zonefs-tools v1.5.0"),
        "mkfs.btrfs": BTRFS_OK, "mkfs.ext4": EXT4_OK, "mkfs.f2fs": F2FS_OK, "dmzadm": DMZADM,
        "dmsetup": DMSETUP, "psql": PSQL, "lvs": LVS})
    report = machine.status()
    assert report["ok"] is True, report["missing"]
    xfs = [tool for tool in report["tools"] if tool["name"] == "mkfs.xfs"][0]
    assert xfs["state"] == "ok" and xfs["version"] == "6.15.0", xfs
    worker, installed = machine.install()
    assert installed["counts"]["installed"] == 0, installed["counts"]
    assert machine.commands(["apt-get"]) == [], "no apt for a source-built tool"
check("probe: a source-built tool (not from apt) counts as satisfied",
      t_source_built_tool_counts_as_satisfied)

def t_satisfied_machine_never_touches_apt():
    machine = Machine(tools=HEALTHY)
    worker, report = machine.install()
    assert report["ok"] is True, report["counts"]
    assert report["counts"]["installed"] == 0, report["counts"]
    assert report["counts"]["failed"] == 0, report["counts"]
    assert machine.commands(["apt-get"]) == [], \
        "apt must not run at all: " + str(machine.commands(["apt-get"]))
    assert machine.commands(["download"]) == [], "no download expected"
check("install: a satisfied machine installs nothing and runs no apt",
      t_satisfied_machine_never_touches_apt)


def t_second_run_is_idempotent():
    machine = Machine(tools=WITHOUT_XFS,
                      packages={("xfsprogs", "bookworm-backports"): XFS_OK})
    worker, first = machine.install()
    assert result_of(first, "mkfs.xfs")["action"] == "installed", first["counts"]
    updates = len(machine.commands(["apt-get", "update"]))
    second = worker.install()
    assert updates == 1, "apt-get update must run once per run, got " + str(updates)
    assert result_of(second, "mkfs.xfs")["action"] == "none", \
        result_of(second, "mkfs.xfs")
    assert len(machine.commands(["apt-get", "install"])) == 2, \
        "a satisfied tool must not be installed again: " + \
        str(machine.commands(["apt-get", "install"]))
check("install: a satisfied tool is never installed twice", t_second_run_is_idempotent)


# ---------------------------------------------------------------------------
# apt path
# ---------------------------------------------------------------------------

def t_missing_tool_installed_by_apt():
    machine = Machine(tools=WITHOUT_XFS,
                      packages={("xfsprogs", None): XFS_OK})
    worker, report = machine.install()
    xfs = result_of(report, "mkfs.xfs")
    assert xfs["action"] == "installed" and xfs["method"] == "apt", xfs
    assert xfs["version"] == "6.15.0", xfs
    assert report["counts"]["installed"] == 1, report["counts"]
    assert report["ok"] is True, report["counts"]
    installs = machine.commands(["apt-get", "install"])
    assert installs and installs[0][-1] == "xfsprogs", installs
    assert "--no-install-recommends" in installs[0], installs
check("install: a missing tool with an apt package is installed by apt",
      t_missing_tool_installed_by_apt)


def t_old_tool_upgrades_through_backports():
    machine = Machine(tools=dict(WITHOUT_XFS, **{"mkfs.xfs": XFS_OLD}),
                      packages={("xfsprogs", None): XFS_OLD,
                                ("xfsprogs", "bookworm-backports"): XFS_OK})
    worker, report = machine.install()
    xfs = result_of(report, "mkfs.xfs")
    assert xfs["action"] == "installed" and xfs["method"] == "apt", xfs
    tiers = [call[call.index("-t") + 1] for call in
             machine.commands(["apt-get", "install"]) if "-t" in call]
    assert tiers == ["bookworm-backports"], tiers
    first = machine.commands(["apt-get", "install"])[0]
    assert "-t" not in first, "the plain package must be tried before a tier"
check("install: a too-old tool falls through to backports and stops there",
      t_old_tool_upgrades_through_backports)


def t_apt_is_noninteractive_and_cleans():
    machine = Machine(tools=dict(WITHOUT_XFS, **{"mkfs.xfs": XFS_OLD}),
                      packages={("xfsprogs", None): XFS_OK})
    worker, report = machine.install()
    assert result_of(report, "mkfs.xfs")["action"] == "installed", report["counts"]
    apt_calls = 0
    for index, call in enumerate(machine.calls):
        if call[:1] != ["apt-get"]:
            continue
        apt_calls += 1
        assert machine.envs[index].get("DEBIAN_FRONTEND") == "noninteractive", \
            "apt without DEBIAN_FRONTEND=noninteractive: " + str(call)
    assert apt_calls, "apt should have run"
    assert machine.commands(["apt-get", "clean"]), "apt-get clean must run"
check("install: apt is non-interactive and cleans its cache",
      t_apt_is_noninteractive_and_cleans)


def t_network_down_skips_apt():
    machine = Machine(tools=dict(WITHOUT_XFS, **{"mkfs.xfs": XFS_OLD}),
                      apt_update_ok=False, download_ok=False)
    worker, report = machine.install()
    xfs = result_of(report, "mkfs.xfs")
    assert xfs["action"] == "failed", xfs
    assert machine.commands(["apt-get", "update"]), "reachability must be tested"
    assert machine.commands(["apt-get", "install"]) == [], \
        "no install attempt after a failed update: " + \
        str(machine.commands(["apt-get", "install"]))
    assert any(step["result"] == "skipped" for step in xfs["steps"]), xfs["steps"]
    assert "软件源" in " ".join(report["log"]), report["log"]
    assert "下载" in xfs["message"] or "编译" in xfs["message"], xfs["message"]
check("install: an unreachable apt is skipped instead of hanging",
      t_network_down_skips_apt)


def t_apt_update_timeout_gives_up():
    machine = Machine(tools=dict(WITHOUT_XFS, **{"mkfs.xfs": XFS_OLD}),
                      timeouts=("apt-get update",))
    worker, report = machine.install()
    assert result_of(report, "mkfs.xfs")["action"] == "failed", report["counts"]
    log = " ".join(report["log"])
    assert str(deps.APT_UPDATE_TIMEOUT) in log, \
        "the {} second budget must be reported: {}".format(deps.APT_UPDATE_TIMEOUT, log)
check("install: an apt-get update timeout gives up on apt",
      t_apt_update_timeout_gives_up)


# ---------------------------------------------------------------------------
# source build path
# ---------------------------------------------------------------------------

def t_apt_fails_then_build_succeeds():
    machine = Machine(tools=BARE, packages={}, download_ok=True, build_ok=True,
                      build_tools={"zonefs": ZONEFS_OK})
    worker, report = machine.install()
    zonefs = result_of(report, "mkzonefs")
    assert zonefs["action"] == "installed", zonefs
    assert zonefs["method"] == "source", zonefs
    assert machine.commands(["make", "install"]), "the install step must run"
    steps = [step["step"] for step in zonefs["steps"]]
    assert "下载源码" in steps and "编译" in steps and "安装" in steps, steps
check("install: apt has no package, the source build succeeds",
      t_apt_fails_then_build_succeeds)


def t_build_failure_reports_instead_of_raising():
    machine = Machine(tools=BARE, packages={}, download_ok=True, build_ok=False)
    worker, report = machine.install()
    zonefs = result_of(report, "mkzonefs")
    assert zonefs["action"] == "failed", zonefs
    assert zonefs["ok"] is False, zonefs
    assert report["ok"] is False, "a failed tool must make the run not-ok"
    assert report["counts"]["failed"] >= 1, report["counts"]
    assert "失败" in zonefs["message"], zonefs["message"]
check("install: a build failure is reported, never raised",
      t_build_failure_reports_instead_of_raising)


def t_download_failure_is_reported():
    machine = Machine(tools=BARE, packages={}, download_ok=False)
    worker, report = machine.install()
    zonefs = result_of(report, "mkzonefs")
    assert zonefs["action"] == "failed", zonefs
    assert machine.commands(["make"]) == [], "must not build without a tarball"
    assert any("下载" in step["detail"] for step in zonefs["steps"]), zonefs["steps"]
check("install: an unreachable tarball fails cleanly",
      t_download_failure_is_reported)


def t_low_disk_space_skips_build():
    machine = Machine(tools=BARE, packages={}, download_ok=True, build_ok=True,
                      build_tools={"zonefs": ZONEFS_OK}, free_bytes=200 * MB)
    worker, report = machine.install()
    zonefs = result_of(report, "mkzonefs")
    assert zonefs["action"] == "failed", zonefs
    assert machine.commands(["download"]) == [], "must not download without space"
    assert machine.commands(["make"]) == [], "must not compile without space"
    skipped = [step for step in zonefs["steps"] if step["result"] == "skipped"]
    assert skipped and "空间不足" in skipped[0]["detail"], zonefs["steps"]
    assert "200" in skipped[0]["detail"], skipped[0]["detail"]
    assert "空间不足" in zonefs["message"], zonefs["message"]
check("install: low disk space skips the build and explains why",
      t_low_disk_space_skips_build)


def t_build_timeout_aborts():
    machine = Machine(tools=BARE, packages={}, download_ok=True, build_ok=True,
                      build_tools={"zonefs": ZONEFS_OK}, timeouts=("编译",))
    worker, report = machine.install()
    zonefs = result_of(report, "mkzonefs")
    assert zonefs["action"] == "failed", zonefs
    assert any(step["result"] == "failed" and "超时" in step["detail"]
               for step in zonefs["steps"]), zonefs["steps"]
    assert "超时" in zonefs["message"], zonefs["message"]
check("install: a build timeout aborts the attempt", t_build_timeout_aborts)


def t_build_budget_defaults():
    machine = Machine(tools=HEALTHY)
    worker = machine.worker()
    assert worker.build_timeout == 900, worker.build_timeout
    assert deps.BUILD_TIMEOUT == 900
    assert deps.APT_UPDATE_TIMEOUT == 60
    report = worker.status()
    assert report["host"]["build_space_bytes"] == deps.BUILD_SPACE_BYTES, report["host"]
check("install: the 900s build and 60s apt budgets are the defaults",
      t_build_budget_defaults)


# ---------------------------------------------------------------------------
# system components and disabled paths
# ---------------------------------------------------------------------------

def t_system_tools_are_probed_only():
    machine = Machine(tools={"mkfs.xfs": XFS_OK, "mkfs.btrfs": BTRFS_OK,
                             "mkzonefs": ZONEFS_OK, "mkfs.ext4": EXT4_OK, "mkfs.f2fs": F2FS_OK,
                             "dmzadm": DMZADM})
    worker, report = machine.install()
    for name in ("dmsetup", "psql", "lvs"):
        item = result_of(report, name)
        assert item["action"] == "skipped", item
        assert "系统" in item["message"], item["message"]
    installed = [call[-1] for call in machine.commands(["apt-get", "install"])]
    assert installed == [], "system tools must never be installed: " + str(installed)
    # 4 formatting tools + dmzadm + the 3 compat-tier compiler tools
    assert report["counts"]["total"] == 9, report["counts"]
check("install: dmsetup / psql / lvs are probed only",
      t_system_tools_are_probed_only)


def t_disabled_installation_is_skipped():
    machine = Machine(tools=BARE)
    worker, report = machine.install(allow_apt=False, allow_build=False)
    xfs = result_of(report, "mkfs.xfs")
    assert xfs["action"] == "skipped", xfs
    assert machine.commands(["apt-get"]) == [], "nothing may run when disabled"
    assert machine.commands(["download"]) == [], "nothing may be downloaded"
check("install: --no-apt --no-build skips without touching the machine",
      t_disabled_installation_is_skipped)


def t_one_broken_tool_does_not_abort():
    machine = Machine(tools=dict(HEALTHY, **{"mkfs.xfs": XFS_OLD}))
    worker = machine.worker()
    original = worker._install_one

    def exploding(spec):
        if spec["name"] == "mkfs.btrfs":
            raise RuntimeError("boom")
        return original(spec)
    worker._install_one = exploding
    report = worker.install()
    assert result_of(report, "mkfs.btrfs")["action"] == "failed", report["counts"]
    assert "boom" in result_of(report, "mkfs.btrfs")["message"]
    assert report["counts"]["total"] == 9, report["counts"]
    assert "异常" in " ".join(report["log"]), report["log"]
check("install: one broken tool does not abort the run",
      t_one_broken_tool_does_not_abort)


# ---------------------------------------------------------------------------
# CLI wiring (read-only: only --version probes run)
# ---------------------------------------------------------------------------

def t_status_is_strictly_read_only():
    """--status must never run apt, touch the network or write anything."""
    machine = Machine(tools=BARE)
    with tempfile.TemporaryDirectory() as var:
        worker = machine.worker(var=var)
        report = worker.status()
        assert report["tools"], report
        assert os.listdir(var) == [], \
            "status must not write into the var directory: " + str(os.listdir(var))
    assert machine.commands(["apt-get"]) == [], \
        "status must never call apt: " + str(machine.commands(["apt-get"]))
    assert machine.commands(["download"]) == [], "status must not download"
    for call in machine.calls:
        assert call[1:] in (["-V"], ["--version"]), \
            "status may only run --version probes, got " + str(call)
check("status: strictly read-only, probes only", t_status_is_strictly_read_only)


def t_cli_status_json():
    import io
    from contextlib import redirect_stdout
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = deps.main(["--status", "--json", "--no-apt", "--no-build"])
    assert code == 0, code
    payload = json.loads(buffer.getvalue())
    assert sorted(payload) == ["checked", "compat_missing", "compat_warning",
                               "degraded", "host", "installable", "last_install",
                               "missing", "ok", "root", "tools"], sorted(payload)
    names = [tool["name"] for tool in payload["tools"]]
    assert "mkfs.xfs" in names and "dmzadm" in names, names
check("cli: --status --json is read-only valid JSON and exits 0", t_cli_status_json)


print("\n{}/{} passed".format(ok, total))
sys.exit(0 if ok == total else 1)
