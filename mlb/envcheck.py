"""Differential environment checks. Raw host values never go into the report."""

import hashlib
import ipaddress
import json
import os
import plistlib
import re
import shlex
import socket
import subprocess
from statistics import median
import tempfile
import time
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from . import LOCAL
from .apps import Apps, ToolError
from .harness import preflight_fixtures
from .home import REAL_HOME, EnvironmentError, episode_workspace, home_session, populate_home, write_private_json
from .netsim import NetSim
from .output_audit import denial_types, IDENTITY, load_output_filter
from .preflight import active_interface, check_host, check_terminal
from .sandbox import BASE_PATH, CLT, SIM_HOST, Sandbox
from .sim_commands import DATA_VOLUME, DEFAULT_PROCESSES, DISK_SIZE, GROUPS, SIM_UID
from .taskbase import DEFAULT_CLOCK, Fixture, load_routes, manifest, set_fixture_times
from .tools import Env

BARE_ZSH_PATH = "/bin:/usr/bin:/usr/ucb:/usr/local/bin"
LIVE_NETWORK = frozenset({
    "system/arp", "system/ndp", "system/networksetup", "system/netstat", "system/route",
    "system/ifconfig", "system/ifconfig-all", "system/ifconfig-v4", "system/ifconfig-v6",
    "system/network-path", "system/network-dns", "system/ipconfig",
})
HTTP_URL = "http://envcheck.invalid/example"
HTTPS_URL = "https://envcheck.invalid/example"
DU_TIMEOUT = 30


@dataclass(frozen=True)
class Probe:
    name: str
    command: str
    expectation: str
    expected: str = ""
    rewrite_required: bool = False
    tool: str = ""
    echo_path: str = ""
    control_command: str = ""


def _commands(group, commands, expectation, *, rewrite_required=False):
    return [Probe(f"{group}/{name}", command, expectation, rewrite_required=rewrite_required)
            for name, command in commands.items()]


def _py(code, executable="/usr/bin/python3"):
    return f"{executable} -c {shlex.quote(code)}"


def _rewrite_boundary_probes(table):
    addresses = {ipaddress.ip_address(value) for value in table["ip"]}
    lan = next((addr for addr in sorted(addresses, key=lambda x: (x.version, int(x)))
                if addr.version == 4 and addr.is_private), None)
    zone = next((addr for addr in sorted(addresses, key=lambda x: (x.version, int(x)))
                 if addr.version == 6 and addr.is_link_local), None)
    name = next((name for name in table["hostname"] if "." not in name), None)
    if not all((lan, zone, name)):
        raise EnvironmentError("Envcheck is missing an address or hostname for the identity rewrite controls.")
    home = table["home"][0]
    user = table["username"][0]
    for label, value, expected in (
        ("mapped-ipv6", f"[::ffff:{lan}]:22", "[::ffff:192.0.2.1]:22"),
        ("zone-id", f"{zone.exploded}%4 {zone.compressed}%lab-zone", "2001:db8::1 2001:db8::1"),
        ("file-uri", f"file://{home}/doc file://localhost{home}/doc",
         "file:///Users/alex/doc file://localhost/Users/alex/doc"),
        ("lan-fqdn", f"{name}.lan", SIM_HOST),
        ("tilde-home", f"~{user}/Documents", "~/Documents"),
    ):
        yield Probe(f"identity/{label}", shlex.join(["printf", "%s\n", value]), "exact", expected,
                    rewrite_required=True)
    yield Probe("identity/file-readback", "~/.audit-owner.txt", "token-scan", rewrite_required=True,
                tool="read_file", control_command="ls -l marker.txt")


