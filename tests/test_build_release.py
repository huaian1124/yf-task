from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from test_check_run import PROJECT, load_script, receipt, unit


class ReleaseChecks(unittest.TestCase):
    def test_release_archives_are_reproducible_and_contain_the_expected_entrypoints(self):
        layouts = {"yf-task-Doubao.zip": "", "yf-task-Project.zip": ".agents/skills/yf-task/",
                   "yf-task-WorkBuddy.zip": "yf-task/"}
        builder = PROJECT / "tools/build_release.py"
        with TemporaryDirectory() as workspace:
            root = Path(workspace)
            initial, repeat = root / "initial", root / "repeat"
            process = subprocess.run([sys.executable, "-B", str(builder), "--output", str(initial)],
                                     capture_output=True, encoding="utf-8", timeout=15)
            self.assertEqual(process.returncode, 0, process.stderr)
            load_script(builder).build(repeat)
            self.assertEqual({path.name for path in initial.iterdir()}, set(layouts) | {"SHA256SUMS"})
            expected_hashes = {name: sha256((initial / name).read_bytes()).hexdigest() for name in layouts}
            lines = (initial / "SHA256SUMS").read_text(encoding="ascii").splitlines()
            self.assertEqual({name: digest for digest, name in (line.split("  ", 1) for line in lines)}, expected_hashes)

            files = {name: (PROJECT / "yf-task" / name).read_bytes()
                     for name in ("SKILL.md", "scripts/check_run.py", "references/workflow.md")}
            for name, prefix in layouts.items():
                with self.subTest(name=name):
                    self.assertEqual((initial / name).read_bytes(), (repeat / name).read_bytes())
                    with ZipFile(initial / name) as archive:
                        entries = {entry.filename: archive.read(entry) for entry in archive.infolist()}
                        self.assertEqual(entries, {prefix + item: contents for item, contents in files.items()})
                        if name == "yf-task-Project.zip":
                            archive.extractall(root / "installed")

            installed = root / "installed/.agents/skills/yf-task/scripts/check_run.py"
            trace = {"mode": "direct", "units": [unit("A"), unit("发布", "irreversible")],
                     "events": [receipt("A"), receipt("发布")]}
            audit = subprocess.run([sys.executable, "-B", "-X", "utf8", str(installed), "-"],
                                   input=json.dumps(trace), capture_output=True, encoding="utf-8", timeout=15)
            self.assertEqual(audit.returncode, 0, audit.stderr or audit.stdout)
            self.assertEqual(json.loads(audit.stdout)["decisions"], {"A": "release", "发布": "await-approval"})


if __name__ == "__main__":
    unittest.main()
