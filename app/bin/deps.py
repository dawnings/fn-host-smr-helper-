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


def status():
    tools = []
    for name, pkg in PACKAGES.items():
        tools.append({"name": name, "package": pkg, "ok": bool(shutil.which(name))})
    release = os.uname().release
    tools.append({"name": "内核头文件 " + release, "package": "linux-headers-" + release,
                  "ok": (Path("/lib/modules") / release / "build/Makefile").is_file()})
    for name, info in fmt.detect_tools().items():
        version = info["version"]
        tools.append({"name": name, "package": FORMAT_PACKAGES[name],
                      "version": fmt._version_text(version),
                      "ok": bool(version and version >= fmt.MIN_VERSIONS.get(name, (0,)))})
    packages = sorted({t["package"] for t in tools if not t["ok"]})
    return {"ok": not packages, "tools": tools, "missing": packages,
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
