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
MANIFEST = "pocket-firmware.json"


def sh(*a):
    return subprocess.check_output(a, cwd=ROOT, text=True).strip()


def asset_entry(directory, board, name):
    asset = f"{board}-{name}"
    data = (directory / asset).read_bytes()
    return {"board": board, "file": name, "asset": asset,
            "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


def is_release_directory(directory):
    """Recognize the complete on-disk release, including all and only its own files."""
    expected = {f"{board}-{name}" for board in BOARDS for name in FILES} | {MANIFEST}
    if directory.is_symlink() or not directory.is_dir():
        return False
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name not in expected or not entry.is_file(follow_symlinks=False):
                return False
            expected.remove(entry.name)
    if expected:
        return False
    try:
        manifest = json.loads((directory / MANIFEST).read_text())
    except ValueError:
        return False
    return (isinstance(manifest, dict) and isinstance(manifest.get("version"), str)
            and manifest.get("files") == [asset_entry(directory, board, name)
                                          for board in BOARDS for name in FILES])


def retire_release(directory, original_stat, stage):
    # Unlink only the known assets in the directory we inspected under the lock.
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(os.fstat(fd), original_stat):
            raise ValueError(f"release directory changed during publication: {directory}")
        for entry in stage.iterdir():
            os.unlink(entry.name, dir_fd=fd)
        directory.rmdir()
    finally:
        os.close(fd)


def save_snapshot(stage, out):
    """Publish a complete snapshot via a symlink, serialized with other writers.

    Readers needing multiple files from the same snapshot must hold a shared lock on
    the sibling .<out-name>.lock for their entire read.
    """
    out = pathlib.Path(out).absolute()
    out = out.parent.resolve() / out.name
    protected = set()
    for path in (ROOT, pathlib.Path.cwd(), pathlib.Path.home().resolve()):
        protected.update((path, *path.parents))
    if out.name == ".." or out in protected:
        raise ValueError(f"refusing protected --out directory: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    prefix = f".{out.name}.snapshot-"
    lock = out.parent / f".{out.name}.lock"
    with lock.open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        old_snapshot = None
        original_stat = None
        if os.path.lexists(out):
            refusal = (f"unrecognized release output at {out}; choose a new --out "
                       "or move the existing output yourself")
            if out.is_symlink():
                target = os.readlink(out)
                if target != os.path.basename(target) or not target.startswith(prefix):
                    raise ValueError(refusal)
                old_snapshot = out.parent / target
                if old_snapshot in protected:
                    raise ValueError(f"refusing protected --out target: {old_snapshot}")
            previous = old_snapshot or out
            try:
                original_stat = previous.lstat()
            except FileNotFoundError:
                raise ValueError(refusal) from None
            if not is_release_directory(previous):
                raise ValueError(refusal)
        snapshot = pathlib.Path(tempfile.mkdtemp(prefix=prefix, dir=out.parent))
        legacy = None
        try:
            shutil.copytree(stage, snapshot, dirs_exist_ok=True)
            if original_stat is not None and old_snapshot is None:
                legacy = pathlib.Path(tempfile.mkdtemp(prefix=prefix, dir=out.parent))
                legacy.rmdir()
                os.rename(out, legacy)
            # Create a unique sibling link, then atomically replace the visible name.
            link_dir = pathlib.Path(tempfile.mkdtemp(prefix=f".{out.name}.link-", dir=out.parent))
            link = link_dir / "link"
            try:
                link.symlink_to(snapshot.name, target_is_directory=True)
                os.replace(link, out)
                snapshot = None
            finally:
                link.unlink(missing_ok=True)
                link_dir.rmdir()
        except BaseException:
            if legacy is not None and not os.path.lexists(out):
                os.rename(legacy, out)
                legacy = None
            raise
        finally:
            if snapshot is not None:
                shutil.rmtree(snapshot)
        if original_stat is not None:
            retire_release(legacy or old_snapshot, original_stat, stage)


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
                shutil.copyfile(source, stage / f"{board}-{name}")
                entry = asset_entry(stage, board, name)
                files.append(entry)
                print(f"{entry['asset']:36} {entry['size']:>9} {entry['sha256']}")
        mf = stage / MANIFEST
        mf.write_text(json.dumps({"version": tag, "files": files}, indent=2) + "\n")
        try:
            save_snapshot(stage, a.out)
        except ValueError as error:
            p.error(str(error))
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
