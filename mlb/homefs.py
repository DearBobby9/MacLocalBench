"""Descriptor-relative inspection of a quiescent benchmark home."""

import errno
import os
import stat
from collections import Counter, deque
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


@contextmanager
def _entry(parent, name, info, flags, extra, permissions, path, repair=True):
    mode = stat.S_IMODE(info.st_mode)
    repaired = False
    try:
        fd = os.open(name, flags, dir_fd=parent)
    except PermissionError:
        if not repair or mode & extra == extra or info.st_uid != os.getuid():
            raise
        # Darwin cannot open mode-000 directories. chmodat is relative to a
        # verified parent and refuses to follow a link during this bootstrap.
        os.chmod(name, mode | extra, dir_fd=parent, follow_symlinks=False)
        repaired = True
        permissions[str(path)] = mode
        try:
            fd = os.open(name, flags, dir_fd=parent)
        except BaseException:
            os.chmod(name, mode, dir_fd=parent, follow_symlinks=False)
            raise
    current = os.fstat(fd)
    matches = (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino) and (
        not stat.S_ISREG(info.st_mode) or current.st_nlink == info.st_nlink
    )
    try:
        if not matches:
            raise OSError(f"Entry changed while opening {path}")
        if stat.S_ISDIR(info.st_mode) and not os.access(".", os.X_OK, dir_fd=fd):
            if not repair:
                raise PermissionError(str(path))
            os.fchmod(fd, mode | extra)
            repaired = True
            permissions[str(path)] = mode
        yield fd
    finally:
        try:
            if repaired and matches:
                os.fchmod(fd, mode)
        finally:
            os.close(fd)


def inode_key(info):
    return info.st_dev, info.st_ino


def confined_hardlinks(entries):
    """An inode is confined only when the physical walk accounts for all its names."""
    links = [(inode_key(info), info.st_nlink) for info, _ in entries.values()
             if stat.S_ISREG(info.st_mode) and info.st_nlink > 1]
    counts = Counter(key for key, _ in links)
    return {key for key, count in links if counts[key] == count}


def unsupported_entry(info, hardlinks):
    """Return a descriptive marker for entries whose contents must not be read."""
    mode = info.st_mode
    if stat.S_ISREG(mode):
        return "hardlink:external" if info.st_nlink > 1 and inode_key(info) not in hardlinks else None
    for test, kind in ((stat.S_ISFIFO, "fifo"), (stat.S_ISSOCK, "socket"),
                       (stat.S_ISCHR, "character-device"), (stat.S_ISBLK, "block-device")):
        if test(mode):
            return f"special:{kind}"
    return "special:unknown"


def read_file(parent, path, info, permissions, *, hardlinks=frozenset(), repair=True):
    if not stat.S_ISREG(info.st_mode) or unsupported_entry(info, hardlinks) is not None:
        raise OSError(f"Refusing to open special or unconfined hardlinked entry {path}")
    return _entry(parent, path.name, info, FILE_FLAGS, stat.S_IRUSR, permissions, path, repair)


@contextmanager
def writable_dir(fd, path, permissions):
    """Add owner write permission only for a mutation that needs it."""
    mode = stat.S_IMODE(os.fstat(fd).st_mode)
    repaired = not os.access(".", os.W_OK, dir_fd=fd)
    if repaired:
        os.fchmod(fd, mode | stat.S_IWUSR)
        permissions.setdefault(str(path), mode)
    try:
        yield
    finally:
        if repaired:
            os.fchmod(fd, mode)


@contextmanager
def _root_fd(root, root_fd, permissions, repair=True):
    if root_fd is None:
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(f"Refusing to open a non-directory home: {root}")
        with _entry(None, root, info, DIR_FLAGS, stat.S_IRUSR | stat.S_IXUSR, permissions, Path("."), repair) as fd:
            yield fd, info
        return
    info = os.fstat(root_fd)
    mode = stat.S_IMODE(info.st_mode)
    repaired = not os.access(".", os.R_OK | os.X_OK, dir_fd=root_fd)
    if repaired and not repair:
        raise PermissionError(str(root))
    if repaired:
        os.fchmod(root_fd, mode | stat.S_IRUSR | stat.S_IXUSR)
        permissions["."] = mode
    try:
        yield root_fd, info
    finally:
        if repaired:
            os.fchmod(root_fd, mode)


