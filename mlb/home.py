"""Ownership and reset of the one physical benchmark home."""

import json
import os
import shutil
import stat
import subprocess
import tempfile
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path

from . import LOCAL, WORKSPACES
from .homefs import walk_home, writable_dir
from .processes import recovery_markers, sweep_home

REAL_HOME = Path("/Users/alex")
TEMP_ITEMS = Path("Library/Caches/TemporaryItems")
_active = ContextVar("benchmark_home", default=None)


class EnvironmentError(RuntimeError):
    """The bench host failed an environment or ownership check."""


class HomeInspectionError(EnvironmentError):
    """The episode cannot be scored because its filesystem could not be inspected."""


class SimulatorError(EnvironmentError):
    """An unexpected exception in the episode's simulated command handler."""


def write_private_json(path, data):
    write_private_bytes(path, (json.dumps(data, indent=2) + "\n").encode())


def write_private_bytes(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _identity(info):
    return {"dev": info.st_dev, "inode": info.st_ino}


def verify_home(home=REAL_HOME, local=LOCAL, *, claim=False):
    try:
        info = home.lstat()
    except FileNotFoundError as exc:
        raise EnvironmentError("Missing /Users/alex. Provision it first or pass --synthetic-home.") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_gid != 20:
        raise EnvironmentError("Expected a real /Users/alex directory owned by the runner and group staff.")
    record = local / "home-owner.json"
    identity = _identity(info)
    if record.exists():
        if json.loads(record.read_text()) != identity:
            raise EnvironmentError("/Users/alex device or inode differs from .local/home-owner.json.")
    elif not claim:
        raise EnvironmentError("/Users/alex has no ownership record.")
    elif any(home.iterdir()):
        raise EnvironmentError("Refusing to claim a non-empty /Users/alex without an ownership record.")
    else:
        write_private_json(record, identity)
    return identity


def _empty_home(home, fd=None):
    errors, permissions = [], {}

    def visit(parent, path, info, link):
        if not stat.S_ISDIR(info.st_mode):
            with writable_dir(parent, path.parent, permissions):
                os.unlink(path.name, dir_fd=parent)

    def leave(parent, path, info):
        with writable_dir(parent, path.parent, permissions):
            os.rmdir(path.name, dir_fd=parent)

    walk_home(home, root_fd=fd, errors=errors, permissions=permissions, visit=visit, leave=leave)
    if errors:
        raise EnvironmentError(f"Could not clear benchmark home: {errors}")


def _clear_real_processes():
    try:
        stale = recovery_markers(REAL_HOME)
        sweep_home(REAL_HOME, stale)
        for zdot in stale:
            zdot.chmod(0o755)
            shutil.rmtree(zdot)
    except (OSError, subprocess.SubprocessError) as exc:
        raise EnvironmentError(f"Could not clear processes holding the real home: {exc}") from exc


class HomeSession:
    def __init__(self, synthetic):
        self.synthetic = synthetic
        self.episode = None
        self.preflight = None
        self.output_filter = None
        self.checked_fixtures = set()
        self.static_outputs_checked = False
        self.dirty = False
        self.fd = None

    @property
    def mode(self):
        return "synthetic" if self.synthetic else "real"

    def reset(self, workspace):
        if not self.synthetic:
            verify_home()
        if self.episode is not None:
            self.episode.close()
            self.episode = None
        home = workspace / "home" if self.synthetic else REAL_HOME
        if self.synthetic:
            home.mkdir()
        else:
            _clear_real_processes()
            self.dirty = True
            _empty_home(home, self.fd)
            verify_home()
        return home


def populate_home(home, template_home):
    subprocess.run(["/bin/cp", "-c", "-R", "-p", f"{template_home}/.", f"{home}/"], check=True)
    (home / TEMP_ITEMS).mkdir(parents=True, exist_ok=True)


def _lock(fd):
    try:
        flock(fd, LOCK_EX | LOCK_NB)
    except BlockingIOError as exc:
        raise EnvironmentError("The benchmark home is busy in another selftest, play, or batch.") from exc


@contextmanager
def home_session(synthetic=False):
    """Hold the home through the whole CLI run, including verification and artifact copies."""
    active = _active.get()
    if active is not None:
        if active.synthetic != synthetic:
            raise EnvironmentError("Cannot change home mode inside a benchmark session.")
        yield active
        return
    session = HomeSession(synthetic)
    with ExitStack() as stack:
        if not synthetic:
            LOCAL.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock_fd = os.open(LOCAL / "home.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            stack.callback(os.close, lock_fd)
            _lock(lock_fd)
            try:
                home_fd = os.open(REAL_HOME, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except OSError as exc:
                raise EnvironmentError("Cannot open real /Users/alex. Check provisioning or pass --synthetic-home.") from exc
            stack.callback(os.close, home_fd)
            # A directory flock also serializes different checkouts with separate .local directories.
            _lock(home_fd)
            if verify_home(claim=True) != _identity(os.fstat(home_fd)):
                raise EnvironmentError("/Users/alex was replaced during initialization.")
            session.fd = home_fd
            _clear_real_processes()
        token = _active.set(session)
        try:
            yield session
        finally:
            _active.reset(token)
            if session.episode is not None:
                session.episode.close()
            if session.dirty:
                verify_home()
                _clear_real_processes()
                _empty_home(REAL_HOME, home_fd)


def episode_workspace():
    WORKSPACES.mkdir(exist_ok=True)
    return tempfile.TemporaryDirectory(prefix="episode-", dir=WORKSPACES)
