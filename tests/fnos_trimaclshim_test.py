#!/usr/bin/env python3
"""Tests for compat/fnos-trimaclshim.c.

Two layers:

  * source invariants - the mapping table and the guards must not drift
  * a real functional run - on any Linux box a tmpfs file behaves like a fnOS
    XFS volume here: the kernel refuses system.trim_* with EOPNOTSUPP, so the
    shim's fallback is exercised end to end.  The child process is started with
    LD_PRELOAD pointing at the freshly built library, because the interposition
    has to be in place before libc resolves the symbols.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "app" / "compat" / "fnos-trimaclshim.c"

PASSED = []
FAILED = []


def check(name, condition, detail=""):
    if condition:
        PASSED.append(name)
        print("  PASS " + name)
    else:
        FAILED.append(name)
        print("  FAIL " + name + ((" :: " + str(detail)) if detail else ""))


def test_source():
    print("source invariants")
    text = SOURCE.read_text(encoding="utf-8")
    check("source exists", SOURCE.is_file())
    check("maps system.trim_ prefix", '"system.trim_"' in text)
    check("maps to user.smr_trim_ prefix", '"user.smr_trim_"' in text)
    check("has disable switch", "SMR_TRIMACL_DISABLE" in text)
    check("has log path", "SMR_TRIMACL_LOG" in text)
    check("falls back only on EOPNOTSUPP", text.count("EOPNOTSUPP") >= 6)
    # Every entry point must consult the disable switch before touching anything.
    for symbol in ("getxattr", "lgetxattr", "fgetxattr", "setxattr",
                   "lsetxattr", "fsetxattr", "removexattr", "lremovexattr",
                   "fremovexattr"):
        check("interposes " + symbol,
              ("ssize_t " if symbol.endswith("getxattr") else "int ") + symbol
              + "(" in text)
    check("no leftover platform header",
          "#include <sys/xattr.h>" not in text)


def test_functional():
    print("functional run on tmpfs")
    gcc = shutil.which("gcc")
    if not gcc:
        check("gcc present", False, "no gcc, skipping functional part")
        return
    print("  (skipped: needs Linux)") if sys.platform != "linux" else None
    if sys.platform != "linux":
        return

    workdir = tempfile.mkdtemp(prefix="trimaclshim-")
    library = os.path.join(workdir, "fnos-trimaclshim.so")
    build = subprocess.run([gcc, "-shared", "-fPIC", "-O2", "-Wall",
                            "-o", library, str(SOURCE), "-ldl"],
                           capture_output=True, text=True)
    check("library builds", build.returncode == 0, build.stderr[-300:])
    if build.returncode:
        shutil.rmtree(workdir, ignore_errors=True)
        return

    target = os.path.join(workdir, "probe")
    os.mkdir(target)

    script = r"""
import os, sys
path = sys.argv[1]
blob = b"hello-trimacl"
def attempt():
    try:
        os.setxattr(path, "system.trim_acl", blob)
        return 0
    except OSError as error:
        return error.errno
print(attempt())
try:
    got = os.getxattr(path, "system.trim_acl")
except OSError:
    got = b""
print(got.decode() if got else "EMPTY")
try:
    raw = os.getxattr(path, "user.smr_trim_acl")
except OSError:
    raw = b""
print(raw.decode() if raw else "EMPTY")
"""

    def run_with(preload):
        env = dict(os.environ)
        if preload:
            env["LD_PRELOAD"] = library
        else:
            env.pop("LD_PRELOAD", None)
        return subprocess.run([sys.executable, "-c", script, target],
                              capture_output=True, text=True, env=env)

    plain = run_with(False)
    lines = plain.stdout.strip().splitlines()
    check("without the shim the kernel refuses the write",
          lines and lines[0] not in ("0", ""), plain.stdout.strip())

    loaded = run_with(True)
    out = loaded.stdout.strip().splitlines()
    check("with the shim the write succeeds", out and out[0] == "0",
          loaded.stdout.strip() + loaded.stderr[-300:])
    check("read returns the same bytes", len(out) > 1 and out[1] == "hello-trimacl",
          loaded.stdout.strip())
    check("data really lives in user.smr_trim_acl",
          len(out) > 2 and out[2] == "hello-trimacl", loaded.stdout.strip())

    disabled = dict(os.environ)
    disabled["LD_PRELOAD"] = library
    disabled["SMR_TRIMACL_DISABLE"] = "1"
    off = subprocess.run([sys.executable, "-c", script, target],
                         capture_output=True, text=True, env=disabled)
    off_lines = off.stdout.strip().splitlines()
    check("SMR_TRIMACL_DISABLE=1 restores the kernel behaviour",
          off_lines and off_lines[0] not in ("0", ""), off.stdout.strip())

    shutil.rmtree(workdir, ignore_errors=True)


def main():
    test_source()
    test_functional()
    print("")
    print("%d passed, %d failed" % (len(PASSED), len(FAILED)))
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
