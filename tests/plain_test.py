"""Test whole-disk actions using only simulated lsblk, sysfs and disk commands."""
import json
from pathlib import Path
from subprocess import CompletedProcess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/bin"))
import plain
import automount
import force_initialize as fmt


class PlainTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = []
        self.disk = dict(name="sdb", kname="sdb", type="disk", size=1000000000,
                         zoned="none", serial="TEST", model="SSD", mountpoints=[None])
        self.hm = dict(self.disk, name="sda", kname="sda", zoned="host-managed", serial="HGST")
        self.dm = dict(name="trim_123-0", kname="dm-4", type="dm", mountpoints=["/vol5"])
        self.hm["children"] = [self.dm]
        self.listing = [self.disk, self.hm, self.dm]
        self.patches = [
            patch.multiple(fmt, run=self.run_fake, _find_tool=lambda tool: tool,
                           VOL00=self.root, _assert_idle=lambda dev: None),
            patch.object(plain, "lock_path", lambda var: self.root / "lock"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def run_fake(self, args, **kwargs):
        self.log.append(args)
        output = ""
        if args[0] == "lsblk":
            output = "HGST" if "-dn" in args else json.dumps({"blockdevices": self.listing})
        elif args[0] == "blkid":
            output = "uuid-1"
        elif args[:2] == ["dmsetup", "status"]:
            output = "0 111 linear"
        return CompletedProcess(args, 0, output, "")

    def test_modes_and_record(self):
        for mode in ("ext4", "xfs", "btrfs", "f2fs"):
            self.log.clear()
            plain.initialize(self.root, self.root, "TEST", "sdb", "MODEL", mode, "TEST")
            self.assertIn(["mkfs." + mode, "-F" if mode == "ext4" else "-f", "/dev/sdb"], self.log)
            entry = fmt.volumes(self.root)["TEST"]
            self.assertEqual(entry["mode"], mode)
            self.assertEqual(entry["id"], "/dev/disk/by-uuid/uuid-1")
            self.assertIn(["mount", "-t", mode, "-U", "uuid-1", entry["mountpoint"]], self.log)
            self.assertEqual(automount.MOUNT_TYPES[mode], mode)
            self.assertNotIn(mode, fmt.BARE_MOUNT_OPTIONS)

    def test_busy_and_wrong_target(self):
        self.disk["children"] = [dict(type="part", kname="sdb1", mountpoints=["/"])]
        for name, serial in [("sdb", "TEST"), ("sdb", "WRONG"), ("sda", "HGST"), ("dm-4", "TEST")]:
            with self.assertRaises(ValueError):
                plain.initialize(self.root, self.root, serial, name, "", "xfs", serial)
        self.assertFalse(any(cmd[0].startswith("mkfs.") for cmd in self.log))

    def test_mapping(self):
        inv = plain.inventory()
        self.assertEqual([d["name"] for d in inv["ordinary"]], ["sdb"])
        payload = dict(serial="HGST", device="sda", kernel="dm-4", mapping="trim_123-0")
        with self.assertRaises(ValueError):
            plain.remove_mapping(self.root, payload)
        self.dm["mountpoints"] = [None]
        (self.root / "dm-4/slaves/sda").mkdir(parents=True)
        with patch.object(plain, "SYS_BLOCK", self.root):
            plain.remove_mapping(self.root, payload)
        self.assertEqual(self.log[-1], ["dmsetup", "remove", "/dev/dm-4"])


if __name__ == "__main__":
    unittest.main()
