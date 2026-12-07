#!/usr/bin/env python3
"""Add this app's fnos-xfs volumes to a `pvs` JSON report.

Why this exists
---------------
fnOS decides whether a "linear" storage space is damaged in
fill_linear_state() (storage.hdl).  It parses
`pvs --reportformat json -qy -o lv_name,vg_name,pv_name,...` and counts the
physical volumes whose lv_name is "0" and whose vg_name equals the volume's
uuid up to the first '-'.  A fnOS linear space is an LVM volume group named
trim_<uuid> with a single logical volume "0"; a fnos-xfs space is a bare
dm-linear mapping with no LVM metadata at all, so the count is zero and the
space is reported as broken (arrayState="broken", brokenFix=1).

That badge is cosmetic, but brokenFix=1 also enables the "repair" action, which
runs LVM and mdadm operations.  On a bare XFS volume those would write LVM
metadata over the filesystem.

This filter therefore appends the missing row so the count matches reality.
It runs as the tail of the pvs pipeline and only ever adds rows that are
provably absent: a volume group that pvs already reports is never touched.

Usage:  pvs ... | pvs_decoy.py [--var <appdata>]
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

DEFAULT_VAR = "/usr/local/apps/@appdata/com-dawnings-hm-smr-helper"


def read_text(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def fnos_xfs_records(var):
    """Record dict for each fnos-xfs volume, keyed by its volume group name."""
    try:
        data = json.loads((Path(var) / "volumes.json").read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    found = {}
    for serial, record in data.items():
        if not isinstance(record, dict):
            continue
        if record.get("mode") not in ("fnos-xfs", "fnos-f2fs", "fnos-btrfs"):
            continue
        dm = str(record.get("dm") or "")
        if not dm:
            continue
        vg = dm[:-2] if dm.endswith("-0") else dm
        if not vg.startswith("trim_"):
            continue
        found[vg] = {"serial": serial, "record": record, "dm": dm}
    return found


def backing_device(dm):
    """The /dev node behind a dm mapping, or "" when it cannot be resolved.

    /dev/mapper/<name> is a symlink to /dev/dm-N, and the mapping's slaves live
    under /sys/block/dm-N/slaves.  fnOS runs the result through basename(), so
    the whole-disk node is the honest answer: it is what physically holds the
    volume.
    """
    try:
        kernel = os.path.basename(os.path.realpath("/dev/mapper/" + dm))
    except OSError:
        return ""
    if not kernel.startswith("dm-"):
        return ""
    try:
        slaves = sorted((Path("/sys/block") / kernel / "slaves").iterdir())
    except OSError:
        return ""
    for slave in slaves:
        name = slave.name
        if name.startswith("dm-"):
            continue
        return "/dev/" + name
    return ""


def read_text_cmd(argv):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode:
        return ""
    return (result.stdout or "").strip()


def device_size(device):
    """pv_size/pv_free in the format pvs prints, e.g. "12.71t"."""
    raw = read_text_cmd(["blockdev", "--getsz", device])
    try:
        sectors = int(raw)
    except ValueError:
        return "12.71t", "0 "
    size = sectors * 512.0
    for unit in (("t", 1e12), ("g", 1e9), ("m", 1e6)):
        if size >= unit[1]:
            return "%.2f%s" % (size / unit[1], unit[0]), "0 "
    return "0 ", "0 "


def merge(payload, var):
    """Add one pv row per missing fnos-xfs volume.  Returns (payload, changed)."""
    if not isinstance(payload, dict):
        return payload, False
    report = payload.get("report")
    if not isinstance(report, list) or not report:
        return payload, False
    bucket = report[0] if isinstance(report[0], dict) else None
    if bucket is None:
        return payload, False
    rows = bucket.get("pv")
    if not isinstance(rows, list):
        return payload, False

    changed = False
    present = set()
    for row in rows:
        if isinstance(row, dict):
            vg = str(row.get("vg_name") or "")
            if vg:
                present.add(vg)

    for vg, item in sorted(fnos_xfs_records(var).items()):
        if vg in present:
            continue
        device = backing_device(item["dm"])
        if not device or not os.path.exists(device):
            continue
        size, free = device_size(device)
        rows.append({"lv_name": "0", "vg_name": vg, "pv_name": device,
                     "pv_size": size, "pv_free": free})
        present.add(vg)
        changed = True
    return payload, changed


def _diag(message):
    """Append one diagnostic line when SMR_DECOY_LOG points somewhere writable."""
    target = os.environ.get("SMR_DECOY_LOG")
    if not target:
        return
    try:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(message + chr(10))
    except OSError:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--var", default=DEFAULT_VAR)
    args = parser.parse_args(argv)

    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except ValueError:
        # Not JSON (older lvs, an error message): pass it through untouched.
        sys.stdout.write(raw)
        return 0
    rows = []
    try:
        rows = payload.get("report", [{}])[0].get("pv", [])
    except (AttributeError, IndexError):
        rows = []
    wanted = sorted(fnos_xfs_records(args.var))
    _diag("call var=%s incoming_rows=%d wanted_vgs=%s present=%s"
          % (args.var, len(rows), wanted,
             sorted(str(r.get("vg_name") or "") for r in rows if isinstance(r, dict))))
    merged, changed = merge(json.loads(json.dumps(payload)), args.var)
    if changed:
        out_rows = merged.get("report", [{}])[0].get("pv", [])
        _diag("injected total_rows=%d vgs=%s"
              % (len(out_rows), sorted(str(r.get("vg_name") or "") for r in out_rows
                                       if isinstance(r, dict))))
    if not changed:
        # Nothing to add: keep the original bytes so the report is exactly what
        # pvs produced, formatting included.
        sys.stdout.write(raw)
        return 0
    sys.stdout.write(json.dumps(merged, ensure_ascii=False, indent=4))
    return 0


if __name__ == "__main__":
    sys.exit(main())
