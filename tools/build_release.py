"""从同一技能源码构建三个可复现的安装 ZIP。"""

import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo


PROJECT = Path(__file__).resolve().parents[1]
LAYOUTS = {
    "yf-task-Doubao.zip": "",
    "yf-task-Project.zip": ".agents/skills/yf-task/",
    "yf-task-WorkBuddy.zip": "yf-task/",
}


def build(destination):
    source = PROJECT / "yf-task"
    payload = {name: (source / name).read_bytes() for name in ("SKILL.md", "scripts/check_run.py", "references/workflow.md")}
    destination.mkdir(parents=True, exist_ok=True)
    checksums = {}
    with TemporaryDirectory(dir=destination, prefix=".stage-") as staging:
        for name, prefix in LAYOUTS.items():
            path = Path(staging) / name
            entries = {prefix + name: content for name, content in payload.items()}
            with ZipFile(path, "w") as archive:
                for entry, content in entries.items():
                    header = ZipInfo(entry)
                    header.create_system = 3
                    header.external_attr = 0o100644 << 16
                    archive.writestr(header, content)
            with ZipFile(path) as archive:
                if archive.namelist() != list(entries) or any(archive.read(entry) != content for entry, content in entries.items()):
                    raise ValueError(f"ZIP 回读内容不一致：{name}")
            checksums[name] = hashlib.sha256(path.read_bytes()).hexdigest()

        manifest = Path(staging) / "SHA256SUMS"
        manifest.write_bytes("".join(f"{digest}  {name}\n" for name, digest in sorted(checksums.items())).encode("ascii"))
        for name in (*LAYOUTS, manifest.name):
            (Path(staging) / name).replace(destination / name)
    return checksums


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=PROJECT / "dist", help="放置 ZIP 的目录")
    args = parser.parse_args()
    print(json.dumps(build(args.output), indent=2))


if __name__ == "__main__":
    main()
