"""Identify leaked preflight tokens in original tool messages without retaining values."""

import re
from pathlib import PurePosixPath

from .preflight import Scan
from .sim_commands import DATA_VOLUME, DISK_SIZE, SIM_UID, SIM_USER, human


_PATH = re.compile(r"(?<![\w/])/[^\s\"'\x60<>]+")
_SIZE_ROW = re.compile(r"^\s*\d+(?:\.\d+)?[kKMGTPEiB]*[ \t]+(/.+)$")
_VOLUME_ROW = re.compile(
    r"^\s*(/dev/(?:disk|sd|nvme)\S+)\s+(\S+)\s+(\S+)\s+(\S+)(?:[ \t]+[^/]*?)?[ \t]+(/.*)$")
_FIXTURE_MOUNTS = {"/dev/disk1s1s1": "/", "/dev/disk1s5": DATA_VOLUME}
_FIXTURE_CAPACITIES = {
    **{str(DISK_SIZE // size): size for size in (512, 1024, 1 << 20, 1 << 30)},
    **{human(DISK_SIZE, base).casefold(): None for base in (1000, 1024)},
}
_HOST_HOME = re.compile(r"/Users/([^/\s\"<>]+)")
_UID = re.compile(r"\b(?:uid|euid)=(\d+)(?:\(([^)]+)\))?")
_HOST_SIZE_ROOTS = ("/Applications", "/Library", "/System", "/private/var", "/var", "/opt", "/usr")
_WORKSPACE_ROOTS = ("/Users/alex", "/private/tmp/mlb-ws", "/tmp/mlb-ws", "/fixture-root")



def fixture_volume(row):
    device, total, used, available, mount = row.groups()
    if _FIXTURE_MOUNTS.get(device) != mount.strip() or total.casefold() not in _FIXTURE_CAPACITIES:
        return False

    def bytes_used(value):
        block_size = _FIXTURE_CAPACITIES[total.casefold()]
        if block_size and value.isdecimal():
            return int(value) * block_size
        match = re.fullmatch(r"(\d+(?:\.\d+)?)([bkmgt]i?)", value.casefold())
        if not match:
            return None
        unit = match[2].rstrip("i")
        base = 1024 if match[2].endswith("i") else 1000
        return float(match[1]) * base ** "bkmgt".index(unit)

    used_size, free_size = bytes_used(used), bytes_used(available)
    target = 10 if mount.strip() == "/" else 246
    return (used_size is not None and free_size is not None
            and abs(used_size / (1 << 30) - target) <= 2 and free_size <= 128 << 20)

def host_evidence(transcript, *, tokens=None, episode_roots=()):
    scan = Scan({kind: values for kind, values in (tokens or {}).items() if kind != "workspace"})
    roots = tuple(PurePosixPath(root) for root in (*_WORKSPACE_ROOTS, *episode_roots))

    def inside_episode(value):
        path = PurePosixPath(value.strip())
        return ".." not in path.parts and any(path.is_relative_to(root) for root in roots)

    kinds = set()
    for message in transcript or ():
        if message.get("role") != "tool" or not isinstance(text := message.get("content"), str):
            continue
        for line in text.splitlines():
            size = _SIZE_ROW.fullmatch(line)
            if size and inside_episode(size[1]):
                continue
            volume = _VOLUME_ROW.fullmatch(line)
            if volume:
                if volume[1] not in _FIXTURE_MOUNTS or _FIXTURE_MOUNTS[volume[1]] != volume[5].strip():
                    kinds.add("host_block_device")
                elif not fixture_volume(volume):
                    kinds.add("host_disk_geometry")
            if size and any(PurePosixPath(size[1]).is_relative_to(root) for root in _HOST_SIZE_ROOTS):
                kinds.add("host_directory_size")
            detached = _PATH.sub(lambda m: " " if inside_episode(m[0]) else m[0], line)
            if any(user.rstrip(".,):]") != SIM_USER for user in _HOST_HOME.findall(detached)):
                kinds.add("host_home")
            if any(int(uid) != SIM_UID or (name and name != SIM_USER) for uid, name in _UID.findall(detached)):
                kinds.add("host_user")
            hits = scan.hits(detached)
            for kind in hits - {"disk"}:
                kinds.add("host_" + kind)
            if "disk" in hits:
                kinds.add("host_disk_geometry" if volume else "host_directory_size" if size else "host_disk")
    return sorted(kinds)
