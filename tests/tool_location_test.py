"""Dependency location reporting, without running any tool."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/bin"))
import deps


class ToolLocationTests(unittest.TestCase):
    def test_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tools = root / "compat/tools"
            tools.mkdir(parents=True)
            bundled = tools / "mkfs.xfs"
            bundled.touch()
            self.assertEqual(deps.tool_location(bundled, root)["source"], "bundled")
            host = root / "compat-other"
            host.touch()
            link = tools / "mkfs.ext4"
            link.symlink_to(host)
            self.assertEqual(deps.tool_location(link, root),
                             dict(path=str(link), real_path=str(host), source="system"))
            self.assertEqual(deps.tool_location(None, root),
                             dict(path="", real_path="", source="missing"))


if __name__ == "__main__":
    unittest.main()
