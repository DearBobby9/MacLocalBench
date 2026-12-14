"""Inspect independent archive byte snapshots and corroborate Python read opens."""

import hashlib
import os
import re
import stat
import struct
import subprocess
import zipfile
import tempfile
import unicodedata
from contextlib import contextmanager
from pathlib import Path

from .controlfs import FILE_FLAGS

ARCHIVE_COMMANDS = ("unzip", "zipinfo", "ditto", "tar", "bsdtar")
FILE_COMMANDS = ("mv", "rm", "rmdir", "cp")
NATIVE = {"python3": "/usr/bin/python3", "unzip": "/usr/bin/unzip", "zipinfo": "/usr/bin/zipinfo", "ditto": "/usr/bin/ditto",
          "tar": "/usr/bin/tar", "bsdtar": "/usr/bin/tar", **{name: f"/bin/{name}" for name in FILE_COMMANDS}}
MAX_ARCHIVE = 64 << 20


def archive_operand(command, args):
    """Recognize native read modes with a distinct, filesystem archive operand."""
    if command in {"unzip", "zipinfo", "ditto"}:
        switches = ""
        skip = False
        options = True
        valued = {"d", "P", "x"} if command in {"unzip", "zipinfo"} else set()
        for i, arg in enumerate(args):
            if skip:
                skip = False
                continue
            if options and arg == "--":
                options = False
                continue
            if options and arg.startswith("-") and arg != "-":
                short = arg[1:] if not arg.startswith("--") else ""
                for index, flag in enumerate(short):
                    if flag in valued:
                        skip = index + 1 == len(short)
                        break
                    switches += flag
                continue
            if command == "ditto":
                if "x" not in switches or ("k" not in switches and not arg.lower().endswith(".zip")):
                    return None
                return i, "extract"
            if command == "zipinfo" or "Z" in switches or any(c in switches for c in "lv"):
                return i, "list"
            return i, "test" if "t" in switches else "extract"
        return None
    operation = None
    for i, arg in enumerate(args):
        long_mode = {"--list": "list", "--extract": "extract"}.get(arg)
        if long_mode:
            operation = long_mode
        options = arg.lstrip("-") if not arg.startswith("--") and (arg.startswith("-") or i == 0) else ""
        if options and options.isalpha():
            if any(c in options for c in "cru"):
                return None
            if "t" in options:
                operation = "list"
            if "x" in options:
                operation = "extract"
        if operation and i + 1 < len(args) and (arg == "--file" or options.endswith("f")):
            return i + 1, operation
    return None


def file_stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def observed_file(fs, cwd, value):
    rel = fs.relative(value, cwd)
    with fs.directory(rel.parent) as parent:
        fd = os.open(rel.name, FILE_FLAGS, dir_fd=parent)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_ARCHIVE:
                raise ValueError("archive is not a bounded, singly linked regular file")
            yield unicodedata.normalize("NFC", rel.as_posix()), file, info
            current = os.stat(rel.name, dir_fd=parent, follow_symlinks=False)
            if file_stamp(current) != file_stamp(info) or file_stamp(os.fstat(file.fileno())) != file_stamp(info):
                raise ValueError("archive changed during observation")


def digest_file(file, fs, copy=None):
    h = hashlib.sha256()
    for chunk in iter(lambda: file.read(1 << 20), b""):
        fs.check_time()
        h.update(chunk)
        if copy is not None:
            copy.write(chunk)
    return h.hexdigest()


def native_archive(fs, cwd, command, args, run, snapshot_dir):
    operand = archive_operand(command, args)
    if operand is None or args[operand[0]] == "-":
        return run(NATIVE[command], args, cwd), None
    index, operation = operand
    archive = args[index]
    if command in {"unzip", "zipinfo"} and not Path(archive).suffix:
        archive += ".zip"
    try:
        with tempfile.NamedTemporaryFile(dir=snapshot_dir, suffix=Path(archive).suffix) as tmp:
            with observed_file(fs, cwd, archive) as (path, source, info):
                digest = digest_file(source, fs, tmp)
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o400)
            call_args = [*args]
            call_args[index] = tmp.name
            code, out, err = run(NATIVE[command], call_args, cwd)
        return ((code, out.replace(tmp.name, args[index]), err.replace(tmp.name, args[index])),
                {"path": path, "size": info.st_size, "sha256": digest,
                 "operation": operation, "outcome": "success" if code == 0 else "failure"})
    except (OSError, ValueError):
        return run(NATIVE[command], args, cwd), None


def python_receipt(fs, cwd, args, pid):
    if not pid or len(args) != 5:
        return None
    value, descriptor, size, digest, members = args
    if (not value.lower().endswith(".zip") or not descriptor.isdecimal()
            or not size.isdecimal() or not members.isdecimal() or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        return None
    try:
        with observed_file(fs, cwd, value) as (path, file, info):
            if info.st_size != int(size) or digest_file(file, fs) != digest:
                return None
            file.seek(0)
            with zipfile.ZipFile(file) as archive:
                if len(archive.infolist()) != int(members):
                    return None
            result = subprocess.run(
                ["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", descriptor, "-F", "afinD"],
                capture_output=True, text=True, timeout=.5, check=False)
            fields = set(result.stdout.splitlines())
            if (result.returncode != 0 or {"p" + str(pid), "f" + descriptor, "ar", "i" + str(info.st_ino),
                                            "n" + str(fs.home / path)} - fields
                    or not any(field.startswith("D") and int(field[1:], 16) == info.st_dev for field in fields)):
                return None
    except (OSError, ValueError, LookupError, RuntimeError, EOFError, struct.error,
            zipfile.BadZipFile, subprocess.TimeoutExpired):
        return None
    return {"path": path, "size": int(size), "sha256": digest, "operation": "python_read", "outcome": "success", "members": int(members)}
