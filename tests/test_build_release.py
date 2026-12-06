from pathlib import Path
import hashlib
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile


PROJECT = Path(__file__).resolve().parents[1]


class ReleaseChecks(unittest.TestCase):
    def build(self, path):
        result = subprocess.run(
            [sys.executable, str(PROJECT / "tools" / "build_release.py"), "--output", str(path)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return {item.name: item for item in path.iterdir()}

    def test_release_archives_are_reproducible_and_contain_the_expected_entrypoints(self):
        layouts = {
            "yf-task-Doubao.zip": "",
            "yf-task-Project.zip": ".agents/skills/yf-task/",
            "yf-task-WorkBuddy.zip": "yf-task/",
        }
        with tempfile.TemporaryDirectory() as workspace:
            initial = self.build(Path(workspace) / "initial")
            repeat = self.build(Path(workspace) / "repeat")
            self.assertEqual(set(initial), set(layouts) | {"SHA256SUMS"})
            expected_hashes = {
                name: hashlib.sha256(initial[name].read_bytes()).hexdigest() for name in layouts
            }
            manifest = initial["SHA256SUMS"].read_text(encoding="ascii").splitlines()
            self.assertEqual(dict((name, digest) for digest, name in (line.split("  ", 1) for line in manifest)),
                             expected_hashes)

            for name, prefix in layouts.items():
                with self.subTest(name=name):
                    self.assertEqual(initial[name].read_bytes(), repeat[name].read_bytes())
                    with ZipFile(initial[name]) as archive:
                        files = {"SKILL.md", "scripts/check_run.py", "references/workflow.md"}
                        self.assertEqual(set(archive.namelist()), {prefix + item for item in files})
                        self.assertIsNone(archive.testzip())
                        for item in files:
                            self.assertEqual(archive.read(prefix + item), (PROJECT / "yf-task" / item).read_bytes())


if __name__ == "__main__":
    unittest.main()
