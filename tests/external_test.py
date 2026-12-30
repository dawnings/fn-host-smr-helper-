"""Exercise external volume operations without opening a block device."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/bin"))
import force_initialize as fmt
import automount


class ExternalTests(unittest.TestCase):
    def test_pending_zac(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blocks = root / "class/block"
            blocks.mkdir(parents=True)
            for name, kind in [("dev1.0", "zac"), ("dev2.0", "ata"),
                               ("dev3.0", "none"), ("dev4.2.0", "zac")]:
                dev = root / "class/ata_device" / name
                dev.mkdir(parents=True)
                (dev / "class").write_text(kind + "\n")
            self.assertEqual(len(automount.pending_zac(root)), 2)
            for name, port, channel in [("sda", 4, 2), ("sdb", 1, 0)]:
                disk = root / f"devices/ata{port}/host5/5:{channel}:0:0/block/{name}"
                disk.mkdir(parents=True)
                (blocks / name).symlink_to(disk)
                if name == "sda":
                    self.assertEqual(automount.pending_zac(root),
                                     [{"port": "ata1", "device": "dev1.0"}])
            self.assertEqual(automount.pending_zac(root), [])

    def test_module_only_needed_for_mapped_btrfs(self):
        tools = {t: {"path": t, "version": (10, 0, 0)} for t in fmt.TOOL_FLAGS}
        modes = fmt.format_options(tools, False)["modes"]
        self.assertEqual([m["id"] for m in modes if not m["available"]], [fmt.DM_BTRFS])

    def test_external_lifecycle(self):
        for mode in fmt.MODES:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                self.exercise(Path(tmp).resolve(), mode)

    def exercise(self, root, mode):
        device = root / "ata-HC620_TEST"
        device.touch()
        mapper = root / "SMR_TEST"
        mounts = root / "mounts"
        mounts.touch()
        calls = []
        mounted = []

        def run(args, **kwargs):
            calls.append(args)
            if args[0] == "lsblk":
                disk = dict(type="disk", name="sda", kname="sda", serial="TEST",
                            size=100000, zoned="host-managed", mountpoints=mounted)
                return CompletedProcess(args, 0, json.dumps({"blockdevices": [disk]}), "")
            if "--start" in args:
                mapper.touch()
            if "--stop" in args:
                mapper.unlink()
            if args[0] == "mount":
                mounted.append(args[-1])
            if args[0] == "umount":
                mounted.remove(args[-1])
            return CompletedProcess(args, 0, "uuid", "")

        with patch.multiple(fmt, run=run, VOL00=root, _mapper=lambda dm: root/dm,
                            _selected_device=lambda *a: str(device), _device_from_serial=lambda s: str(device),
                            _mountpoints=lambda dev: mounted.copy(), _assert_idle=lambda d: None,
                            format_options=lambda: {"modes": [{"id": mode, "available": True}]}), \
             patch.object(automount, "_mapper", fmt._mapper):
            fmt.initialize(root, root, "TEST", "sda", "HC620", mode, "TEST")
            entry = fmt.volumes(root)["TEST"]
            self.assertEqual(entry["id"], str(device))
            self.assertEqual(entry["mode"], mode)
            mkfs = next(a for a in calls if a[0] == fmt.MODE_INFO[mode]["tool"])
            self.assertEqual(mkfs[-1], str(mapper if mode == fmt.DM_BTRFS else device))
            self.assertEqual(any("--format" in a for a in calls), mode == fmt.DM_BTRFS)
            fmt.mount_external(root, "TEST", "unmount")
            if mode == fmt.DM_BTRFS:
                fmt.mount_external(root, "TEST", "release")
                self.assertFalse(mapper.exists())
                row = automount.status(root, root, mounts)["records"][0]
                self.assertEqual(row["state"], "ready")
                self.assertFalse(row["mapping_active"])
            calls.clear()
            def probe(args, timeout):
                if args[0] == "lsblk":
                    return 0, '{"blockdevices":[{"type":"disk","zoned":"host-managed","serial":"TEST"}]}'
                return 0, fmt.MOUNT_TYPES[mode]

            with patch.multiple(automount, BY_ID=root, VOL00=root, MOUNTS=mounts, _run=probe):
                automount.restore_on_start(root, lambda: False, root)
                source = mapper if mode == fmt.DM_BTRFS else device
                mounts.write_text(f"{source} {entry['mountpoint']} {fmt.MOUNT_TYPES[mode]} rw 0 0\n")
                automount.restore_on_start(root, lambda: False, root)
            self.assertEqual(mounted, [entry["mountpoint"]])
            self.assertFalse(any("--format" in a for a in calls))
            if mode == fmt.DM_BTRFS:
                self.assertEqual(calls[0], [fmt.DMZADM, "--start", str(device)])
                self.assertIn(["mount", "-t", "btrfs", str(mapper), mounted[0]], calls)


if __name__ == "__main__":
    unittest.main()
