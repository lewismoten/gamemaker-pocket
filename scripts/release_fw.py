#!/usr/bin/env python3
"""Stage firmware release assets and optionally publish them with the GitHub CLI.

Run scripts/build-pages.sh first (or pass --build). The default is a dry run.
--out selects the persistent snapshot (default .pio/release-fw); --tag sets its version.
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
BOARDS = ["cyd-2432s028", "esp32-3248s035"]
FILES = ["bootloader.bin", "partitions.bin", "firmware.bin", "littlefs.bin"]


def sh(*a):
    return subprocess.check_output(a, cwd=ROOT, text=True).strip()


def save_snapshot(stage, out):
    """Publish a complete snapshot via a symlink, serialized with other writers.

    Readers needing multiple files from the same snapshot must hold a shared lock on
    the sibling .<out-name>.lock for their entire read.
    """
    out = pathlib.Path(os.path.abspath(out))
    out.parent.mkdir(parents=True, exist_ok=True)
    prefix = f".{out.name}.snapshot-"
    lock = out.parent / f".{out.name}.lock"
    with lock.open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        snapshot = pathlib.Path(tempfile.mkdtemp(prefix=prefix, dir=out.parent))
        link = None
        legacy = None
        old_snapshot = None
        try:
            shutil.copytree(stage, snapshot, dirs_exist_ok=True)
            if out.is_symlink():
                target = os.readlink(out)
                candidate = out.parent / target
                if (not os.path.isabs(target) and candidate.parent == out.parent
                        and candidate.name.startswith(prefix)):
                    old_snapshot = candidate
            elif out.exists():
                if not out.is_dir():
                    raise ValueError(f"output path is not a directory: {out}")
                legacy = pathlib.Path(tempfile.mkdtemp(prefix=prefix, dir=out.parent))
                legacy.rmdir()
                os.rename(out, legacy)
            # Create a unique sibling link, then atomically replace the visible name.
            link_dir = pathlib.Path(tempfile.mkdtemp(prefix=f".{out.name}.link-", dir=out.parent))
            link = link_dir / "link"
            try:
                link.symlink_to(snapshot.name, target_is_directory=True)
                os.replace(link, out)
            finally:
                link.unlink(missing_ok=True)
                link_dir.rmdir()
            snapshot = None
        except BaseException:
            if legacy is not None and not os.path.lexists(out):
                os.rename(legacy, out)
                legacy = None
            raise
        finally:
            if snapshot is not None:
                shutil.rmtree(snapshot)
        for previous in (legacy, old_snapshot):
            if previous is not None:
                shutil.rmtree(previous)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--build", action="store_true")
    p.add_argument("--publish", action="store_true")
    p.add_argument("--tag")
    p.add_argument("--out", default=str(ROOT / ".pio" / "release-fw"))
    a = p.parse_args()
    if a.build:
        subprocess.check_call(["sh", str(ROOT / "scripts" / "build-pages.sh")])
    git = sh("git", "rev-parse", "--short=7", "HEAD")
    tag = a.tag or f"fw-{datetime.date.today().isoformat()}-{git}"
    with tempfile.TemporaryDirectory(prefix="pocket-release-fw-") as work:
        stage = pathlib.Path(work)
        files = []
        for board in BOARDS:
            for name in FILES:
                source = ROOT / "docs" / "fw" / board / name
                if not source.is_file():
                    sys.exit(f"missing {source.relative_to(ROOT)}; run scripts/build-pages.sh (or --build)")
                asset = f"{board}-{name}"
                shutil.copyfile(source, stage / asset)
                files.append({"board": board, "file": name, "asset": asset})
        # Hash the copied bytes, not the source files that may change while staging.
        for entry in files:
            data = (stage / entry["asset"]).read_bytes()
            entry.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
            print(f"{entry['asset']:36} {entry['size']:>9} {entry['sha256']}")
        mf = stage / "pocket-firmware.json"
        mf.write_text(json.dumps({"version": tag, "files": files}, indent=2) + "\n")
        save_snapshot(stage, a.out)
        print(f"manifest: {pathlib.Path(a.out) / mf.name}\ntag: {tag}")
        if not a.publish:
            print("dry run; to publish, rerun with --publish")
            return
        cmd = ["gh", "release", "create", tag, str(mf), *[str(stage / e["asset"]) for e in files],
               "--title", f"Pocket Player firmware {tag}",
               "--notes", f"Firmware images for the web flasher, built from {git}. Hashes are in pocket-firmware.json."]
        subprocess.check_call(cmd, cwd=ROOT)


if __name__ == "__main__":
    main()
