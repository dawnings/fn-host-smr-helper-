"""Manual installation of missing host tools for external disks and SATA probing."""
import os
from pathlib import Path
import shutil
import subprocess

import force_initialize as fmt

PACKAGES = {
    "lsblk": "util-linux", "blkid": "util-linux", "mount": "mount",
    "umount": "mount", "udevadm": "udev", "dmsetup": "dmsetup",
    "modinfo": "kmod", "insmod": "kmod", "rmmod": "kmod",
    "gcc": "gcc", "make": "make", "ld": "binutils",
}
FORMAT_PACKAGES = {
    "mkfs.ext4": "e2fsprogs",
    "mkfs.xfs": "xfsprogs", "mkfs.btrfs": "btrfs-progs",
    "mkfs.f2fs": "f2fs-tools", "mkzonefs": "zonefs-tools",
}


def tool_location(path, root):
    """Report the invocation path and the resolved file, including symlinks."""
    if not path:
        return {"path": "", "real_path": "", "source": "missing"}
    path = os.path.abspath(path)
    actual = os.path.realpath(path)
    compat = os.path.realpath(Path(root) / "compat")
    bundled = os.path.commonpath([actual, compat]) == compat
    return {"path": path, "real_path": actual, "source": "bundled" if bundled else "system"}


def status():
    tools = []
    root = fmt.COMPAT.parent
    for name, info in fmt.detect_tools().items():
        version = info["version"]
        tools.append({"name": name, "package": FORMAT_PACKAGES[name],
                      **tool_location(info["path"], root),
                      "version": fmt._version_text(version),
                      "minimum": fmt._version_text(fmt.MIN_VERSIONS.get(name)),
                      "state": "old" if version and version < fmt.MIN_VERSIONS.get(name, (0,)) else "",
                      "ok": bool(version and version >= fmt.MIN_VERSIONS.get(name, (0,)))})
    dm = fmt.DMZADM if os.access(fmt.DMZADM, os.X_OK) else ""
    tools.append({"name": "dmzadm", **tool_location(dm, root), "ok": bool(dm)})
    for name, pkg in PACKAGES.items():
        path = shutil.which(name)
        tools.append({"name": name, "package": pkg, **tool_location(path, root), "ok": bool(path)})
    release = os.uname().release
    headers = Path("/lib/modules") / release / "build/Makefile"
    path = headers if headers.is_file() else None
    tools.append({"name": "内核头文件 " + release, "package": "linux-headers-" + release,
                  **tool_location(path, root), "ok": bool(path)})
    missing = sorted({t.get("package", t["name"]) for t in tools if not t["ok"]})
    packages = sorted({t["package"] for t in tools if not t["ok"] and t.get("package")})
    return {"ok": not missing, "tools": tools, "missing": missing,
            "installable": packages if shutil.which("apt-get") else []}


def install(var):
    report = status()
    packages = report["installable"]
    if not packages:
        return report
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
    with (Path(var) / "deps-install.stream.log").open("w", encoding="utf-8") as log:
        def apt(*args):
            command = ["apt-get", *args]
            print("$", *command, file=log, flush=True)
            return subprocess.run(command, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                  stderr=subprocess.STDOUT, timeout=600).returncode

        # Kernel headers may not exist in fnOS repositories. Install them separately.
        updated = False
        for pkg in packages:
            args = ["install", "-y", "--no-install-recommends", pkg]
            if apt(*args) and not updated:
                updated = True
                if apt("update") == 0:
                    apt(*args)
        result = status()
        print("仍缺少 " + "、".join(result["missing"]) if result["missing"] else "依赖已补齐", file=log)
        return result
