"""校验简报和完整证据同源，并覆盖退出状态。"""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from test_check_run import CHECKER, unit, receipt


class CompactEvidenceTests(unittest.TestCase):
    def run_script(self, *args):
        return subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(CHECKER), *map(str, args)],
            capture_output=True, encoding="utf-8", timeout=15,
        )

    def test_resolved_report_preserves_full_decisions_and_refusal_exit_code(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            trace = root / "trace.json"
            path = root / "report.json"
            trace.write_text(json.dumps({"mode": "direct", "units": [unit("A"), unit("B")],
                                         "events": [receipt("A"), receipt("B", changes=["outside.txt"])]}),
                             encoding="utf-8")
            full = self.run_script(trace)
            short = self.run_script(trace, "--summary-report", path)
            self.assertEqual((full.returncode, short.returncode), (1, 1), short.stderr)
            saved = path.read_bytes()
            info = json.loads(short.stdout)
            self.assertEqual(json.loads(saved), json.loads(full.stdout))
            self.assertEqual(info["sha256"], sha256(saved).hexdigest())
            self.assertEqual(info["counts"], {"release": 1, "refuse": 1})
            self.assertEqual(info["feedback_count"], len(json.loads(saved)["feedback"]))
            again = self.run_script(trace, "--summary-report", path)
            self.assertEqual(again.returncode, 2)
            self.assertEqual(path.read_bytes(), saved)

    def test_invalid_trace_does_not_publish_or_overwrite(self):
        with TemporaryDirectory() as folder:
            trace = Path(folder) / "trace.json"
            report = Path(folder) / "out.json"
            trace.write_bytes(b"{}")
            result = self.run_script(trace, "--summary-report", report)
            self.assertEqual(result.returncode, 2)
            self.assertFalse(report.exists())
            self.assertIn("error", json.loads(result.stdout))
            self.assertEqual(self.run_script(trace, "--summary-report", trace).returncode, 2)
            self.assertEqual(trace.read_bytes(), b"{}")


if __name__ == "__main__":
    unittest.main()
