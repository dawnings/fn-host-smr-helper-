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

    def test_mounted_filesystems(self):
        self.disk.update(pttype="gpt", children=[
            dict(type="part", kname="sdb1", mountpoints=["/"], fstype="ext4"),
            dict(type="part", kname="sdb2", fstype="linux_raid_member", children=[
                dict(type="raid1", kname="md1", mountpoints=["/vol1"], fstype="btrfs")])])
        disk = plain.inventory()["ordinary"][0]
        self.assertEqual(disk["pttype"], "gpt")
        self.assertEqual(disk["fstype"], "")
        self.assertEqual(disk["filesystems"], {"/": "ext4", "/vol1": "btrfs"})

    def format_mounted(self):
        plain.initialize(self.root, self.root, "TEST", "sdb", "", "xfs", "TEST",
                         confirmed_mounts=["/vol2"])

    def test_unmount_before_format(self):
        part = dict(kname="sdb1", type="part", mountpoints=["/vol2"], fstype="ext4")
        self.disk.update(pttype="gpt", children=[part])

        def unmount(args, **kwargs):
            if args[0] == "umount":
                part["mountpoints"] = [None]
            return self.run_fake(args, **kwargs)

        with patch.object(fmt, "run", unmount):
            self.format_mounted()
        self.assertLess(self.log.index(["umount", "--", "/vol2"]),
                        self.log.index(["wipefs", "--all", "--", "/dev/sdb"]))
        self.assertIn(["mkfs.xfs", "-f", "/dev/sdb"], self.log)

    def test_mounted_refusals(self):
        self.disk.update(mountpoints=["/vol3"], pttype="gpt")
        with self.assertRaisesRegex(ValueError, "挂载点已变化"):
            self.format_mounted()
        self.disk.update(mountpoints=["/vol2"])
        self.listing.append(dict(self.disk, name="sdc", kname="sdc", serial="OTHER"))
        def busy(args, **kwargs):
            if args[0] == "umount":
                raise RuntimeError("target is busy")
            return self.run_fake(args, **kwargs)

        with patch.object(fmt, "run", busy), self.assertRaisesRegex(RuntimeError, "target is busy"):
            self.format_mounted()
        self.assertFalse(any(cmd[0] in ("wipefs", "mkfs.xfs") for cmd in self.log))
        self.format_mounted()
        self.assertIn(["mkfs.xfs", "-f", "/dev/sdb"], self.log)

    def test_btrfs_shared_uuid_without_second_mountpoint(self):
        self.disk.update(mountpoints=["/vol2"], fstype="btrfs", uuid="shared")
        self.listing.append(dict(self.disk, name="sdc", kname="sdc", serial="OTHER",
                                 mountpoints=[None]))
        for disk in plain.inventory()["ordinary"]:
            self.assertIn("共用", disk["blocked"])

    def test_hm_mapped_reformat(self):
        (self.root / "dm-4/slaves/sda").mkdir(parents=True)

        def run(args, **kw):
            if args[0] == "umount":
                self.dm["mountpoints"] = [None]
            if args[:2] == ["dmsetup", "remove"]:
                self.hm["children"] = []
            return self.run_fake(args, **kw)

        with patch.object(plain, "SYS_BLOCK", self.root), patch.object(fmt, "run", run):
            plain.prepare_hm("sda", "HGST", ["/vol5"])
        self.assertLess(self.log.index(["umount", "--", "/vol5"]),
                        self.log.index(["dmsetup", "remove", "/dev/dm-4"]))

    def test_hm_reformat_refusals(self):
        with self.assertRaisesRegex(ValueError, "挂载点已变化"):
            plain.prepare_hm("sda", "HGST", [])
        self.disk.update(mountpoints=["/vol5"])
        with self.assertRaisesRegex(ValueError, "共用"):
            plain.prepare_hm("sda", "HGST", ["/vol5"])
        self.dm["mountpoints"] = ["/"]
        with self.assertRaisesRegex(ValueError, "系统盘"):
            plain.prepare_hm("sda", "HGST", ["/"])
        self.assertTrue(all(cmd[0] == "lsblk" for cmd in self.log))

    def test_hm_busy_mount(self):
        self.hm.update(children=[], mountpoints=["/vol00/media1"])
        with self.assertRaisesRegex(ValueError, "仍被占用"):
            plain.prepare_hm("sda", "HGST", ["/vol00/media1"])
        self.assertIn(["umount", "--", "/vol00/media1"], self.log)
        self.assertFalse(any("--lazy" in cmd for cmd in self.log))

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
