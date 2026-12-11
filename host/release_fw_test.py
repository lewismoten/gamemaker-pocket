#!/usr/bin/env python3
"""Regression tests for isolated firmware release staging."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
BOARDS = ["cyd-2432s028", "esp32-3248s035"]
FILES = ["bootloader.bin", "partitions.bin", "firmware.bin", "littlefs.bin"]


class ReleaseTests(unittest.TestCase):
    def test_concurrent_dry_run_cannot_change_pending_release(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "scripts").mkdir()
            shutil.copyfile(ROOT / "scripts/release_fw.py", root / "scripts/release_fw.py")
            for board in BOARDS:
                directory = root / "docs/fw" / board
                directory.mkdir(parents=True)
                for name in FILES:
                    (directory / name).write_bytes(f"first {board} {name}".encode())
            bin_dir = root / "bin"
            bin_dir.mkdir()
            git = bin_dir / "git"
            git.write_text("#!/bin/sh\necho abc1234\n")
            git.chmod(0o755)
            gh = bin_dir / "gh"
            gh.write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys, time
root = pathlib.Path(os.environ["TEST_ROOT"])
paths = [pathlib.Path(p) for p in sys.argv[4:13]]
(root / "before.json").write_text(json.dumps({p.name: p.read_bytes().hex() for p in paths}))
(root / "ready").touch()
while not (root / "continue").exists():
    time.sleep(0.01)
(root / "after.json").write_text(json.dumps({p.name: p.read_bytes().hex() for p in paths}))
''')
            gh.chmod(0o755)
            temp_dir = root / "temp"
            temp_dir.mkdir()
            env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                       TEST_ROOT=str(root), TMPDIR=str(temp_dir))
            out = root / "output"
            # Exercise migration of an existing output directory as well as replacement.
            out.mkdir()
            (out / "old").write_text("old")
            command = ["python3", str(root / "scripts/release_fw.py"), "--out", str(out)]
            first = subprocess.Popen(command + ["--tag", "first", "--publish"], env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                deadline = time.monotonic() + 10
                while not (root / "ready").exists() and first.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue((root / "ready").exists(), "fake gh did not start")
                for board in BOARDS:
                    for name in FILES:
                        (root / "docs/fw" / board / name).write_bytes(f"second {board} {name}".encode())
                second = subprocess.run(command + ["--tag", "second"], env=env, text=True,
                                        capture_output=True, timeout=10)
                self.assertEqual(second.returncode, 0, second.stderr)
                current = json.loads((out / "pocket-firmware.json").read_text())
                self.assertEqual(current["version"], "second")
                for entry in current["files"]:
                    data = (out / entry["asset"]).read_bytes()
                    self.assertEqual(data, f"second {entry['board']} {entry['file']}".encode())
                    self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())
                    self.assertEqual(entry["size"], len(data))
                self.assertEqual(len(list(temp_dir.iterdir())), 1)
                (root / "continue").touch()
                stdout, stderr = first.communicate(timeout=10)
                self.assertEqual(first.returncode, 0, stdout + stderr)
                self.assertEqual(list(temp_dir.iterdir()), [])
                before = json.loads((root / "before.json").read_text())
                after = json.loads((root / "after.json").read_text())
                self.assertEqual(before, after)
                self.assertEqual(len(after), 9)
                manifest = json.loads(bytes.fromhex(after["pocket-firmware.json"]))
                self.assertEqual(manifest["version"], "first")
                for entry in manifest["files"]:
                    data = bytes.fromhex(after[entry["asset"]])
                    self.assertEqual(data, f"first {entry['board']} {entry['file']}".encode())
                    self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())
                    self.assertEqual(entry["size"], len(data))
            finally:
                if first.poll() is None:
                    first.kill()
                    first.communicate()


if __name__ == "__main__":
    unittest.main()
