#!/usr/bin/env python3
"""Regression tests for isolated firmware release staging."""
import fcntl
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
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        (self.root / "scripts").mkdir()
        script = self.root / "scripts/release_fw.py"
        shutil.copyfile(ROOT / "scripts/release_fw.py", script)
        for board in BOARDS:
            directory = self.root / "docs/fw" / board
            directory.mkdir(parents=True)
            for name in FILES:
                (directory / name).write_bytes(f"first {board} {name}".encode())
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        git = bin_dir / "git"
        git.write_text("#!/bin/sh\necho abc1234\n")
        git.chmod(0o755)
        self.temp_dir = self.root / "temp"
        self.temp_dir.mkdir()
        self.env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                        TEST_ROOT=str(self.root), TMPDIR=str(self.temp_dir))
        self.out = self.root / "output"
        self.command = ["python3", str(script), "--out"]

    def release(self, out, **kwargs):
        return subprocess.run(self.command + [str(out)], env=self.env,
                              text=True, capture_output=True, timeout=10, **kwargs)

    def write_legacy_release(self, directory):
        directory.mkdir()
        files = []
        for board in BOARDS:
            for name in FILES:
                asset = f"{board}-{name}"
                data = f"legacy {asset}".encode()
                (directory / asset).write_bytes(data)
                files.append(dict(board=board, file=name, asset=asset,
                                  sha256=hashlib.sha256(data).hexdigest(), size=len(data)))
        (directory / "pocket-firmware.json").write_text(json.dumps(dict(version="legacy", files=files)))

    def test_refuses_unrelated_directory(self):
        self.out.mkdir()
        note = self.out / "notes.txt"
        note.write_text("keep me")
        result = self.release(self.out)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("choose a new --out", result.stderr)
        self.assertFalse(self.out.is_symlink())
        self.assertEqual(note.read_text(), "keep me")
        self.assertEqual(list(self.root.glob(".output.snapshot-*")), [])

    def test_refuses_protected_paths_even_with_release_contents(self):
        current = self.root / "cwd"
        home = self.root / "home"
        self.write_legacy_release(current)
        self.write_legacy_release(home)
        self.env["HOME"] = str(home)
        for out in [".", home, self.root]:
            with self.subTest(out=out):
                result = self.release(out, cwd=current)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("protected --out", result.stderr)
                self.assertFalse(current.is_symlink())
                self.assertFalse(home.is_symlink())
                self.assertEqual((current / "pocket-firmware.json").read_bytes(),
                                 (home / "pocket-firmware.json").read_bytes())

    def test_refuses_mixed_or_modified_release(self):
        legacy = self.root / "legacy"
        self.write_legacy_release(legacy)
        note = legacy / "notes.txt"
        note.write_text("keep me")
        self.assertIn("choose a new --out", self.release(legacy).stderr)
        self.assertEqual(note.read_text(), "keep me")
        note.unlink()
        asset = legacy / f"{BOARDS[0]}-{FILES[0]}"
        asset.write_bytes(b"edited")
        self.assertIn("choose a new --out", self.release(legacy).stderr)
        self.assertEqual(asset.read_bytes(), b"edited")

    def test_refuses_foreign_symlinks(self):
        foreign = self.root / ".output.snapshot-foreign"
        foreign.mkdir()
        note = foreign / "notes.txt"
        note.write_text("keep me")
        for target in [foreign.name, str(foreign), "../" + self.root.name + "/" + foreign.name]:
            with self.subTest(target=target):
                self.out.symlink_to(target)
                self.assertIn("choose a new --out", self.release(self.out).stderr)
                self.assertEqual(os.readlink(self.out), target)
                self.assertEqual(note.read_text(), "keep me")
                self.out.unlink()

    def test_writers_wait_for_reader_and_retire_old_snapshots(self):
        self.release(self.out, check=True)
        old = self.out.resolve()
        manifest = (self.out / "pocket-firmware.json").read_bytes()
        with (self.root / ".output.lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            writers = []
            try:
                for tag in ["one", "two"]:
                    writer = subprocess.Popen(self.command + [str(self.out), "--tag", tag],
                                              env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    writers.append(writer)
                for writer in writers:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        writer.communicate(timeout=0.25)
                self.assertEqual(self.out.resolve(), old)
                self.assertEqual((self.out / "pocket-firmware.json").read_bytes(), manifest)
                fcntl.flock(lock, fcntl.LOCK_UN)
                for writer in writers:
                    stdout, stderr = writer.communicate(timeout=10)
                    self.assertEqual(writer.returncode, 0, stdout + stderr)
            finally:
                for writer in writers:
                    if writer.poll() is None:
                        writer.kill()
                        writer.communicate()
        self.assertFalse(old.exists())
        self.assertTrue(self.out.is_symlink())
        self.assertEqual(list(self.root.glob(".output.snapshot-*")), [self.out.resolve()])
        self.assertIn(json.loads((self.out / "pocket-firmware.json").read_bytes())["version"], ["one", "two"])

    def test_concurrent_dry_run_cannot_change_pending_release(self):
        root = self.root
        gh = root / "bin/gh"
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
        temp_dir = self.temp_dir
        env = self.env
        out = self.out
        self.write_legacy_release(out)
        command = self.command + [str(out)]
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
            self.assertTrue(out.is_symlink())
            self.assertEqual(list(root.glob(".output.snapshot-*")), [out.resolve()])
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
