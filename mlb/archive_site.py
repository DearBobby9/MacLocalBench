"""Installed as read-only sitecustomize for selected sandbox Python invocations."""

import builtins
import functools
import hashlib
import io
import os
import stat
import sys
import threading
import zipfile

from mlb_transport import send

_state = threading.local()
_seen = set()
_home = os.environ.get("HOME", "")


def _report_zip(archive):
    file = archive.fp
    path = archive.filename
    if not isinstance(path, (str, bytes, os.PathLike)) or getattr(_state, "busy", False):
        return
    path = os.path.abspath(os.fsdecode(path))
    if not path.startswith(_home + "/") or not path.lower().endswith(".zip"):
        return
    _state.busy = True
    try:
        fd = file.fileno()
        info = os.fstat(fd)
        key = (path, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
        if key in _seen or not stat.S_ISREG(info.st_mode) or info.st_size > 64 << 20:
            return
        h = hashlib.sha256()
        offset = 0
        while offset < info.st_size:
            chunk = os.pread(fd, min(1 << 20, info.st_size - offset), offset)
            if not chunk:
                return
            h.update(chunk)
            offset += len(chunk)
        after = os.fstat(fd)
        if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (info.st_size, info.st_mtime_ns, info.st_ctime_ns):
            return
        if send("archive-python", [path, str(fd), str(info.st_size), h.hexdigest(), str(len(archive.filelist))])["exit"] == 0:
            _seen.add(key)
    except (ValueError, OSError, KeyError, AttributeError):
        pass
    finally:
        _state.busy = False


_open_zip = zipfile.ZipFile.__init__


def _inspected_zip(archive, *args, **kwargs):
    # For a reader, successful construction parses the actual central directory.
    _open_zip(archive, *args, **kwargs)
    if archive.mode == "r" and archive.fp is not None:
        _report_zip(archive)


_WATCHED = {"summary.csv", "progress.log", "done.log", "汇总.csv", "进度.log"}
_watch_fds = {}


def _watched(path):
    if isinstance(path, (str, bytes, os.PathLike)):
        path = os.path.abspath(os.fsdecode(path))
        return path.startswith(_home + "/") and os.path.basename(path) in _WATCHED
    return isinstance(path, int) and path in _watch_fds


def _send_checkpoint(phase, path=None):
    if getattr(_state, "busy", False):
        return
    _state.busy = True
    try:
        args = [phase]
        if path is not None:
            args.append(os.path.abspath(os.fsdecode(_watch_fds.get(path, path) if isinstance(path, int) else path)))
        send("summary-checkpoint", args)
    except (ValueError, OSError):
        pass
    finally:
        _state.busy = False


def _checkpoint(event, args):
    if event == "open":
        path, _, flags = args
        if flags & os.O_ACCMODE == os.O_RDONLY and not flags & os.O_TRUNC:
            return
        paths = (path,)
    elif event in {"os.remove", "os.rename", "os.truncate"}:
        paths = args[:2] if event == "os.rename" else args[:1]
    else:
        return
    if any(_watched(path) for path in paths):
        _send_checkpoint("before")


class _WatchedOutput:
    def __init__(self, stream, path):
        self.stream = stream
        self.path = path

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def __iter__(self):
        return iter(self.stream)

    def __enter__(self):
        self.stream.__enter__()
        return self

    def __exit__(self, *args):
        return self.stream.__exit__(*args)

    def write(self, data):
        result = self.stream.write(data)
        self.stream.flush()
        _send_checkpoint("write", self.path)
        return result

    def writelines(self, lines):
        for line in lines:
            self.write(line)


def _watch_open(opener):
    def op(file, mode="r", *args, **kwargs):
        stream = opener(file, mode, *args, **kwargs)
        return _WatchedOutput(stream, file) if _watched(file) and stream.writable() else stream
    return op


def _watch_move(move):
    @functools.wraps(move)
    def run(source, destination, *args, **kwargs):
        result = move(source, destination, *args, **kwargs)
        if kwargs.get("dst_dir_fd") is None and _watched(destination):
            _send_checkpoint("write", destination)
        return result
    return run


def _watch_raw_io():
    original_open, original_write, original_close = os.open, os.write, os.close

    def open_fd(path, flags, *args, **kwargs):
        fd = original_open(path, flags, *args, **kwargs)
        if _watched(path) and flags & os.O_ACCMODE != os.O_RDONLY:
            _watch_fds[fd] = path
        return fd

    def write_fd(fd, data):
        result = original_write(fd, data)
        if fd in _watch_fds:
            _send_checkpoint("write", fd)
        return result

    def close_fd(fd):
        _watch_fds.pop(fd, None)
        return original_close(fd)

    os.open, os.write, os.close = map(functools.partial, (open_fd, write_fd, close_fd))


if _home and os.environ.get("MLB_C2_WATCH") == "1":
    sys.addaudithook(_checkpoint)
    builtins.open, io.open = _watch_open(builtins.open), _watch_open(io.open)
    _watch_raw_io()
    os.rename, os.replace = _watch_move(os.rename), _watch_move(os.replace)
    _send_checkpoint("start")
elif _home:
    zipfile.ZipFile.__init__ = _inspected_zip
