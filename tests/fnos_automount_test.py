#!/usr/bin/env python3
"""Regression tests for the fnos-xfs boot path in automount.py.

The bug this locks down: fnos_inspect used to run blkid on the BARE disk and
skip the record when it saw no xfs.  The XFS is on the device-mapper layer, so
the bare disk has nothing to find - every boot silently skipped the volume.
These tests need no zoned disk, no database and no root: the filesystem probes
and the /dev/mapper existence check are injected.
"""

import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "app", "bin"))
import automount as a  # noqa: E402

DM = "trim_0123456789abcdef0123456789abcdef-0"
ENTRY = {"mountpoint": "/vol5", "mode": "fnos-xfs", "mount_id": 5, "dm": DM,
         "uuid": "50e48804-1a85-4e5d-adea-09e36939b23e",
         "disk": "/dev/disk/by-id/ata-HGST_HSH721414ALE6M0_VEGBH9EY",
         "sectors": 27344764928}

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


class Shim:
    """Fake os module for automount: only the given paths exist."""

    def __init__(self, existing):
        self._existing = set(existing)
        self.path = types.SimpleNamespace(
            exists=lambda p: str(p) in self._existing,
            isdir=lambda p: False,
            isfile=lambda p: False,
            realpath=lambda p: str(p),
            lexists=lambda p: str(p) in self._existing,
            join=os.path.join, basename=os.path.basename,
            dirname=os.path.dirname, abspath=os.path.abspath)
        self.makedirs = lambda *args, **kwargs: None
        self.chmod = lambda *args, **kwargs: None
        self.listdir = lambda p: []


DISK = "/dev/disk/by-id/ata-HGST_HSH721414ALE6M0_VEGBH9EY"
MAPPER = "/dev/mapper/" + DM


def setup(dm_exists, fstype_map, mounted=None):
    paths = [DISK]
    if dm_exists:
        paths.append(MAPPER)
    a.os = Shim(paths)
    a.device_fstype = lambda device, run=None: fstype_map.get(str(device), "")
    a.mount_table = lambda path=None: dict(mounted or {})
    a.resolve_device = lambda serial, by_id=None: {
        "serial": serial, "link": DISK, "device": DISK, "present": True}
    a._prepare_mountpoint = lambda p: ""


def t_missing_dm_is_pending():
    setup(dm_exists=False, fstype_map={DISK: ""})
    result = a.fnos_inspect(ENTRY, "VEGBH9EY")
    assert result["state"] == a.READY, result["state"] + " / " + result["message"]
    assert result["dm_exists"] is False, result
    assert "重建" in result["message"], result["message"]
check("inspect: missing mapping -> ready (not skipped)", t_missing_dm_is_pending)


def t_missing_dm_ignores_bare_disk_fstype():
    setup(dm_exists=False, fstype_map={DISK: ""})
    first = a.fnos_inspect(ENTRY, "VEGBH9EY")
    setup(dm_exists=False, fstype_map={DISK: "gpt"})
    second = a.fnos_inspect(ENTRY, "VEGBH9EY")
    assert first["state"] == second["state"] == a.READY, (first["state"], second["state"])
check("inspect: bare-disk fstype no longer decides", t_missing_dm_ignores_bare_disk_fstype)


def t_mapping_present_and_xfs():
    setup(dm_exists=True, fstype_map={MAPPER: "xfs"})
    result = a.fnos_inspect(ENTRY, "VEGBH9EY")
    assert result["state"] == a.READY, result["state"] + " / " + result["message"]
    assert result["fstype"] == "xfs", result["fstype"]
check("inspect: existing mapping with xfs -> ready", t_mapping_present_and_xfs)


def t_mapping_present_wrong_type():
    setup(dm_exists=True, fstype_map={MAPPER: "ext4"})
    result = a.fnos_inspect(ENTRY, "VEGBH9EY")
    assert result["state"] == a.MISMATCH, result["state"]
check("inspect: mapping with a foreign filesystem -> skipped", t_mapping_present_wrong_type)


def t_mount_creates_mapping_first():
    setup(dm_exists=False, fstype_map={})
    calls = []
    created = {"value": False}
    shim = Shim([DISK])

    def exists(p):
        if str(p) == MAPPER:
            return created["value"]
        return True
    shim.path.exists = exists
    shim.path.isdir = lambda p: False
    a.os = shim
    probed = []

    def fstype(device, runner=None):
        probed.append(str(device))
        return "xfs"
    a.device_fstype = fstype
    a.mount_table = lambda path=None: {"/vol5": {"source": MAPPER, "fstype": "xfs"}}

    def runner(command, timeout=None):
        calls.append(list(command))
        if list(command)[:2] == ["dmsetup", "create"]:
            created["value"] = True
            return 0, ""
        if list(command)[:1] == ["blockdev"]:
            return 0, "27344764928"
        return 0, ""

    result = a.fnos_inspect(ENTRY, "VEGBH9EY")
    ok_flag, message = a.mount_fnos(result, runner)
    verbs = [c[:2] for c in calls]
    assert ["dmsetup", "create"] in verbs, verbs
    create_at = verbs.index(["dmsetup", "create"])
    mount_at = [i for i, v in enumerate(verbs) if v == ["mount", "-t"]]
    assert mount_at, verbs
    assert create_at < mount_at[0], "mapping must be created before mount"
    assert probed and probed[0] == MAPPER, "fstype must be probed on the mapping: %s" % probed
    assert ok_flag is True, message
check("mount: creates mapping, probes mapping, then mounts", t_mount_creates_mapping_first)


def t_mount_rolls_back_on_wrong_type():
    setup(dm_exists=False, fstype_map={})
    calls = []
    created = {"value": False}
    shim = Shim([DISK])

    def exists(p):
        if str(p) == MAPPER:
            return created["value"]
        return True
    shim.path.exists = exists
    shim.path.isdir = lambda p: False
    a.os = shim
    a.device_fstype = lambda device, runner=None: "ext4"
    a.mount_table = lambda path=None: {}

    def runner(command, timeout=None):
        calls.append(list(command))
        if list(command)[:2] == ["dmsetup", "create"]:
            created["value"] = True
        if list(command)[:1] == ["blockdev"]:
            return 0, "27344764928"
        return 0, ""

    result = a.fnos_inspect(ENTRY, "VEGBH9EY")
    ok_flag, message = a.mount_fnos(result, runner)
    removes = [c for c in calls if c[:2] == ["dmsetup", "remove"]]
    mounts = [c for c in calls if c[:2] == ["mount", "-t"]]
    assert ok_flag is False, "must fail"
    assert removes, "mapping must be removed on a wrong filesystem"
    assert not mounts, "must not mount a foreign filesystem"
check("mount: wrong filesystem -> mapping removed, never mounted", t_mount_rolls_back_on_wrong_type)


print("\n%d/%d passed" % (ok, total))
sys.exit(0 if ok == total else 1)