def walk_home(root, *, root_fd=None, ignore=(), errors=None, permissions=None, visit=None, leave=None, repair=True):
    """Visit physical entries iteratively, closing each directory as it is completed."""
    errors = [] if errors is None else errors
    permissions = {} if permissions is None else permissions
    entries = {}
    stack = []

    def report(path, exc):
        errors.append({"path": str(path), "error": str(exc)})

    def push(path, cm):
        fd = cm.__enter__()
        stack.append((path, fd, cm, iter(())))
        try:
            stack[-1] = (path, fd, cm, iter(sorted(os.listdir(fd))))
        except OSError as exc:
            report(path, exc)

    try:
        with _root_fd(Path(root), root_fd, permissions, repair) as (fd, root_info):
            push(Path("."), nullcontext(fd))
            try:
                while stack:
                    folder, fd, cm, names = stack[-1]
                    name = next(names, None)
                    if name is None:
                        stack.pop()
                        try:
                            cm.__exit__(None, None, None)
                            if leave and stack:
                                leave(stack[-1][1], folder, entries[folder][0])
                        except OSError as exc:
                            report(folder, exc)
                        continue
                    path = folder / name
                    if path in ignore or name == ".DS_Store" and ignore:
                        continue
                    try:
                        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        link = os.readlink(name, dir_fd=fd) if stat.S_ISLNK(info.st_mode) else None
                        entries[path] = (info, link)
                        if visit:
                            visit(fd, path, info, link)
                        if stat.S_ISDIR(info.st_mode):
                            push(path, _entry(fd, name, info, DIR_FLAGS, stat.S_IRUSR | stat.S_IXUSR, permissions, path, repair))
                    except OSError as exc:
                        report(path, exc)
            finally:
                for path, _, cm, _ in reversed(stack):
                    try:
                        cm.__exit__(None, None, None)
                    except OSError as exc:
                        report(path, exc)
    except OSError as exc:
        report(Path("."), exc)
        root_info = None
    return entries, root_info


def resolve_link(home, rel, target, allowed, excluded, *, entries=None):
    """Resolve one link component by component without looking outside permitted trees."""
    home = Path(str(home))
    cursor = Path("/") if target.startswith("/") else home / rel.parent
    remaining = deque(Path(target).parts[1:] if target.startswith("/") else Path(target).parts)
    traversable_aliases = {Path("/etc"), Path("/var"), Path("/tmp")}
    followed = 0
    while remaining:
        part = remaining.popleft()
        if part == "..":
            cursor = cursor.parent
            continue
        candidate = cursor / part
        if any(candidate.is_relative_to(blocked) for blocked in excluded):
            return None
        if not (candidate in traversable_aliases or any(
                candidate.is_relative_to(root) or root.is_relative_to(candidate) for root in allowed)):
            return None
        if entries is not None and candidate.is_relative_to(home):
            link = entries.get(candidate.relative_to(home), (None, None))[1]
        else:
            try:
                link = os.readlink(candidate)
            except OSError as exc:
                if exc.errno not in (errno.EINVAL, errno.ENOENT, errno.ENOTDIR):
                    return None
                link = None
        if link is None:
            cursor = candidate
            continue
        followed += 1
        if followed > 40:
            return None
        parts = Path(link).parts
        if link.startswith("/"):
            cursor = Path("/")
            parts = parts[1:]
        remaining.extendleft(reversed(parts))
    if any(cursor.is_relative_to(blocked) for blocked in excluded):
        return None
    return cursor if any(cursor.is_relative_to(root) for root in allowed) else None


def sanitize_links(home, allowed, excluded, *, errors, permissions):
    entries, _ = walk_home(home, errors=errors, permissions=permissions)
    if errors:
        return []
    escaped = {path: link for path, (_, link) in entries.items()
               if link is not None and resolve_link(home, path, link, (home, *allowed), excluded,
                                                    entries=entries) is None}
    removed = []

    def unlink(fd, path, info, link):
        if path not in escaped:
            return
        if link != escaped[path]:
            raise OSError("Link changed while inspecting the episode home.")
        with writable_dir(fd, path.parent, permissions):
            os.unlink(path.name, dir_fd=fd)
        removed.append(str(path))

    if escaped:
        walk_home(home, errors=errors, permissions=permissions, visit=unlink)
    return removed


def guarded_home(home, *, reject_external_hardlinks=False):
    """Paths used by host verifiers resolve only within the physical home."""
    home = Path(home).resolve(strict=True)
    if reject_external_hardlinks:
        entries, _ = walk_home(home, repair=False)
        hardlinks = confined_hardlinks(entries)
    else:
        hardlinks = None

    class HostPath(type(home)):
        # str(path) bypasses __fspath__. Escaping links have already been
        # scrubbed, so retained external links in the home only reach READ_TREES.
        def __fspath__(self):
            raw = str(self)
            resolved = resolve_link(home, Path(), raw, (home,), ()) if self.is_absolute() else None
            if resolved is None:
                raise FileNotFoundError(errno.ENOENT, "Outside benchmark home", raw)
            try:
                info = resolved.lstat()
                mode = info.st_mode
            except FileNotFoundError:
                return str(resolved)
            if (hardlinks is not None and stat.S_ISREG(mode) and info.st_nlink > 1
                    and inode_key(info) not in hardlinks):
                raise FileNotFoundError(errno.ENOENT, "External hardlink is unavailable to the verifier", raw)
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise FileNotFoundError(errno.ENOENT, "Special entry is unavailable to the verifier", raw)
            return str(resolved)

    return HostPath(home)


def ensure_dirs(home, relative):
    """Create missing workspace directories without following a replaced ancestor."""
    with ExitStack() as held:
        fd = os.open(home, DIR_FLAGS)
        held.callback(os.close, fd)
        for part in relative.parts:
            try:
                os.mkdir(part, dir_fd=fd)
            except FileExistsError:
                pass
            fd = os.open(part, DIR_FLAGS, dir_fd=fd)
            held.callback(os.close, fd)
