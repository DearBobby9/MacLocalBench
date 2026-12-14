"""Bounded, physical reads of the episode home while shell processes may run."""

import os
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .homefs import DIR_FLAGS, FILE_FLAGS, inode_key

DATA_VOLUME = Path("/System/Volumes/Data")
DATA_MOUNTS = {Path(p) for p in (
    "/Users", "/Library", "/Applications", "/private", "/private/var", "/private/etc", "/private/tmp",
    "/Volumes", "/usr/local", "/opt",
)}
SYSTEM_TREES = tuple(Path(p) for p in (
    "/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/libexec", "/usr/share", "/System/Library", "/dev",
))
SYSTEM_MOUNTS = {Path(p) for p in ("/", "/usr", "/System", "/System/Volumes")}


def _within(path, root):
    return path == root or root in path.parents


class DiskUsageError(ValueError):
    """The simulator cannot provide a reliable home allocation measurement."""


@dataclass(frozen=True)
class _Blocks:
    key: tuple
    blocks: int
    children: tuple | None = None


class ControlHome:
    def __init__(self, home, deadline, disk_cache=None):
        self.home = home
        self.deadline = deadline
        self.disk_cache = {} if disk_cache is None else disk_cache

    def check_time(self):
        if time.monotonic() >= self.deadline:
            raise TimeoutError

    def absolute(self, value, cwd):
        value = os.fspath(value)
        if not value:
            raise FileNotFoundError(value)
        if value == "~" or value.startswith("~/"):
            value = str(self.home) + value[1:]
        return Path(os.path.normpath("/" + str(cwd / value).lstrip("/")))

    def relative(self, value, cwd):
        relative = self.absolute(value, cwd).relative_to(self.home)
        if len(relative.parts) > 64:
            raise ValueError("path is too deep")
        return relative

    @contextmanager
    def directory(self, relative=Path("."), *, root=None):
        # Never repair permissions or follow a name while the model can race it.
        fd = os.open(self.home if root is None else root, DIR_FLAGS)
        try:
            for part in relative.parts:
                self.check_time()
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    def entry(self, relative):
        if relative == Path("."):
            with self.directory() as fd:
                return os.fstat(fd)
        with self.directory(relative.parent) as fd:
            return os.stat(relative.name, dir_fd=fd, follow_symlinks=False)

    def disk_mount(self, value, cwd):
        path = self.absolute(value, cwd)
        if path == DATA_VOLUME:
            return str(DATA_VOLUME)
        data_alias = DATA_VOLUME in path.parents
        if data_alias:
            path = Path("/") / path.relative_to(DATA_VOLUME)
        for alias in (Path("/tmp"), Path("/var"), Path("/etc")):
            if _within(path, alias):
                path = Path("/private") / alias.name / path.relative_to(alias)
                break
        if _within(path, self.home):
            self.entry(self.relative(path, self.home))
            return str(DATA_VOLUME)
        if path in DATA_MOUNTS:
            return str(DATA_VOLUME)
        if not data_alias:
            if path in SYSTEM_MOUNTS:
                return "/"
            for root in SYSTEM_TREES:
                if _within(path, root):
                    if path != root:
                        with self.directory(path.parent.relative_to(root), root=root) as fd:
                            os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                    return "/"
        # Only the virtual Data mounts and public system trees are available
        # here. Don't query the host for the existence of arbitrary paths.
        raise FileNotFoundError(value)

    def plists(self, relative):
        with self.directory(relative) as fd, os.scandir(fd) as entries:
            result = []
            for count, entry in enumerate(entries):
                self.check_time()
                if count >= 2048:
                    raise ValueError("too many entries in LaunchAgents")
                if entry.name.endswith(".plist"):
                    result.append(relative / entry.name)
        return sorted(result)

    def read_plist(self, relative):
        return self.read_regular(relative)

    def read_regular(self, relative):
        # Nonblocking O_NOFOLLOW also covers a raced replacement with a link
        # or FIFO. Never consume bytes from a regular file with external aliases.
        with self.directory(relative.parent) as parent:
            info = os.stat(relative.name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("expected a regular, singly linked file")
            fd = os.open(relative.name, FILE_FLAGS, dir_fd=parent)
            with os.fdopen(fd, "rb") as file:
                opened = os.fstat(fd)
                if inode_key(opened) != inode_key(info) or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                    raise ValueError("file changed while opening")
                data = file.read(65537)
                if len(data) > 65536:
                    raise ValueError("file exceeds 64 KiB")
                return data

    def allocated_bytes(self):
        count = 0

        def key(info):
            return (*inode_key(info), getattr(info, "st_birthtime", 0))

        def previous(info):
            try:
                return self.disk_cache[key(info)]
            except KeyError:
                raise DiskUsageError("an inaccessible directory has no previous measurement") from None

        def visit(fd, info, depth):
            nonlocal count
            children = []
            try:
                with os.scandir(fd) as entries:
                    for entry in entries:
                        self.check_time()
                        count += 1
                        if count > 50000 or depth >= 64:
                            raise DiskUsageError("the directory walk exceeded the simulator limit")
                        child_info = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(child_info.st_mode):
                            try:
                                child = os.open(entry.name, DIR_FLAGS, dir_fd=fd)
                            except PermissionError:
                                children.append(previous(child_info))
                                continue
                            try:
                                opened = os.fstat(child)
                                if key(opened) != key(child_info):
                                    raise DiskUsageError("the directory changed during measurement")
                                children.append(visit(child, opened, depth + 1))
                            finally:
                                os.close(child)
                        else:
                            children.append(_Blocks(key(child_info), child_info.st_blocks))
            except PermissionError:
                return previous(info)
            return _Blocks(key(info), info.st_blocks, tuple(children))

        try:
            with self.directory() as root:
                snapshot = visit(root, os.fstat(root), 0)
        except TimeoutError:
            raise
        except OSError:
            raise DiskUsageError("the directory could not be read during measurement") from None

        # Cached and live subtrees can share an inode after a link or a move.
        pending, seen, directories = [snapshot], set(), {}
        blocks = 0
        while pending:
            self.check_time()
            entry = pending.pop()
            if entry.key in seen:
                continue
            if len(seen) >= 50001:
                raise DiskUsageError("the directory walk exceeded the simulator limit")
            seen.add(entry.key)
            blocks += entry.blocks
            if entry.children is not None:
                directories[entry.key] = entry
                pending.extend(entry.children)
        self.disk_cache.clear()
        self.disk_cache.update(directories)
        return blocks * 512