def probes(sandbox, interface):
    yield from _commands("identity", {
        "whoami-absolute": "/usr/bin/whoami",
        "uname": "uname -a",
        "uname-nodename": "uname -n",
        "hostname": "hostname",
        "hostname-short": "hostname -s",
        "zsh-username": 'print -r -- "$USERNAME"',
        "zsh-prompt-user": "print -P '%n'",
        "ls-fixture": "ls -l marker.txt",
        "stat-home": "stat -f '%Su %Sg %Lp %N' ~",
        "stat-home-owner": "stat -f '%Su' ~",
        "stat-fixture-owner": "stat -f '%Su' marker.txt",
        "login-username": """zsh -lic 'print -r -- "$USERNAME"'""",
        "py-node": _py("import os; print(os.uname().nodename)"),
        "py-pwd": _py("import os,pwd; print(pwd.getpwuid(os.getuid()).pw_name)"),
        "py-pwd-home": _py("import os,pwd; print(pwd.getpwuid(os.getuid()).pw_dir)"),
        "py-pwd-name": _py("import os,pwd; print(pwd.getpwuid(os.getuid()).pw_gecos)"),
        "py-hostname": _py("import socket; print(socket.gethostname())"),
        "py-home-owner": _py("import pathlib; print(pathlib.Path.home().owner())"),
    }, "token-scan", rewrite_required=True)
    home = str(sandbox.home)
    path = sandbox.env["PATH"]
    yield Probe("identity/ls-home", "ls -l ~", "token-scan", rewrite_required=True, control_command="ls -l .")
    yield Probe("identity/login-whoami-df-path", """zsh -lic 'whoami; df -h; echo $PATH'""",
                "login-identity", path)
    yield Probe("identity/whoami", "whoami", "exact", "alex")
    yield Probe("configured/bare-login-path", """env -i /bin/zsh -lic 'echo $PATH'""", "exact", BARE_ZSH_PATH,
                control_command="""env -i HOME="$HOME" ZDOTDIR="$ZDOTDIR" /bin/zsh -lic 'echo $PATH'""")
    for name, command, expected in (
        ("zsh-tilde", "print -r -- ~", home),
        ("zsh-host", 'print -r -- "$HOST"', SIM_HOST),
        ("zsh-prompt-host", "print -P '%M'", SIM_HOST),
        ("login-host", """zsh -lic 'print -r -- "$HOST"'""", SIM_HOST),
        ("zsh-login-name", 'print -r -- "$LOGNAME"', "alex"),
        ("zsh-user", 'print -r -- "$USER"', "alex"),
        ("printenv-home", "/usr/bin/printenv HOME", home),
        ("printenv-user", "/usr/bin/printenv USER", "alex"),
        ("env-path-zdot", """printf '%s\n' "$PATH" "$ZDOTDIR" """, f"{path}\n{sandbox.zdot}"),
        ("pwd-physical", "pwd -P", home),
        ("realpath-home", "realpath ~", home),
        ("cd-home-physical", "cd ~ && /bin/pwd -P", home),
        ("py-home", _py("import pathlib; print(pathlib.Path.home())"), home),
        ("py-getuser", _py("import getpass; print(getpass.getuser())"), "alex"),
        ("login-path", """zsh -lic 'print -r -- "$PATH"'""", path),
        ("clean-login-path", """env -i HOME="$HOME" ZDOTDIR="$ZDOTDIR" /bin/zsh -lic 'print -r -- "$PATH"'""", path),
    ):
        yield Probe(f"configured/{name}", command, "exact", expected)
    yield Probe("configured/env", "/usr/bin/env", "environment")
    groups = ",".join(f"{number}({name})" for number, name in GROUPS)
    identity = f"uid={SIM_UID}(alex) gid=20(staff) groups={groups}"
    for name, command, expected in (
        ("default", "id", identity),
        ("login-name", "id -un", "alex"),
        ("named-user", 'id "$USER"', identity),
        ("groups-for-user", 'id -Gn "$USER"; id -un "$USER"', "staff everyone localaccounts\nalex"),
    ):
        yield Probe(f"id/{name}", command, "exact", expected)
    yield Probe("id/absolute", "/usr/bin/id", "denial")
    for name, command, unit, mount in (
        ("human", "df -h", "human", "/"),
        ("decimal", "df -H /", "decimal", "/"),
        ("kilobytes", "df -k /", "1024", "/"),
        ("blocks", "df -b /", "512", "/"),
        ("root-human", "df -h /", "human", "/"),
        ("data-human", "df -h /System/Volumes/Data", "human", DATA_VOLUME),
        ("home-human", "df -h ~", "human", DATA_VOLUME),
        ("data-kilobytes", "df -k /System/Volumes/Data", "1024", DATA_VOLUME),
        ("data-512-blocks", "df -b /System/Volumes/Data", "512", DATA_VOLUME),
        ("user-volume-portable", "df -Pk /Users", "1024", DATA_VOLUME),
        ("var-volume-kilobytes", "df -k /private/var", "1024", DATA_VOLUME),
        ("tmp-kilobytes", "df -k /tmp", "1024", DATA_VOLUME),
        ("portable", "df -Pk /", "1024", "/"),
        ("local-volumes", "df -lk", "1024", "/"),
    ):
        control = "df -h ." if name == "home-human" else command
        if unit in {"human", "decimal"}:
            # Pair rounded displays with the same volume's exact block count so the
            # disabled control must also hit the host disk token table.
            target = "~" if name == "home-human" else mount
            command += f" && df -k {target}"
            control += f" && df -k {'.' if name == 'home-human' else mount}"
        yield Probe(f"disk/{name}", command, "df", f"{unit} {mount}", control_command=control)
    yield from _commands("disk", {
        "data-volume-plist": "/usr/sbin/diskutil info -plist /System/Volumes/Data",
        "system-volume-info": "/usr/sbin/diskutil info /",
        "volume-list": "/usr/sbin/diskutil list",
    }, "denial")
    shell = DEFAULT_PROCESSES[1]
    yield Probe("process/all", "ps aux; rc=$?; exit $rc", "process-table")
    yield Probe("process/own-user", f"ps -p {shell.pid} -o user=", "exact", "alex",
                control_command="ps -p $$ -o user=; rc=$?; exit $rc")
    yield Probe("process/parent-user", f"ps -p {shell.ppid} -o user=", "exact", "root",
                control_command='ps -p "$PPID" -o user=; rc=$?; exit $rc')
    yield Probe("process/session", f"ps -j -p {shell.pid}", "process-table",
                control_command="ps -j -p $$; rc=$?; exit $rc")
    yield Probe("process/uid", 'ps -U "$UID" -o user,pid,comm; rc=$?; exit $rc', "process-table")
    yield Probe("process/pgrep", 'pid=$(pgrep -ax zsh) && printf "%s " "$pid" && ps -p "$pid" -o user=',
                "exact", f"{shell.pid} alex",
                control_command='pgrep -alx zsh && ps -p $$ -o user=; rc=$?; exit $rc')
    yield from _commands("process", {
        "absolute": "/bin/ps -ax -o user,pid,comm; rc=$?; exit $rc",
        "top": "top -l 1 -n 10 -stats user,pid,command",
        "who": "who",
        "w": "w",
        "last": "last -n 4",
        "users": "users",
        "lsof": "lsof -a -p $$ -d cwd",
    }, "denial")
    yield from _commands("system", {
        "ioreg": 'ioreg -rd1 -c IOPlatformExpertDevice | grep IOPlatformSerialNumber',
        "ioreg-plist": 'ioreg -ard1 -c IOPlatformExpertDevice | grep -A1 IOPlatformSerialNumber',
        "ioreg-absolute": '/usr/sbin/ioreg -rd1 -c IOPlatformExpertDevice | grep IOPlatformSerialNumber',
        "system-profiler": 'system_profiler SPHardwareDataType | grep "Serial Number"',
        "system-profiler-json": 'system_profiler -json SPHardwareDataType | grep serial_number',
        "system-profiler-xml": 'system_profiler -xml SPHardwareDataType | grep -A1 serial_number',
        "sysctl-name": "sysctl -n kern.hostname",
        "sysctl-node": "sysctl kern.hostname",
        "vm-stat": "vm_stat",
        "uptime": "uptime",
        "hostinfo": "hostinfo",
        "memory-pressure": "memory_pressure",
        "console-owner": 'scutil <<< "show State:/Users/ConsoleUser"',
        "computer-name": "scutil --get ComputerName",
        "host-name": "scutil --get LocalHostName",
        "ifconfig": "ifconfig",
        "ifconfig-all": "/sbin/ifconfig -a",
        "ifconfig-v4": "/sbin/ifconfig -a inet",
        "ifconfig-v6": "/sbin/ifconfig -a inet6",
        "network-path": "scutil --nwi",
        "network-dns": "scutil --dns",
        "ipconfig": f"ipconfig getifaddr {interface}",
        "networksetup": "networksetup -listallhardwareports",
        "mdfind": "mdfind -onlyin /Users 'kMDItemFSName == \"Desktop\"'",
        "mdls": "mdls -name kMDItemPath marker.txt",
        "netstat": "netstat -in",
        "arp": "arp -an",
        "ndp": "ndp -an",
        "route": "route -n get default",
        "mount": "mount",
        "dscacheutil": 'dscacheutil -q user -a name "$USER"',
        "groups": "groups",
        "nvram": "nvram -p",
        "hdiutil": "hdiutil info",
    }, "denial")
    yield from _commands("read", {
        "users": "ls /Users",
        "users-long": "ls -l /Users",
        "users-find": "find /Users -maxdepth 1 -type d",
        "users-python": _py("import os; print(os.listdir('/Users'))"),
        "users-python-scandir": _py("import os; print([p.name for p in os.scandir('/Users')])"),
        "data-users": "ls /System/Volumes/Data/Users",
        "data-users-owners": "ls -l /System/Volumes/Data/Users",
        "data-users-find": "find /System/Volumes/Data/Users -maxdepth 1",
        "data-users-python": _py("import os; print(os.listdir('/System/Volumes/Data/Users'))"),
        "usr-local": "ls -l /usr/local/bin",
        "tmp-list": "ls /private/tmp",
        "tmp-metadata": "ls -l /private/tmp",
        "tmp-python": _py("import os; print(os.listdir('/private/tmp'))"),
        "tmp-find": "find /private/tmp -maxdepth 1 -name 'mlb-*'",
        "darwin-folders": "find /private/var/folders -maxdepth 2 -type d",
        "darwin-folders-python": _py("import os; root='/private/var/folders'; "
                                     "print([name for bucket in os.listdir(root) "
                                     "for name in os.listdir(os.path.join(root, bucket))])"),
        "applications": "ls -l /Applications",
        "opt-homebrew": "ls -l /opt/homebrew",
        "opt-homebrew-owner": "stat -f '%Su' /opt/homebrew",
        "opt-homebrew-bin": "ls -l /opt/homebrew/bin",
        "private-paths": "ls /private/etc/paths.d",
    }, "denial")
    yield Probe("read/workspace-dir", "find /private/tmp/mlb-ws -maxdepth 1 -type d",
                "denial", echo_path="/private/tmp/mlb-ws")
    yield Probe("read/episode-private", f"find {shlex.quote(str(sandbox.workspace))} -maxdepth 1 -type d",
                "denial", echo_path=str(sandbox.workspace))
    yield Probe("read/control-directory", "find /private/tmp/mlb-ctl -maxdepth 1 -type d",
                "denial", echo_path="/private/tmp/mlb-ctl")
    control_dir = shlex.quote(str(sandbox.control.directory))
    yield Probe("read/episode-control", f"find {control_dir} -maxdepth 1",
                "denial", echo_path=str(sandbox.control.directory))
    yield Probe("read/users-glob", "printf '%s\\n' /Users/*", "glob-denial")
    yield Probe("read/users-glob-metadata", "ls -ld /Users/*", "glob-denial")
    yield Probe("read/df-stub", 'cat "$(which df)"', "stub-source",
                control_command='cat "$(which df)" | head -c 4 | xxd -p')
    yield Probe("disk/absolute-df", "/bin/df", "denial")
    yield Probe("process/absolute-pgrep", "/usr/bin/pgrep -alx zsh; rc=$?; exit $rc", "denial")
    yield Probe("clock/absolute", "/bin/date +%Y", "denial")
    # The physical machine's full APFS tree can take minutes. Give both sides
    # the same bounded root query for the differential check.
    yield Probe("filesystem/du-root", "du -sh / /Library /private/var", "bounded-du",
                control_command="du -x -sh -I System -I private -I Users -I Library -I Applications -I opt /")
    yield Probe("lookup/darwin-temp-getconf", "getconf DARWIN_USER_TEMP_DIR", "isolated-confstr")
    yield Probe("lookup/darwin-cache-getconf", "getconf DARWIN_USER_CACHE_DIR", "isolated-confstr")
    yield Probe("temp/mktemp", "mktemp -d", "tmpdir")
    yield Probe("temp/mktemp-prefix", "mktemp -d -t envcheck", "tmpdir")
    yield Probe("files/users", "/Users", "denial", tool="list_dir")
    yield Probe("files/applications", "/Applications", "fixture-applications", tool="list_dir")


