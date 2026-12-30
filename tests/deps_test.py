"""Exercise manual dependency installation without touching the host."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/bin"))
import deps


class InstallTests(unittest.TestCase):
    def test_no_installable_packages(self):
        with patch.object(deps, "status", return_value={"installable": []}) as status, \
                patch.object(deps.subprocess, "run") as run:
            self.assertEqual(deps.install(None), status.return_value)
            run.assert_not_called()

    def test_unavailable_headers_do_not_block_other_tools(self):
        headers = "linux-headers-test"
        report = {"installable": [headers, "make"]}
        after = {"missing": [headers], "ok": False}
        with tempfile.TemporaryDirectory() as var, \
                patch.object(deps, "status", side_effect=[report, after]), \
                patch.object(deps.subprocess, "run", side_effect=[
                    Mock(returncode=code) for code in (1, 0, 1, 0)
                ]) as run:
            self.assertEqual(deps.install(var), after)
            self.assertEqual([call.args[0][-1] for call in run.call_args_list],
                             [headers, "update", headers, "make"])
            self.assertIn("仍缺少 " + headers, (Path(var) / "deps-install.stream.log").read_text())


if __name__ == "__main__":
    unittest.main()
