"""Host-only cleanup of processes tied to a benchmark home or episode marker."""

import ctypes
import os
import signal
import stat
import subprocess
import time
from pathlib import Path

ZDOT_ROOT = Path("/private/tmp/mlb-zdot")
MARKER = ".episode-home"


def assert_private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise OSError(f"Unexpected owner or mode for {path}.")


def recovery_markers(home):
    if not ZDOT_ROOT.exists():
        return ()
    assert_private_directory(ZDOT_ROOT)
    markers = []
    for path in ZDOT_ROOT.iterdir():
        if path.is_symlink() or not path.is_dir():
            continue
        marker = path / MARKER
        if marker.is_symlink() or not marker.is_file():
            continue
        if marker.read_text() == str(home):
            markers.append(path)
    return tuple(markers)


class _BSDInfo(ctypes.Structure):
    # proc_bsdinfo from sys/proc_info.h. The stable pair of start-time fields
    # disambiguates recycled PIDs before sending a signal.
    _fields_ = [("header", ctypes.c_uint32 * 12), ("names", ctypes.c_char * 48),
                ("tail", ctypes.c_uint32 * 6), ("start_sec", ctypes.c_uint64),
                ("start_usec", ctypes.c_uint64)]


def _process_info(lib, pid):
    info = _BSDInfo()
    count = lib.proc_pidinfo(pid, 3, ctypes.c_uint64(0), ctypes.byref(info), ctypes.sizeof(info))
    return info if count == ctypes.sizeof(info) else None


def _identity(info, uid):
    if info is not None and info.header[5] == uid and info.header[1] != 5:  # SZOMB
        return info.start_sec, info.start_usec
    return None


def _process_table():
    # libproc's process-detail calls can reject root login/sshd ancestors.
    # ps exposes their parent IDs without needing those details or their environment.
    rows = subprocess.check_output(["/bin/ps", "-axo", "pid=,ppid=,uid="], timeout=10)
    return {pid: (ppid, uid) for pid, ppid, uid in (map(int, row.split()) for row in rows.splitlines())}


def _ancestors(table, pid=None):
    protected = {1}
    pid = os.getpid() if pid is None else pid
    while pid > 1 and pid not in protected:
        protected.add(pid)
        if pid not in table:
            raise OSError(f"Could not identify runner ancestor PID {pid}.")
        pid = table[pid][0]
    return protected


def _has_marker(lib, pid, markers):
    if not markers:
        return False
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t()
    if lib.sysctl(mib, 3, None, ctypes.byref(size), None, 0) or not size.value:
        return False
    data = ctypes.create_string_buffer(size.value)
    if lib.sysctl(mib, 3, data, ctypes.byref(size), None, 0):
        return False
    argc = int.from_bytes(data.raw[:4], "little")
    # Skip the executable path, its NUL padding, and argc command arguments.
    args = data.raw[4:size.value].partition(b"\0")[2].lstrip(b"\0").split(b"\0")
    return any(value in markers for value in args[argc:])


def _process_refs(uid, home, zdots):
    proc = subprocess.run(["/usr/sbin/lsof", "-w", "-nP", "-a", "-u", str(uid), "-F0pcfn"],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    errors = [line for line in proc.stderr.splitlines() if line.strip() and not line.startswith(b"lsof: WARNING:")]
    # lsof returns 1 for an empty selection.
    if errors or (proc.returncode and (proc.returncode != 1 or proc.stdout)):
        raise OSError("Unable to inspect same-UID open files with lsof.")
    prefixes = [os.fsencode(home)]
    if home.is_relative_to("/Users"):
        prefixes.append(b"/System/Volumes/Data" + prefixes[0])
    marker_paths = {os.fsencode(zdot / MARKER) for zdot in zdots}
    pid = file = None
    refs, marker_fds, names = set(), set(), {}
    for raw in proc.stdout.split(b"\0"):
        # Newlines separate records but can also be part of file names.
        field = raw.removeprefix(b"\n")
        if field.startswith(b"p") and field[1:].isdigit():
            pid, file = int(field[1:]), None
        elif pid and field.startswith(b"c"):
            names[pid] = os.fsdecode(field[1:])
        elif field.startswith(b"f"):
            file = field[1:]
        elif pid and field.startswith(b"n"):
            name = field[1:].removesuffix(b" (deleted)")
            if name in marker_paths and file and file[:1].isdigit():
                marker_fds.add(pid)
            if any(name == prefix or name.startswith(prefix + b"/") for prefix in prefixes):
                refs.add(pid)
    return refs, marker_fds, names


def sweep_home(home, zdots=(), *, attributable_only=False):
    """Reap marked processes and, for a full sweep, refuse unrelated occupants."""
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    uid = os.getuid()
    markers = {b"ZDOTDIR=" + os.fsencode(zdot) for zdot in zdots}
    protected = set()

    def candidates():
        table = _process_table()
        protected.update(_ancestors(table))
        identities = {}
        for pid, (_, owner) in table.items():
            if owner != uid or pid in protected:
                continue
            birth = _identity(_process_info(lib, pid), uid)
            if birth is not None:
                identities[pid] = birth
        refs, marker_fds, names = _process_refs(uid, home, zdots)
        attributable = {pid: birth for pid, birth in identities.items()
                        if pid in marker_fds or _has_marker(lib, pid, markers)}
        blockers = set() if attributable_only else {
            pid for pid in refs - attributable.keys() - {os.getpid()}
            if pid in table or _process_info(lib, pid) is not None
        }
        return attributable, blockers, names

    def describe(pids, names):
        return ", ".join(f"{pid} ({names.get(pid, 'unknown')})" for pid in sorted(pids))

    killed = set()
    checked_blockers = False
    for _ in range(3):
        active, blockers, names = candidates()
        if not active:
            if not blockers:
                return sorted(killed)
            if checked_blockers:
                raise OSError(f"Unrelated processes are using {home}: {describe(blockers, names)}.")
            # A lock contender can hold the root fd briefly before its flock fails.
            checked_blockers = True
        for pid, birth in active.items():
            if _identity(_process_info(lib, pid), uid) != birth:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                continue
            killed.add(pid)
        time.sleep(0.05)
    active, blockers, names = candidates()
    if active or blockers:
        raise OSError(f"Processes still hold {home} or its episode marker: {describe(active.keys() | blockers, names)}.")
    return sorted(killed)