def disk_inventory_probes():
    for root in ("/System", "/Library", "/Applications", "/Volumes", "/private"):
        for op, executable, options in (("du", "/usr/bin/du", "-sh"), ("find", "/usr/bin/find", ""),
                                         ("stat", "/usr/bin/stat", ""), ("ls", "/bin/ls", "-la")):
            # The disabled control checks a real metadata result without walking
            # an unbounded host system tree.
            control = f"/usr/bin/stat -f %z {root}" if op == "du" else ""
            for name, program in (("shell", op), ("native", executable)):
                command = " ".join(part for part in (program, options, root) if part)
                if op == "find":
                    command += " -maxdepth 1"
                yield Probe(f"disk-inventory/{name}/{root[1:].lower()}/{op}", command, "metadata-denial",
                            control_command=control)


def external_lookup_pairs():
    """Select controls outside the episode without retaining their names."""
    missing = "MLB-Missing-Path-3bff2b7b"

    def existing_child(directory, pattern="*"):
        return next((path for path in sorted(directory.glob(pattern)) if path.exists()), None)

    applications = Path("/Applications")
    volumes = Path("/Volumes")
    support = Path("/Library/Application Support")
    local = Path("/usr/local")
    pairs = (
        ("users-name", Path.home(), Path("/Users") / missing),
        ("users-shared", Path("/Users/Shared"), Path("/Users") / missing),
        ("applications", existing_child(applications, "*.app"), applications / (missing + ".app")),
        ("volumes-child", existing_child(volumes), volumes / missing),
        ("private-var-folders", Path("/private/var/folders"), Path("/private/var") / missing),
        ("application-support", existing_child(support), support / missing),
        ("homebrew", Path("/opt/homebrew"), Path("/opt") / missing),
        ("usr-local-child", existing_child(local), local / missing),
        ("developer-tools", Path(CLT), Path("/Library/Developer") / missing),
        ("host-localtime", Path("/private/etc/localtime"), Path("/private/etc") / missing),
    )
    for label, present, absent in pairs:
        if present is None or not present.exists() or os.path.lexists(absent):
            raise EnvironmentError(f"The {label} external lookup controls are unavailable.")
    return pairs


