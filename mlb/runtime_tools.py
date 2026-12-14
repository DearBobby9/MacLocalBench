"""Stage the benchmark's Git and Python runtime without opening the host toolchain."""

import hashlib
import os
import shutil
import stat
import tempfile
from functools import cache
from pathlib import Path

from .home import EnvironmentError
from .processes import assert_private_directory

CLT = Path("/Library/Developer/CommandLineTools")
COMPONENTS = (
    "Library/Frameworks/Python3.framework",
    "usr/bin/git",
    "usr/bin/git-shell",
    "usr/bin/scalar",
    "usr/bin/python3",
    "usr/libexec/git-core",
    "usr/share/git-core",
)

# Apple's /usr/bin/git and /usr/bin/python3 dispatch through DEVELOPER_DIR.
# Only the stock tools staged by the benchmark are available from that directory.
XCRUN = """#!/bin/zsh -f
bin=$(/usr/bin/dirname "$0")
find_tool=no
case "$1" in
    -f|--find) shift; find_tool=yes ;;
esac
case "$1" in
    git|python3)
        tool=$bin/$1
        shift
        if [ "$find_tool" = yes ]; then
            printf '%s\\n' "$tool"
        else
            exec "$tool" "$@"
        fi
        ;;
    *) printf 'Tool is unavailable in the benchmark environment.\\n' >&2; exit 1 ;;
esac
"""


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@cache
def _stock_entries():
    """Fingerprint the selected immutable stock files and their internal links."""
    entries = {}
    for component in COMPONENTS:
        path = CLT / component
        paths = (path, *sorted(path.rglob("*"))) if not path.is_symlink() and path.is_dir() else (path,)
        for item in paths:
            info = item.lstat()
            key = item.relative_to(CLT).as_posix()
            if info.st_uid != 0 or (not stat.S_ISLNK(info.st_mode) and info.st_mode & 0o022):
                raise EnvironmentError("A stock developer-tool file is writable by a non-owner.")
            if stat.S_ISLNK(info.st_mode):
                target = item.readlink()
                if target.is_absolute() or not item.resolve(strict=True).is_relative_to(CLT):
                    raise EnvironmentError("A stock developer-tool link leaves the packaged tree.")
                entries[key] = ("link", str(target), 0)
            elif stat.S_ISDIR(info.st_mode):
                entries[key] = ("dir", "", 0o555)
            elif stat.S_ISREG(info.st_mode):
                entries[key] = ("file", file_digest(item), 0o555 if info.st_mode & 0o111 else 0o444)
            else:
                raise EnvironmentError("Unexpected entry in the stock developer tools.")
    return entries


def toolchain_path(stub_root):
    checksum = hashlib.sha256(repr(_stock_entries()).encode() + XCRUN.encode()).hexdigest()[:20]
    return stub_root / f"toolchain-{checksum}"


def _validate(staged, entries):
    assert_private_directory(staged)
    if stat.S_IMODE(staged.stat().st_mode) != 0o555:
        raise EnvironmentError("The packaged developer-tools directory is writable.")
    if not (staged / "usr/bin/xcrun").is_file() or (staged / "usr/bin/xcrun").read_text() != XCRUN:
        raise EnvironmentError("Unexpected benchmark developer-tool launcher.")
    expected = set(entries) | {"usr/bin/xcrun"}
    expected |= {parent.as_posix() for name in expected for parent in Path(name).parents if parent != Path(".")}
    actual = {path.relative_to(staged).as_posix() for path in staged.rglob("*")}
    if actual != expected:
        raise EnvironmentError("Unexpected contents in the packaged developer tools.")
    for name, (kind, value, mode) in entries.items():
        path = staged / name
        info = path.lstat()
        if info.st_uid != os.getuid():
            raise EnvironmentError("Unexpected ownership in the packaged developer tools.")
        if kind == "link":
            if not path.is_symlink() or str(path.readlink()) != value or not path.resolve(strict=True).is_relative_to(staged):
                raise EnvironmentError("Unexpected link in the packaged developer tools.")
        elif stat.S_IMODE(info.st_mode) != mode:
            raise EnvironmentError("Unexpected mode in the packaged developer tools.")
        elif kind == "dir" and not stat.S_ISDIR(info.st_mode):
            raise EnvironmentError("Unexpected directory in the packaged developer tools.")
        elif kind == "file" and (not stat.S_ISREG(info.st_mode) or file_digest(path) != value):
            raise EnvironmentError("Unexpected file in the packaged developer tools.")


@cache
def install_toolchain(stub_root):
    entries = _stock_entries()
    target = toolchain_path(stub_root)
    if not target.is_dir():
        staged = Path(tempfile.mkdtemp(prefix=".toolchain-", dir=stub_root))
        try:
            for name, (kind, value, mode) in entries.items():
                path = staged / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if kind == "link":
                    path.symlink_to(value)
                elif kind == "dir":
                    path.mkdir(exist_ok=True)
                else:
                    shutil.copyfile(CLT / name, path)
                    path.chmod(mode)
            script = staged / "usr/bin/xcrun"
            script.write_text(XCRUN)
            script.chmod(0o555)
            for path in sorted(staged.rglob("*"), reverse=True):
                if not path.is_symlink() and path.is_dir():
                    path.chmod(0o555)
            staged.chmod(0o555)
            _validate(staged, entries)
            try:
                staged.rename(target)
            except OSError:
                if not target.is_dir():
                    raise
        finally:
            if staged.is_dir():
                staged.chmod(0o755)
                for path in staged.rglob("*"):
                    if not path.is_symlink() and path.is_dir():
                        path.chmod(0o755)
                shutil.rmtree(staged)
    _validate(target, entries)
    return target
