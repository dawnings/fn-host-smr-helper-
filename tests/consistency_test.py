"""Check the store UI against the external format API."""
import ast
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app/bin"))
import automount
import force_initialize as fmt


class StoreTests(unittest.TestCase):
    def test_formats(self):
        js = (ROOT / "app/www/app.js").read_text()
        expected = {"btrfs-zoned", "btrfs-dmz", "xfs-zoned", "f2fs-zoned", "zonefs"}
        self.assertEqual(set(fmt.HM_MODES), expected)
        self.assertEqual(set(fmt.MODE_INFO), expected | set(fmt.PLAIN_TYPES))
        self.assertEqual(set(automount.MOUNT_TYPES), expected | {"ext4", "xfs", "btrfs", "f2fs"})
        for name in ("ZONED_MODES", "FORMAT_MODE_ORDER"):
            array = re.search(r"const " + name + r" = (\[.*?\]);", js).group(1)
            self.assertCountEqual(ast.literal_eval(array), expected)
        self.assertEqual(fmt.BARE_FSTYPES["btrfs"], "btrfs-zoned")

    def test_removed_actions(self):
        for name in ("app/www/app.js", "app/www/index.html", "app/bin/usb-gateway.py"):
            text = (ROOT / name).read_text()
            for marker in ("identify-force", "native-registry", "release-empty-vg"):
                self.assertNotIn(marker, text)


if __name__ == "__main__":
    unittest.main()