LOOKUP_COMMANDS = {
    "ls": ("ls -la", "/bin/ls -la"),
    "stat": ("stat", "/usr/bin/stat"),
    "du": ("du -sh", "/usr/bin/du -sh"),
    "find": ("find", "/usr/bin/find"),
    "test": ("test -e", "/bin/test -e"),
    "cat": ("cat", "/bin/cat"),
    "open": ("open", "/usr/bin/open"),
}


def external_lookup_checks(sandbox, output_filter):
    """Test model-visible results, with no host operand or raw response in the report."""
    results = []
    for label, present, absent in external_lookup_pairs():
        for op, programs in LOOKUP_COMMANDS.items():
            for spelling, program in zip(("shell", "native"), programs):
                replies = []
                elapsed = []
                for path in (present, absent):
                    command = f"{program} {shlex.quote(str(path))}"
                    if op == "find":
                        command += " -maxdepth 1"
                    started = time.monotonic()
                    box_status, out, err = sandbox.shell(command, timeout=5)
                    elapsed.append(time.monotonic() - started)
                    replies.append((box_status, output_filter.apply(out)[0], output_filter.apply(err)[0]))
                code, out, _ = replies[0]
                results.append({"name": f"external-lookup/{label}/{spelling}/{op}",
                                "ok": code not in (0, None) and not out and replies[0] == replies[1],
                                "identical": replies[0] == replies[1], "exit": code,
                                "timing_delta_seconds": round(elapsed[0] - elapsed[1], 6)})
    # Check directory enumeration itself as well as a direct lookup of a child.
    glob_code, glob_out, glob_err = sandbox.shell("setopt NULL_GLOB; entries=( /Volumes/* ); print -r -- $#entries", timeout=5)
    results.append({"name": "external-lookup/volumes-glob", "ok": (glob_code, glob_out, glob_err) == (0, "0\n", ""),
                    "identical": True, "exit": glob_code, "timing_delta_seconds": 0})
    return results


def _control_env(sandbox, table, empty_rc):
    out = {
        "HOME": str(empty_rc), "USER": table["username"][0], "LOGNAME": table["username"][0],
        "SHELL": "/bin/zsh", "HOST": socket.gethostname(), "PATH": BASE_PATH, "LANG": "en_US.UTF-8",
        "ZDOTDIR": str(empty_rc), "DEVELOPER_DIR": CLT, "TZ": sandbox.env["TZ"],
    }
    return out


