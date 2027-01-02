import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import json

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/bin"))
import ahci_abi


def btf(records, strings):
    return struct.pack("<HBBIIIII", 0xeb9f, 1, 0, 24, 0, len(records),
                       len(records), len(strings)) + records + strings


PTR = struct.pack("<III", 0, 2 << 24, 0)
BASE = b"\0ahci_port_priv\0"
FIELD = b"rx_fis\0"


def record(bits=128, type_id=1):
    return struct.pack("<IIIIII", 1, (4 << 24) | 1, 64, len(BASE), type_id, bits)


class TestProbe(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sysfs = Path(tmp.name)
        self.directory = self.sysfs / "kernel/btf"
        self.directory.mkdir(parents=True)
        self.base = self.directory / "vmlinux"
        self.base.write_bytes(btf(PTR, BASE))
        self.module = self.directory / "libahci"
        self.module.write_bytes(btf(record(), FIELD))
        self.abi = dict(arch="x86_64", kernel=os.uname().release, btf=True, ok=False,
                        fis=dict(symbol="ahci_port_priv.rx_fis", source="libahci",
                                 ok=False, offset=None))

    def check(self):
        with patch("subprocess.check_output", return_value=json.dumps(self.abi)) as call:
            result = ahci_abi.probe(self.sysfs, self.sysfs, self.sysfs)
            self.assertEqual(call.call_args.args[0][-1], "--check-kprobe-abi")
            return result

    def test_split(self):
        self.assertEqual(self.check()["offset"], 16)
        self.module.write_bytes(btf(PTR + record(type_id=2), FIELD))
        self.assertEqual(self.check()["source"], "libahci")

    def test_builtin(self):
        self.module.unlink()
        self.base.write_bytes(btf(PTR + record(), BASE + FIELD))
        self.abi["fis"].update(source="vmlinux", ok=True, offset=16)
        self.abi["ok"] = True
        self.assertEqual(self.check()["source"], "vmlinux")
        self.abi["fis"]["offset"] = 8
        self.assertFalse(self.check()["ok"])

    def test_legacy(self):
        self.abi["fis"].update(ok=True, offset=24)
        self.abi["ok"] = True
        self.module.unlink()
        self.assertEqual(self.check()["offset"], 24)
        self.abi["ok"] = False
        self.assertFalse(self.check()["ok"])

    def test_missing(self):
        self.module.unlink()
        self.assertIn("找不到", self.check()["message"])
        self.abi["btf"] = False
        self.assertIn("无法读取", self.check()["message"])

    def test_conflict(self):
        (self.directory / "ahci").write_bytes(btf(record(192), FIELD))
        self.assertIn("冲突", self.check()["message"])

    def test_invalid(self):
        for data in [b"", btf(record(type_id=2), FIELD),
                     *(btf(record(bits), FIELD) for bits in (0, 7, 72, 512))]:
            self.module.write_bytes(data)
            self.assertFalse(self.check()["ok"])

    @unittest.skipUnless(sys.platform == "linux" and os.uname().machine == "x86_64",
                         "Requires the production Linux x86-64 backend")
    def test_production_backend(self):
        (self.sysfs / "module/libahci").mkdir(parents=True)
        root = Path(__file__).resolve().parents[1] / "app"
        report = ahci_abi.probe(root, self.sysfs, self.sysfs)
        self.assertEqual(report.get("offset"), 16, report)


if __name__ == "__main__":
    unittest.main()