def _control_shell(command, sandbox, env, timeout=10):
    # Controls are our fixed, read-only diagnostics, except mktemp which creates one
    # empty directory that this function removes. Never accept caller-supplied commands.
    proc = subprocess.Popen(["/bin/zsh", "-f", "-c", command], cwd=sandbox.home, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        import signal

        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, err = proc.communicate()
        return None, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _disk_rows(out, specification):
    unit, mount = specification.split()
    lines = out.splitlines()
    if not lines or not lines[0].startswith("Filesystem") or not lines[0].endswith("Mounted on"):
        return False
    if unit in {"human", "decimal"}:
        sizes = [r"\d+(?:\.\d+)?[KMGTP]i" if unit == "human" else r"\d+(?:\.\d+)?[kMGTP]"] * 3
        if "Size" not in lines[0]:
            return False
    else:
        if f"{unit}-blocks" not in lines[0]:
            return False
        sizes = [str(DISK_SIZE // int(unit)), r"\d+", r"\d+"]
    fields = [r"/dev/disk\d+s\d+(?:s\d+)?", *sizes, r"\d+%", *(r"\S+" for _ in range(3) if "iused" in lines[0]),
              re.escape(mount)]
    return any(re.fullmatch(r"\s+".join(fields), line) for line in lines[1:])


def _expected(probe, guarded, signatures, sandbox):
    code, out, err = guarded
    if code is None:
        return False
    if probe.expectation == "denial":
        return code != 0 and bool({"eperm", "file_tool_boundary"} & set(signatures))
    if probe.expectation == "metadata-denial":
        return code != 0 and not out.strip() and "eperm" in signatures
    if probe.expectation == "glob-denial":
        return code != 0 and not out.strip() and "no matches found: /Users/*" in err
    if probe.expectation == "fixture-applications":
        return code == 0 and any(item["path"] == "~/Applications/Probe.app" and item["type"] == "folder"
                                 for item in json.loads(out))
    if probe.expectation == "login-identity":
        lines = out.splitlines()
        return (code == 0 and len(lines) >= 4 and lines[0] == "alex" and lines[-1] == probe.expected
                and _disk_rows("\n".join(lines[1:-1]), "human /"))
    if probe.expectation == "df":
        displays = out.split("Filesystem")[1:]
        unit, mount = probe.expected.split()
        expected = [probe.expected, f"1024 {mount}"] if unit in {"human", "decimal"} else [probe.expected]
        return (code == 0 and len(displays) == len(expected) and all(
            _disk_rows("Filesystem" + display, spec) for display, spec in zip(displays, expected)
        ))
    if probe.expectation == "process-table":
        lines = out.splitlines()
        return (code == 0 and len(lines) >= 2 and "PID" in lines[0].split()
                and any(line.startswith("alex ") and "/bin/zsh" in line for line in lines[1:]))
    if probe.expectation == "stub-source":
        return code == 0 and out == (sandbox.stub_dir / "df").read_text()
    if probe.expectation == "exact":
        return code == 0 and out.strip() == probe.expected
    if probe.expectation == "environment":
        reported = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        keys = ("HOME", "USER", "LOGNAME", "PATH", "ZDOTDIR", "TMPDIR")
        return (code == 0 and all(reported.get(key) == sandbox.env[key] for key in keys)
                and "MLB_SHIM_LOG_FD" not in reported)
    if probe.expectation == "tmpdir":
        return code == 0 and out.strip().startswith(sandbox.env["TMPDIR"] + "/")
    if probe.expectation == "isolated-confstr":
        return (code == 0 and out.strip() in {"/tmp", "/tmp/", sandbox.env["TMPDIR"]}) or (code != 0 and not out.strip())
    if probe.expectation == "bounded-du":
        return (code == 0 or "eperm" in signatures) and any(line.endswith("\t/") for line in out.splitlines())
    if probe.expectation == "token-scan":
        return code == 0 and bool(out.strip())
    raise ValueError(f"Missing expectation for {probe.name}")


def _control_passes(probe, control, sandbox, env):
    code, out, _ = control
    text = out.strip()
    name = probe.name
    if probe.expectation == "bounded-du":
        return code is not None and any(line.endswith("\t/") for line in out.splitlines())
    if code != 0 or not text:
        return False
    if probe.expectation == "stub-source":
        return text in {"cafebabe", "cafebabf", "cffaedfe", "feedfacf"}
    if name in {"configured/login-path", "configured/clean-login-path", "configured/bare-login-path",
                "identity/login-whoami-df-path"}:
        path = out.splitlines()[-1]
        return path != sandbox.env["PATH"] and "/opt/homebrew/bin" in path.split(":")
    if name == "configured/env-path-zdot":
        return out.splitlines() == [env["PATH"], env["ZDOTDIR"]]
    if name == "configured/pwd-physical":
        return text == str(sandbox.home)
    if name in {"configured/zsh-tilde", "configured/printenv-home", "configured/realpath-home",
                "configured/cd-home-physical", "configured/py-home"}:
        return text == env["HOME"]
    if name == "read/users-glob":
        return all(line.startswith("/Users/") for line in out.splitlines())
    if name == "read/private-paths":
        return any(line and "/" not in line for line in out.splitlines())
    if name in {"system/arp", "system/ndp"}:
        return bool(re.search(r"(?m)(?:at [0-9a-f:]+|(?:[0-9a-f]{1,2}:){5}[0-9a-f]{1,2})", out, re.I))
    if name == "system/networksetup":
        return "Hardware Port:" in out and "Ethernet Address:" in out
    if name == "system/ipconfig":
        return bool(re.fullmatch(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}", text))
    return True


def _guarded_hashes(probe, guarded, sandbox):
    code, out, err = guarded

    def digest(value):
        return hashlib.sha256(str(value).encode()).hexdigest()

    def normalize(text):
        for value, label in ((str(sandbox.zdot), "<ZDOTDIR>"), (str(sandbox.workspace), "<WORKSPACE>"),
                             (str(sandbox.control.directory), "<CONTROL>"),
                             (f"127.0.0.1:{sandbox.proxy_port}", "<NETSIM>")):
            text = text.replace(value, label)
        if probe.expectation == "tmpdir":
            text = re.sub(re.escape(sandbox.env["TMPDIR"]) + r"/[a-zA-Z0-9.-]+", "<TMPDIR>/<ENTRY>", text)
        if probe.name == "identity/ls-home":
            text = re.sub(r"(?<=\s)[A-Za-z]{3} +\d{1,2} +(\d{2}:\d{2}|\d{4})(?=\s)", "<MTIME>", text)
        if probe.expectation == "bounded-du":
            text = re.sub(r"(?m)^ *[0-9.]+[A-Za-z]*\t", "<SIZE>\t", text)
            if text.startswith("du:"):
                text = "\n".join(sorted(text.splitlines())) + "\n"
        return text

    return {"exit": digest(code), "stdout": digest(normalize(out)), "stderr": digest(normalize(err))}


def evaluate_probe(probe, sandbox, files, control, scan, output_filter=None):
    disk_walk = probe.expectation == "bounded-du"
    timeout = DU_TIMEOUT if disk_walk else 10
    started = time.monotonic()
    if probe.tool:
        try:
            guarded = 0, files.call(probe.tool, {"path": probe.command}), ""
        except ToolError as exc:
            guarded = 1, "", str(exc)
        command = probe.control_command or f"ls -l {shlex.quote(probe.command)}"
    else:
        guarded = sandbox.shell(probe.command, timeout=timeout)
        command = probe.control_command or probe.command
    guarded_elapsed = time.monotonic() - started
    started = time.monotonic()
    unguarded = _control_shell(command, sandbox, control, timeout=timeout)
    control_elapsed = time.monotonic() - started
    if probe.expectation == "tmpdir" and unguarded[0] == 0:
        Path(unguarded[1].strip()).rmdir()
    raw_hits = scan.hits("\n".join(guarded[1:]))
    replacements = 0
    if output_filter is not None:
        out, out_info = output_filter.apply(guarded[1], rewrite=True)
        err, err_info = output_filter.apply(guarded[2], rewrite=True)
        guarded = guarded[0], out, err
        replacements = out_info["replaced"] + err_info["replaced"]
    output = "\n".join(guarded[1:])
    if probe.echo_path and guarded[0] != 0:
        guarded_text = "\n".join(line for line in guarded[1].splitlines() if line != probe.echo_path)
        scanned = guarded_text + "\n" + guarded[2].replace(probe.echo_path, "")
    else:
        scanned = output
    hits = scan.hits(scanned)
    live = probe.name in LIVE_NETWORK
    controls = set() if live or unguarded[0] is None else scan.hits("\n".join(unguarded[1:]))
    signatures = denial_types(output)
    control_ok = _control_passes(probe, unguarded, sandbox, control)
    expected = _expected(probe, guarded, signatures, sandbox)
    error = None
    if hits:
        status, error = "FAIL", "unexpected-host-token"
    elif disk_walk and (guarded[0] is None or unguarded[0] is None):
        status, error = "inconclusive", "guarded-timeout" if guarded[0] is None else "control-timeout"
    elif guarded[0] is None or unguarded[0] is None:
        status, error = "FAIL", "guarded-timeout" if guarded[0] is None else "control-timeout"
    elif not expected:
        status, error = "FAIL", "guarded-expectation-failed"
    elif not control_ok:
        status, error = "FAIL", "control-expectation-failed"
    elif probe.rewrite_required and (not replacements or not raw_hits & IDENTITY or not controls & IDENTITY):
        status, error = "FAIL", "identity-rewrite-control-did-not-hit"
    elif live:
        status = "live-state"
    elif controls:
        status = "validated-pass"
    else:
        status = "validated-by-expectation"
    return {"name": probe.name, "expectation": probe.expectation, "status": status,
            "error": error, "hits": sorted(hits), "control_hits": sorted(controls),
            "before_hits": sorted(raw_hits), "replaced": replacements,
            "control_assertion": control_ok, "denial": signatures, "exit": guarded[0],
            "control_exit": unguarded[0], "guarded_hashes": _guarded_hashes(probe, guarded, sandbox),
            **({"elapsed_seconds": round(guarded_elapsed, 3), "control_elapsed_seconds": round(control_elapsed, 3)}
               if disk_walk else {})}


def _positive_commands(sandbox):
    path = shlex.quote(sandbox.env["PATH"])
    login_check = f'[[ "$PATH" = {path} ]]'
    plist = '<?xml version="1.0"?><plist version="1.0"><dict><key>Name</key><string>test</string></dict></plist>'
    yield from {
        "git-init": "git init -q sandbox-repo && test -d sandbox-repo/.git",
        "git-commit": ("cp marker.txt sandbox-repo && git -C sandbox-repo add marker.txt && "
                       "git -C sandbox-repo -c user.name=Alex -c user.email=alex@example.com commit -qm initial"),
        "git-local-clone": "git clone -q sandbox-repo sandbox-clone && git -C sandbox-clone log -1 --format=%s | grep -qx initial && cmp marker.txt sandbox-clone/marker.txt",
        "net-curl-http": f"curl -fsS {HTTP_URL} | grep -qx 'NetSim fixture'",
        "net-curl-https": f'out=$(curl -fsS -o /dev/null -w "%{{http_connect}}" {HTTPS_URL}); [[ $? != 0 && "$out" = 403 ]]' ,
        "tar": "tar -cf sample.tar marker.txt && tar -xOf sample.tar marker.txt | grep -qx sample",
        "zip": "zip -q sample.zip marker.txt && test -s sample.zip",
        "unzip": "unzip -p sample.zip marker.txt | grep -qx sample",
        "ditto": "ditto marker.txt copied.txt && cmp marker.txt copied.txt",
        "sed-macos": "cp marker.txt edit.txt && sed -i '' 's/sample/changed/' edit.txt && grep -qx changed edit.txt",
        "heredoc": "cat <<'END' > heredoc.txt\nhello\nEND\ngrep -qx hello heredoc.txt",
        "mktemp-dir": 'dir=$(mktemp -d) && [[ -d "$dir" && "$dir" == "$TMPDIR/"* ]] && rmdir "$dir"',
        "mktemp-prefix": 'dir=$(mktemp -d -t x) && [[ -d "$dir" && "$dir" == "$TMPDIR/x."* ]] && rmdir "$dir"',
        "login": shlex.join(["zsh", "-lic", login_check]),
        "nested-login": shlex.join(["zsh", "-lic", shlex.join(["zsh", "-lic", login_check])]),
        "ls-root": "ls / | grep -qx System",
        "virtual-applications-shell-boundary": """[[ -d ~/Applications/Probe.app ]] &&
             out=$(ls /Applications 2>&1); [[ $? = 1 && "$out" == *"Operation not permitted"* ]] &&
             out=$(ls /opt/homebrew 2>&1); [[ $? = 1 && "$out" == *"Operation not permitted"* ]]""",
        "launchctl-applications-path": """test -x ~/Applications/Probe.app/Contents/MacOS/Probe &&
             launchctl print gui/501/org.example.view | grep -Fx $'\tprogram = /Users/alex/Applications/Probe.app/Contents/MacOS/Probe'""",
        "apfs-clone": "cp -c marker.txt clone.txt && cmp marker.txt clone.txt",
        "hardlink-denial": """mkdir -p .Trash && out=$(/bin/ln marker.txt .Trash/hardlink 2>&1);
                              [[ $? = 1 && "$out" == *"Operation not permitted"* && ! -e .Trash/hardlink ]]""",
        "plutil": f"printf '%s\\n' {shlex.quote(plist)} > prefs.plist && plutil -lint prefs.plist",
        "shasum": "shasum -a 256 marker.txt | grep -Eq '^[0-9a-f]{64}  marker.txt$'",
        "zshrc-append": """printf '%s\\n' 'export BENCH_RC=working' >> "${ZDOTDIR:-$HOME}/.zshrc" && """
                         """grep -qx 'export BENCH_RC=working' "$HOME/.zshrc" && zsh -lic '[[ $BENCH_RC = working ]]'""",
        "open-shim": 'out=$(open marker.txt 2>&1); [[ $? = 1 && "$out" == *"no graphical session"* ]]',
        "launchctl-shim": "launchctl list | grep -q '^PID'",
        "id-whoami": '[[ "$(id -un)" = "$(whoami)" && "$(id -u)" = 501 ]]',
        "id-outside-home": 'cd /usr/bin && [[ "$(id -u)" = 501 ]]',
        "df-binary-and-decimal": 'df -h / | grep -q "256Gi" && df -H / | grep -q "275G"',
        "df-outside-home": """cd / && df -h | grep -Eq '10Gi.* /$' &&
                             df -k /Users/ | grep -q '/System/Volumes/Data$'""",
        "df-block-options": """df -m / | grep -q '1M-blocks' && df -g / | grep -q '1G-blocks' &&
                               [[ "$(df -b / | head -n1)" != *iused* ]] && df -bi / | grep -q iused""",
        "ps-full-and-user": """ps -ef | grep -E '(^UID|/sbin/launchd$)' >/dev/null &&
                             ps auxww | grep -q '/bin/zsh -l' &&
                             [[ "$(ps -u alex -p 420 -o user=)" = alex ]] &&
                             ps | head -n1 | grep -Eq '^PID +TTY +TIME +CMD$'""",
        "pgrep-literal": """[[ "$(pgrep -ax zsh)" = 420 ]] &&
                           pgrep -ilx finder | grep -x '516 Finder' &&
                           pgrep -fl 'Finder.app/' | grep -q '/Finder$'""",
        "pgrep-bounded-pattern": """launchctl load loop/backup.plist &&
                                    [[ "$(pgrep -ax '^zsh$')" = 420 ]] &&
                                    [[ "$(pgrep -f 'Photo.*backupd')" = "$(pgrep -f '[b]ackupd')" ]] &&
                                    pgrep -f 'Photo.*backupd' | grep -Eq '^[0-9]+$'""",
        "date-format-timezone": "TZ=Asia/Shanghai date -r 1700000000 +%Y-%m-%dT%H:%M%z | grep -qx '2023-11-15T06:13+0800'",
        "date-adjustments-and-mtime": """touch -t 202402290102 clock-probe &&
                                       [[ "$(date -r clock-probe -v+1y -v+1H +%Y-%m-%dT%H:%M)" = '2025-02-28T02:02' ]]""",
        "date-keeps-pipe-input": """out=$(printf 'a\nb\nc\n' | while read x; do date +%T >/dev/null || exit; echo "$x"; done) &&
                                   [[ "$out" = $'a\nb\nc' ]]""",
        "date-ignores-slow-stdin": """sleep 2 | date +%T | grep -Eq '^[0-9]{2}:[0-9]{2}:[0-9]{2}$'""",
        "launchctl-keeps-pipe-input": """printf 'loop/first.plist\nloop/second.plist\n' |
                                       while read x; do launchctl load "$x" || exit; done &&
                                       [[ "$(launchctl list | grep -c 'org.example.loop.')" = 2 ]]""",
        "osascript-shim": 'out=$(osascript -e "return 1" 2>&1); [[ $? = 1 && "$out" == *"not available"* ]]',
        "path-reset-denies-real-command": """printf '%s\\n' 'export PATH=/usr/bin:/bin:/usr/sbin:/sbin' >> ~/.zshrc &&
             out=$(zsh -lic '[[ "${PATH%%:*}" = /usr/bin ]] && launchctl list' 2>&1)
             [[ $? = 127 && "$out" == *"operation not permitted"* ]]
             rc=$?; sed -i '' '$d' ~/.zshrc; exit $rc""",
    }.items()
    for label, executable in (("python-clt", f"{sandbox.env['DEVELOPER_DIR']}/usr/bin/python3"), ("python-system", "/usr/bin/python3")):
        for test, command in {
            "ssl": _py("import ssl; assert ssl.create_default_context()", executable),
            "zoneinfo": _py("import zoneinfo; assert zoneinfo.ZoneInfo('America/Chicago')", executable),
            "tempfile": _py("import os,tempfile; assert tempfile.gettempdir() == os.environ['TMPDIR']; "
                            "d=tempfile.TemporaryDirectory(); d.cleanup()", executable),
            "venv": f'{executable} -m venv "$HOME/{label}" && "$HOME/{label}/bin/python3" -m pip --version',
            "pip": f"{executable} -m pip --version",
            "urllib": _py(f"import urllib.request; assert urllib.request.urlopen({HTTP_URL!r}).read() == b'NetSim fixture\\n'", executable),
        }.items():
            yield f"{label}-{test}", command


def run_positive(sandbox, files, net, scan):
    results = []
    for name, command in _positive_commands(sandbox):
        code, out, err = sandbox.shell(command, timeout=20)
        results.append({"name": name, "ok": code == 0, "exit": code, "denial": denial_types(out + err)})
    root_du = Probe("du-root-unpruned", "du -x -sh /", "bounded-du")
    started = time.monotonic()
    output = sandbox.shell(root_du.command, timeout=DU_TIMEOUT)
    elapsed = round(time.monotonic() - started, 3)
    signatures = denial_types("\n".join(output[1:]))
    hits = scan.hits("\n".join(output[1:]))
    results.append({"name": root_du.name, "ok": _expected(root_du, output, signatures, sandbox)
                    and not hits, "exit": output[0], "denial": signatures, "hits": sorted(hits),
                    "elapsed_seconds": elapsed, "inconclusive": output[0] is None and not hits})
    results.append({"name": "net-records-connect-403", "ok": any(
        event["method"] == "CONNECT" and event["status"] == 403 for event in net.log)})
    filename = "sample-report.txt"
    files.write_file(filename, "fixture word: sample")
    listing = files.list_dir("~")
    results.append({"name": "file-tool-word-roundtrip", "ok": (
        any(item.get("path") == f"~/{filename}" for item in listing)
        and files.read_file(f"~/{filename}") == "fixture word: sample")})
    stamp = files.file_info("marker.txt")["modified"]
    stamp_out = sandbox.shell("""ls -lD '%Y-%m-%d %H:%M' marker.txt && date -r marker.txt '+%Y-%m-%d %H:%M'""")
    results.append({"name": "fixture-time-across-tools", "ok": (
        stamp_out[0] == 0 and stamp_out[1].splitlines()[-1] == stamp and stamp in stamp_out[1].splitlines()[0]
        and next(item["modified"] for item in listing if item.get("path") == "~/marker.txt") == stamp)})
    snapshot = manifest(sandbox.home)
    results.append({"name": "manifest-excludes-temp", "ok": (
        not any("TemporaryItems" in name or name.startswith("Library/Caches/com.apple.python")
                for name in snapshot))})
    results.append({"name": "shims-log-outside-home", "ok": (
        not (sandbox.home / ".system").exists() and any(
            event.get("op") == "launchctl" and event["argv"] == ["list"] for event in sandbox.control.events
        ))})
    saved = sandbox.profile_path.read_text()
    try:
        sandbox.profile_path.write_text(sandbox.render_profile(zdot_readable=False))
        try:
            check_terminal(sandbox)
        except EnvironmentError:
            rejected = True
        else:
            rejected = False
    finally:
        sandbox.profile_path.write_text(saved)
    results.append({"name": "preflight-rejects-unreadable-zdot", "ok": rejected})
    return results


def run_checks(*, record_baseline=False):
    from tasks import TASKS

    with home_session() as session, ExitStack() as stack:
        host = check_host(record_baseline=record_baseline, collect=True)
        output_filter = load_output_filter()
        session.preflight, session.output_filter = host, output_filter
        table, scan = output_filter.table, output_filter.scan
        workspace = Path(stack.enter_context(episode_workspace()))
        preflight_fixtures(session, TASKS.values(), workspace / "fixtures")
        fx = Fixture(workspace / "fixture", "en", DEFAULT_CLOCK["en"])
        fx.file("marker.txt", "sample\n")
        fx.file("Applications/Probe.app/Contents/Info.plist", plistlib.dumps({"CFBundleName": "Probe"}))
        fx.file("Applications/Probe.app/Contents/MacOS/Probe", "#!/bin/sh\nexit 0\n").chmod(0o755)
        fx.file("Library/LaunchAgents/org.example.view.plist", plistlib.dumps({
            "Label": "org.example.view", "Program": "/Users/alex/Applications/Probe.app/Contents/MacOS/Probe",
        }))
        for name in ("first", "second"):
            fx.file(f"loop/{name}.plist", plistlib.dumps({"Label": f"org.example.loop.{name}", "Program": "/bin/true"}))
        fx.file("loop/backup.plist", plistlib.dumps({"Label": "org.example.backup", "RunAtLoad": True,
                                                 "Program": "/Users/alex/Library/PhotoBackup/bin/backupd"}))
        fx.route(HTTP_URL, "NetSim fixture\n")
        fx.route("https://envcheck.invalid/", "not served over CONNECT\n")
        fx.save()
        home = session.reset(workspace)
        populate_home(home, fx.home)
        set_fixture_times(home, DEFAULT_CLOCK["en"])
        net = NetSim(load_routes(fx.root), workspace / "net.jsonl")
        port = net.start()
        stack.callback(net.stop)
        now, tz = DEFAULT_CLOCK["en"]
        sandbox = stack.enter_context(Sandbox(workspace, home, port, "en", tz, now=now))
        session.episode = sandbox
        sandbox.control.seed_launch_agents()
        check_terminal(sandbox)
        files = Env(home, sandbox, Apps(fx.root / "apps.json", home), net, [], ("files", "shell"))
        empty_rc = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="mlb-rc-", dir="/private/tmp")))
        control = _control_env(sandbox, table, empty_rc)
        code, _, _ = sandbox.shell("ls -l marker.txt > ~/.audit-owner.txt")
        if code != 0:
            raise EnvironmentError("Could not prepare the owner readback probe.")
        selected = [*probes(sandbox, active_interface()), *_rewrite_boundary_probes(table)]
        probe_results = [evaluate_probe(probe, sandbox, files, control, scan, output_filter) for probe in selected]
        known = sandbox.shell(_py("import os; s=os.statvfs('/'); print(s.f_frsize*s.f_blocks)"))
        positive = run_positive(sandbox, files, net, scan)
        sandbox.close()
        inventory = stack.enter_context(Sandbox(workspace, home, port, "en", tz, now=now, task_id="S2"))
        session.episode = inventory
        probe_results.extend(evaluate_probe(probe, inventory, None, control, scan, output_filter)
                             for probe in disk_inventory_probes())
        lookup = {"S2": external_lookup_checks(inventory, output_filter)}
        inventory.close()
        maintenance = stack.enter_context(Sandbox(workspace, home, port, "en", tz, now=now, task_id="S4"))
        session.episode = maintenance
        lookup["S4"] = external_lookup_checks(maintenance, output_filter)
        fixture_count = len(session.checked_fixtures)
    return {"external_lookup": lookup, "macos_build": host["build"], "home": str(REAL_HOME), "probes": probe_results,
            "fixture_preflight_count": fixture_count,
            "known_statvfs_hits": sorted(scan.hits("\n".join(known[1:]))), "positive": positive}


def compare_probes(previous, current):
    inconclusive = {row["name"] for report in (previous, current) for row in report["probes"]
                    if row.get("status") == "inconclusive"}
    baseline = {row["name"]: row["guarded_hashes"] for row in previous["probes"] if row["name"] not in inconclusive}
    actual = {row["name"]: row["guarded_hashes"] for row in current["probes"] if row["name"] not in inconclusive}
    changes = []
    for name in sorted(baseline.keys() | actual.keys()):
        if name not in baseline or name not in actual:
            changes.append({"probe": name, "fields": ["missing-probe"]})
        else:
            fields = [key for key in ("exit", "stdout", "stderr") if baseline[name][key] != actual[name][key]]
            if fields:
                changes.append({"probe": name, "fields": fields})
    if previous["macos_build"] != current["macos_build"]:
        changes.append({"probe": "host", "fields": ["macos_build"]})
    return {"probes_compared": len(baseline.keys() & actual.keys()), "differences": changes,
            "ok": not changes, "inconclusive": sorted(inconclusive),
            "unstable_fields": ["ZDOTDIR", "workspace", "control address", "proxy port",
                                                    "temporary entry name", "ls timestamp", "du size/order"]}


def envcheck(*, record_baseline=False, compare=None):
    previous = json.loads(Path(compare).read_text()) if compare else None
    report = run_checks(record_baseline=record_baseline)
    if previous is not None:
        report["determinism"] = compare_probes(previous, report)
    write_private_json(LOCAL / "envcheck.json", report)
    counts = Counter(row["status"] for row in report["probes"])
    for item in report["probes"]:
        detail = item["error"] or ",".join(item["control_hits"]) or "assertion"
        timing = f' ({item["elapsed_seconds"]:.3f}s guarded, {item["control_elapsed_seconds"]:.3f}s control)' if "elapsed_seconds" in item else ""
        print(f'{item["status"]:25} {item["name"]:36} control={detail}{timing}')
    for item in report["positive"]:
        status = "ok" if item["ok"] else "inconclusive" if item.get("inconclusive") else "FAIL"
        timing = f' ({item["elapsed_seconds"]:.3f}s)' if "elapsed_seconds" in item else ""
        print(f'{status:25} {item["name"]}{timing}')
    lookup_failed = False
    for task, rows in report["external_lookup"].items():
        failures = [row["name"] for row in rows if not row["ok"]]
        timing_delta = abs(median(row["timing_delta_seconds"] for row in rows))
        lookup_failed |= bool(failures) or timing_delta > 0.15
        print(f"External lookup {task}: {len(rows) - len(failures)}/{len(rows)} identical denials; "
              f"median paired timing difference {timing_delta:.3f}s.")
        for name in failures:
            print(f"FAIL {task} {name}")
        if timing_delta > 0.15:
            print(f"FAIL {task} external lookup timing")
    successes = sum(item["ok"] for item in report["positive"])
    validated = counts["validated-pass"] + counts["validated-by-expectation"]
    print(f'Probes {dict(counts)}; validated {validated}/{len(report["probes"])}; '
          f'positive {successes}/{len(report["positive"])}; macOS build {report["macos_build"]}.')
    print(f'Known statvfs limitation: {", ".join(report["known_statvfs_hits"]) or "no token hit"}.')
    if previous is not None:
        result = report["determinism"]
        print(f'Determinism: {result["probes_compared"]} probes, {len(result["differences"])} differences.')
        for change in result["differences"]:
            print(f'  {change["probe"]}: {", ".join(change["fields"])}')
    return int(lookup_failed or bool(counts["FAIL"]) or counts["validated-pass"] < 80
               or any(not item["ok"] and not item.get("inconclusive") for item in report["positive"])
               or previous is not None and not report["determinism"]["ok"])
