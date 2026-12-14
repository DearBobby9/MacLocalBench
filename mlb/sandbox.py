"""Seatbelt policy and shell environments for benchmark episodes."""

import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

from .application_attempts import DELETE, application_mutations
from .control import CONTROL_ROOT, OBSERVE_SCRIPT, Control
from .home import TEMP_ITEMS, EnvironmentError, HomeInspectionError
from .homefs import ensure_dirs, sanitize_links
from .processes import MARKER, ZDOT_ROOT, assert_private_directory, sweep_home
from .runtime_tools import install_toolchain, toolchain_path
from .sim_commands import COMMANDS
from .archive_evidence import ARCHIVE_COMMANDS, FILE_COMMANDS
from .shell_evidence import READ_COMMANDS, split_python_args

BASE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
CLT = "/Library/Developer/CommandLineTools"
CLT_BIN = f"{CLT}/usr/bin"
STUB_ROOT = Path("/private/tmp/mlb-stub")
OUTPUT_LIMIT = 8000
SIM_HOST = "alex-mac.local"

# Deny every location on the system PATH, including absolute calls that bypass the shims.
DENIED = """
df ps pgrep top vm_stat memory_pressure sysctl system_profiler ifconfig ipconfig
networksetup scutil uptime w who last users hostinfo mdfind mdls lsof ioreg diskutil
tmutil launchctl open osascript defaults id security killall pkill kill pbcopy pbpaste
screencapture shortcuts automator sudo shutdown reboot halt pmset systemsetup tccutil
softwareupdate mdutil sfltool profiles dscl sysadminctl caffeinate
netstat arp ndp route mount dscacheutil groups nvram hdiutil date
""".split()

READ_TREES = ("/usr", "/bin", "/sbin", "/dev/fd")
NO_READ_TREES = ("/usr/local", "/System/Volumes", "/private/etc/paths.d")
HOST_METADATA_TREES = ("/System", "/Library", "/Applications", "/Volumes", "/private")
RUNTIME_FILES = ("/System/Library/CoreServices/SystemVersion.plist",)
RUNTIME_TREES = ("/private/var/db/timezone", "/System/Library/Perl")
OPTIONAL_RUNTIME_PATHS = ("/etc/ssl/openssl.cnf", "/private/etc/ssl/openssl.cnf", "/private/etc/localtime",
                          "/etc/localtime", "/private/var/select/sh", "/var/select/sh",
                          "/private/etc/ssl/cert.pem", "/etc/ssl/cert.pem")
DEVICE_FILES = ("/dev/null", "/dev/tty", "/dev/zero", "/dev/random", "/dev/urandom")
DISK_STUB_SOURCE = Path(__file__).with_name("s2_stub.swift")
MACH_SERVICES = ("com.apple.system.opendirectoryd.libinfo", "com.apple.notification_center", "com.apple.logger")

def _filters(kind, values):
    return " ".join(f"({kind} {json.dumps(str(value))})" for value in values)


DENIED_PATHS = tuple(Path(directory) / name
                     for directory in (*BASE_PATH.split(":"), CLT_BIN) for name in DENIED) + (Path("/usr/libexec/path_helper"),)
EXEC_DENIAL = re.compile(r"(?im)^zsh:\d+: operation not permitted: (.+)$")
SYSTEM_PATH_BOUNDARY = re.compile(r"""(?<![\w/])/(?:Applications|opt/homebrew)(?=[/:'"\s]|$)""")
APPLICATION_DENIAL = re.compile(r"""(?<![\w/])(/Applications(?:/[^\r\n]*?)?)(?=['"]?:\s*(?:Operation not permitted|Permission denied)|['"]?$)""", re.I)


# The shell already knows the argument it passed. Avoid returning a different
# diagnostic string merely because it changed the name of a blocked path.
_EXTERNAL_DIAGNOSTIC = re.compile(
    r"(?m)^(?:[^:\n]+:\s+)(?P<target>/[^\n]+?):\s+(?:(?:stat|fts_open):\s+)?"
    r"(?:Operation not permitted|Permission denied|No such file or directory)[ \t]*$"
)


def canonical_path_denials(text, home):
    def replace(match):
        target = Path(os.path.normpath(match["target"]))
        return match[0] if target.is_relative_to(home) else "External path: Operation not permitted"

    return _EXTERNAL_DIAGNOSTIC.sub(replace, text)


_PYTHON_EVIDENCE_BOOTSTRAP = """\
import os, runpy, sys

hook, *argv = sys.argv[1:]
sys.path.insert(0, os.path.dirname(hook))
runpy.run_path(hook)
sys.path.pop(0)
sys.argv[:] = argv or [""]
if not argv or argv[0] == "-":
    exec(compile(sys.stdin.buffer.read(), "<stdin>", "exec"), sys.modules["__main__"].__dict__)
elif argv[0] == "-c":
    sys.argv[:] = ["-c", *argv[2:]]
    exec(compile(argv[1], "<string>", "exec"), sys.modules["__main__"].__dict__)
elif argv[0] == "-m":
    if not getattr(sys.flags, "safe_path", sys.flags.isolated):
        sys.path.insert(0, os.getcwd())
    sys.argv[:] = argv[1:]
    if argv[1] == "zipfile":
        from importlib.machinery import PathFinder
        import zipfile

        spec = PathFinder.find_spec("zipfile", sys.path)
        if spec is not None and spec.origin == zipfile.__file__:
            # Re-executing this module as __main__ would replace the observed ZipFile.
            sys.argv[0] = zipfile.__file__
            zipfile.main()
        else:
            runpy.run_module(argv[1], run_name="__main__", alter_sys=True)
    else:
        runpy.run_module(argv[1], run_name="__main__", alter_sys=True)
else:
    if not getattr(sys.flags, "safe_path", sys.flags.isolated):
        sys.path.insert(0, os.path.dirname(os.path.abspath(argv[0])))
    runpy.run_path(argv[0], run_name="__main__")
"""


def evidence_python_args(args, hook):
    """Keep Python interpreter flags while installing evidence at the exec boundary."""
    prefix, target = split_python_args(args)
    if set(prefix) & {"-V", "--version", "-h", "--help", "--help-env", "--help-xoptions", "--help-all"}:
        return args
    return [*prefix, "-c", _PYTHON_EVIDENCE_BOOTSTRAP, str(hook), *target]


def profile(home, zdot, proxy_port, *, stub_dir=None, verifier_dir=None, control_socket=None, zdot_readable=True, disk_inventory=False):
    readable = [*READ_TREES, home, stub_dir or _stub_path()]
    if verifier_dir is not None:
        readable.append(verifier_dir)
    if zdot_readable:
        readable.append(zdot)
    denied = _filters("literal", DENIED_PATHS)
    metadata_denied = ("/",) if disk_inventory else ("/Users", *HOST_METADATA_TREES)
    user_directory = () if disk_inventory else ("/Users",)
    runtime_metadata = ""
    runtime_data = _filters("literal", DEVICE_FILES)
    directory_boundary = ""
    canonical_roots = (home,)
    runtime_roots = tuple(READ_TREES)
    if disk_inventory:
        platform_paths = _filters("subpath", (*READ_TREES, "/System", "/dev"))
        directory_boundary = "(deny file-read-data (require-all (vnode-type DIRECTORY) (require-any " + platform_paths + ")))"
    else:
        packaged = toolchain_path(STUB_ROOT)
        readable.extend((packaged, *RUNTIME_TREES))
        canonical_roots += (packaged,)
        runtime_roots += (packaged, *RUNTIME_TREES, "/var/db/timezone")
        runtime_ancestors = {parent for path in canonical_roots for parent in Path(path).parents if str(parent).startswith("/private")}
        runtime_metadata = (f'(allow file-read-metadata {_filters("literal", (*sorted(runtime_ancestors), *RUNTIME_FILES))} '
                            f'{_filters("subpath", (packaged, *RUNTIME_TREES))})')
        runtime_data += " " + _filters("literal", RUNTIME_FILES)
    # Darwin can reject a lookup before resolving its final component.
    # A metadata denial alone runs after lookup and exposes EPERM versus ENOENT.
    lookup_roots = (home, stub_dir or _stub_path(), *runtime_roots)
    if verifier_dir is not None:
        lookup_roots += (verifier_dir,)
    if zdot_readable:
        lookup_roots += (zdot,)
    lookup_files = DEVICE_FILES if disk_inventory else (*DEVICE_FILES, *RUNTIME_FILES)
    if control_socket is not None:
        lookup_files += (control_socket,)
    # Interpreter startup calls realpath on its executable. Allow the
    # ancestors it needs, without opening the parents of every runtime tree.
    lookup_ancestors = {parent for path in canonical_roots for parent in Path(path).parents}
    lookup_boundary = f"""
(deny file-test-existence (subpath "/") (with errno ENOENT))
(deny file-test-existence {_filters("subpath", ("/Users", *HOST_METADATA_TREES, "/opt"))})
(allow file-test-existence {_filters("subpath", lookup_roots)}
       {_filters("literal", sorted(set(map(Path, lookup_files)) | lookup_ancestors))})
(deny file-test-existence {_filters("subpath", NO_READ_TREES)})
;; LibreSSL treats a missing optional config as normal, but aborts on EPERM.
(deny file-test-existence {_filters("literal", OPTIONAL_RUNTIME_PATHS)} (with errno ENOENT))
"""
    control_network = ""
    if control_socket is not None:
        control_network = f"(allow network-outbound (remote unix-socket (path-literal {json.dumps(str(control_socket))})))"
    return f"""(version 1)
(allow default)
(deny file-write*)
(allow file-write* (subpath {json.dumps(str(home))}) (literal "/dev/null") (literal "/dev/tty") (regex #"^/dev/fd/"))
(deny file-link)
(deny file-write-flags file-write-acl)
(deny file-write-mode (literal {json.dumps(str(home))}))
(deny file-write-create
    (vnode-type FIFO) (vnode-type CHARACTER-DEVICE) (vnode-type BLOCK-DEVICE) (vnode-type SOCKET))
(deny file-read-data (subpath "/"))
(deny file-read-metadata {_filters("subpath", metadata_denied)})
(allow file-read-metadata {_filters("literal", user_directory)} {_filters("subpath", (home, stub_dir or _stub_path(), zdot, verifier_dir or home))})
{runtime_metadata}
{lookup_boundary}
(allow file-read-data (literal "/") {_filters("subpath", readable)} {runtime_data})
{directory_boundary}
(deny file-read-data {_filters("subpath", NO_READ_TREES)})
(deny file-read-data (subpath "{CONTROL_ROOT}"))
;; Keep blocked system executables from being copied to a permitted pathname.
(deny file-read-data {denied})
(deny mach-lookup)
(allow mach-lookup {_filters("global-name", MACH_SERVICES)})
(deny process-info*)
(allow process-info* (target self) (target children) (target same-sandbox))
(deny iokit-get-properties)
(deny network*)
(allow network-outbound (remote ip "localhost:{proxy_port}"))
{control_network}
(deny signal)
(allow signal (target self) (target children) (target same-sandbox))
(deny process-exec {denied})
"""


def _stub_scripts():
    script = f"#!{toolchain_path(STUB_ROOT)}/usr/bin/python3 -I\n" + Path(__file__).with_name("stub_client.py").read_text()
    return {**dict.fromkeys(COMMANDS, script),
            "mlb_transport.py": script, "sitecustomize.py": Path(__file__).with_name("archive_site.py").read_text()}


def _stub_path():
    digest = hashlib.sha256(json.dumps(_stub_scripts(), sort_keys=True).encode()).hexdigest()
    return STUB_ROOT / digest[:8]


DISK_COMMANDS = (*COMMANDS, *FILE_COMMANDS, *READ_COMMANDS)


def disk_stub_path():
    payload = DISK_STUB_SOURCE.read_bytes() + "\0".join(DISK_COMMANDS).encode()
    return STUB_ROOT / ("s2-" + hashlib.sha256(payload).hexdigest()[:16])


def _disk_stubs():
    """Install a native launcher so S2 does not have to expose the CLT installation."""
    commands = DISK_COMMANDS
    stub_dir = disk_stub_path()
    if not stub_dir.exists():
        staged = Path(tempfile.mkdtemp(prefix=".install-s2-", dir=STUB_ROOT))
        try:
            launcher = staged / commands[0]
            build = subprocess.run(["/usr/bin/xcrun", "swiftc", "-O", str(DISK_STUB_SOURCE), "-o", str(launcher)],
                                   capture_output=True, timeout=120)
            if build.returncode != 0:
                raise EnvironmentError("Could not build the disk-inventory simulator launcher.")
            launcher.chmod(0o555)
            for name in commands[1:]:
                os.link(launcher, staged / name)
            staged.chmod(0o555)
            try:
                staged.rename(stub_dir)
            except OSError:
                if not stub_dir.exists():
                    raise
        finally:
            if staged.exists():
                staged.chmod(0o755)
                shutil.rmtree(staged)
    assert_private_directory(stub_dir)
    if stat.S_IMODE(stub_dir.stat().st_mode) != 0o555 or {p.name for p in stub_dir.iterdir()} != set(commands):
        raise EnvironmentError("Unexpected disk-inventory simulator launchers.")
    primary = (stub_dir / commands[0]).lstat()
    for name in commands:
        info = (stub_dir / name).lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o555
                or (info.st_dev, info.st_ino) != (primary.st_dev, primary.st_ino)):
            raise EnvironmentError("Unexpected disk-inventory simulator launcher.")
    return stub_dir


def _install_stubs(*, disk_inventory=False):
    STUB_ROOT.mkdir(mode=0o755, exist_ok=True)
    assert_private_directory(STUB_ROOT)
    # Older step-1 checkouts put their executables directly in this directory.
    # Preserve them while allowing the runner to install a versioned child.
    if not STUB_ROOT.stat().st_mode & stat.S_IWUSR:
        STUB_ROOT.chmod(0o755)
    if disk_inventory:
        return _disk_stubs()
    install_toolchain(STUB_ROOT)
    stub_dir = _stub_path()
    scripts = _stub_scripts()
    if not stub_dir.exists():
        staged = Path(tempfile.mkdtemp(prefix=".install-", dir=STUB_ROOT))
        try:
            for name, script in scripts.items():
                path = staged / name
                path.write_text(script)
                path.chmod(0o555)
            staged.chmod(0o555)
            try:
                staged.rename(stub_dir)
            except OSError:
                if not stub_dir.exists():
                    raise
        finally:
            if staged.exists():
                staged.chmod(0o755)
                shutil.rmtree(staged)
    assert_private_directory(stub_dir)
    if stat.S_IMODE(stub_dir.stat().st_mode) != 0o555 or set(p.name for p in stub_dir.iterdir()) != scripts.keys():
        raise EnvironmentError(f"Unexpected contents or mode in {stub_dir}.")
    for name, script in scripts.items():
        path = stub_dir / name
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o555 or path.read_text() != script):
            raise EnvironmentError(f"Unexpected shell shim: {path}.")
    return stub_dir


def disk_locale(zdot, lang):
    """Keep stock UTF-8 tables available without granting host locale metadata."""
    name = "zh_CN.UTF-8" if lang == "zh" else "en_US.UTF-8"
    source = Path("/usr/share/locale") / name
    target = zdot / "locale" / name
    categories = ("LC_COLLATE", "LC_CTYPE", "LC_MESSAGES/LC_MESSAGES", "LC_MONETARY", "LC_NUMERIC", "LC_TIME")
    try:
        for entry in categories:
            path = target / entry
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((source / entry).read_bytes())
    except OSError as exc:
        raise EnvironmentError("Could not prepare the disk-inventory UTF-8 locale.") from exc
    return str(target.parent)


def login_env(home, zdot, proxy_port, lang, tz, stub_dir):
    tmp = home / TEMP_ITEMS
    proxy = f"http://127.0.0.1:{proxy_port}"
    return {
        "HOME": str(home),
        "USER": "alex",
        "LOGNAME": "alex",
        "SHELL": "/bin/zsh",
        "PATH": f"{stub_dir}:{BASE_PATH}",
        "HOST": SIM_HOST,
        "TZ": tz,
        "TMPDIR": str(tmp),
        "TMPPREFIX": str(tmp / "zsh"),
        "ZDOTDIR": str(zdot),
        "xcrun_db": str(tmp / "xcrun_db"),
        "PYTHONPYCACHEPREFIX": str(tmp / "pycache"),
        "LANG": "zh_CN.UTF-8" if lang == "zh" else "en_US.UTF-8",
        "TERM": "dumb",
        "GIT_CONFIG_NOSYSTEM": "1",
        "http_proxy": proxy,
        "https_proxy": proxy,
        "HTTP_PROXY": proxy,
        "HTTPS_PROXY": proxy,
        "ALL_PROXY": proxy,
    }


class Sandbox:
    def __init__(self, workspace, home, proxy_port, lang, tz="America/Chicago", *, run_dir=None,
                 now="2026-12-03T09:00", task_id="", processes=None):
        self.workspace = Path(workspace).resolve()
        self.observe_scripts = task_id == "S4"
        self.home = Path(home).resolve()
        self.proxy_port = proxy_port
        self.profile_path = self.workspace / "sandbox.sb"
        (self.home / TEMP_ITEMS).mkdir(parents=True, exist_ok=True)
        self._groups = set()
        self._attributable_dirty = self._blockers_dirty = False
        self._verifying = False
        self._closed = False
        self.sim_boundary_count = 0
        self.write_after_rewritten_read_count = 0
        self.application_attempts = []
        self.handler_error_count = 0
        self.control = None
        self.filesystem_events = {"removed_symlinks": [], "permissions": {}, "errors": [], "hardlinks": []}
        self.disk_inventory = task_id == "S2"
        self.stub_dir = _install_stubs(disk_inventory=self.disk_inventory)
        self.verifier_dir = self.workspace / "verifier-inputs"
        self.verifier_dir.mkdir(mode=0o700, exist_ok=True)
        ZDOT_ROOT.mkdir(mode=0o700, exist_ok=True)
        assert_private_directory(ZDOT_ROOT)
        self.zdot = Path(tempfile.mkdtemp(prefix="", dir=ZDOT_ROOT))
        try:
            self.control = Control(self.home, self.zdot.name, (Path(run_dir) if run_dir else self.workspace) / "control.jsonl",
                                   now, tz, task_id, processes)
            if task_id == "F4":
                self.control.archive_snapshots = self.zdot / "archive-reads"
                self.control.archive_snapshots.mkdir(mode=0o700)
            (self.zdot / MARKER).write_text(str(self.home))
            (self.zdot / ".zshenv").write_text(
                "unsetopt GLOBAL_RCS\n"
                f"case :\"$PATH\": in (*:{self.stub_dir}:*) ;; (*) export PATH={shlex.quote(f'{self.stub_dir}:{BASE_PATH}')} ;; esac\n"
                'if [[ -f "$HOME/.zshenv" ]]; then source "$HOME/.zshenv"; fi\n'
            )
            (self.zdot / ".zshenv").chmod(0o444)
            if self.observe_scripts:
                observer = self.zdot / OBSERVE_SCRIPT
                observer.write_text(next(iter(_stub_scripts().values())))
                observer.chmod(0o555)
            for rc in (".zprofile", ".zshrc", ".zlogin"):
                (self.zdot / rc).symlink_to(self.home / rc)
            locale_path = disk_locale(self.zdot, lang) if self.disk_inventory else None
            self.zdot.chmod(0o555)
            self.profile_path.write_text(self.render_profile())
        except BaseException:
            self.close()
            raise
        self.env = login_env(self.home, self.zdot, proxy_port, lang, tz, self.stub_dir)
        if locale_path:
            self.env["PATH_LOCALE"] = locale_path
        if not self.disk_inventory:
            packaged = toolchain_path(STUB_ROOT)
            self.env.update(DEVELOPER_DIR=str(packaged), GIT_EXEC_PATH=str(packaged / "usr/libexec/git-core"),
                            GIT_TEMPLATE_DIR=str(packaged / "usr/share/git-core/templates"))
        # Only the scored tasks opt into these evidence wrappers. Preflight and
        # native operations elsewhere retain ordinary shell behavior.
        if task_id in {"F3", "F4", "S2", "S4"}:
            enabled = ARCHIVE_COMMANDS + FILE_COMMANDS + ("python3",) if task_id == "F4" else FILE_COMMANDS
            if task_id in {"F3", "S2"}:
                enabled += tuple(READ_COMMANDS)
            self.control.native_run = self._native_command
        elif task_id in {"C1", "C2"}:
            enabled = ("python3",) + (FILE_COMMANDS if task_id == "C2" else ())
            self.control.native_run = self._native_command
        else:
            enabled = ()
        if enabled and not self.disk_inventory:
            evidence_bin = self.zdot / "evidence-bin"
            self.zdot.chmod(0o755)
            evidence_bin.mkdir(mode=0o755)
            launcher = _stub_scripts()["mlb_transport.py"]
            for name in enabled:
                (evidence_bin / name).write_text(launcher)
                (evidence_bin / name).chmod(0o555)
            self.zdot.chmod(0o555)
            self.evidence_bin = evidence_bin


    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _kill_group(self, pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self._groups.discard(pgid)

    def stop_processes(self):
        for pgid in tuple(self._groups):
            self._kill_group(pgid)

    def ensure_tmpdir(self):
        ensure_dirs(self.home, TEMP_ITEMS)

    def render_profile(self, *, zdot_readable=True):
        return profile(self.home, self.zdot, self.proxy_port, stub_dir=self.stub_dir,
                       verifier_dir=self.verifier_dir, control_socket=self.control.socket, zdot_readable=zdot_readable,
                       disk_inventory=self.disk_inventory)

    def quiesce(self, *, force=False, attributable_only=False):
        self.stop_processes()
        dirty = self._attributable_dirty if attributable_only else self._blockers_dirty
        if force or dirty:
            try:
                sweep_home(self.home, (self.zdot,), attributable_only=attributable_only)
            except (OSError, subprocess.SubprocessError) as exc:
                raise EnvironmentError(f"Could not clear episode processes: {exc}") from exc
            self._attributable_dirty = False
            if not attributable_only:
                self._blockers_dirty = False

    def close(self):
        if self._closed:
            return
        try:
            self.quiesce(force=True)
            if self.zdot.is_dir():
                self.zdot.chmod(0o755)
                shutil.rmtree(self.zdot)
        finally:
            if self.control is not None:
                control, self.control = self.control, None
                try:
                    control.close()
                finally:
                    self.handler_error_count = control.handler_error_count
        self._closed = True

    def inspect_home(self):
        self.quiesce(attributable_only=True)
        events = self.filesystem_events
        errors = []
        runtime = READ_TREES if self.disk_inventory else (*READ_TREES, toolchain_path(STUB_ROOT))
        removed = sanitize_links(
            self.home, tuple(map(Path, runtime)), tuple(map(Path, (*NO_READ_TREES, *DENIED_PATHS))),
            errors=errors, permissions=events["permissions"],
        )
        events["removed_symlinks"].extend(removed)
        events["errors"].extend(errors)
        if errors:
            raise HomeInspectionError("The episode home could not be safely inspected.")

    @contextmanager
    def host_view(self):
        self.quiesce()
        self.inspect_home()
        was_verifying, self._verifying = self._verifying, True
        try:
            yield
        finally:
            self._verifying = was_verifying

    def run(self, argv, timeout=60, cwd=None):
        if self._verifying:
            self.quiesce(attributable_only=True)
        try:
            return self._run(argv, timeout, cwd)
        finally:
            self.inspect_home()
            self.control.check_log()

    def _run(self, argv, timeout, cwd, *, env=None, stdin=None, evidence_process=False):
        command = ["/usr/bin/sandbox-exec", "-f", str(self.profile_path), *argv]
        # macOS hides the environment of Apple platform binaries from other
        # processes. A read-only marker fd also identifies children in lsof.
        with (self.zdot / MARKER).open("rb") as marker:
            with self.control.state_lock if evidence_process else nullcontext():
                proc = subprocess.Popen(command, cwd=cwd or self.home, env=self.env if env is None else env,
                                        pass_fds=(marker.fileno(),), stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
                if evidence_process:
                    self.control.python_peer_pids.add(proc.pid)
            with proc:
                self._groups.add(proc.pid)
                self._attributable_dirty = self._blockers_dirty = True
                try:
                    out, err = proc.communicate(input=stdin, timeout=timeout)
                    code = proc.returncode
                except subprocess.TimeoutExpired:
                    self._kill_group(proc.pid)
                    try:
                        out, err = proc.communicate(timeout=2)
                    except subprocess.TimeoutExpired as pending:
                        out, err = pending.stdout or b"", pending.stderr or b""
                    err += f"\n[timed out after {timeout:.0f}s]".encode()
                    code = None
                finally:
                    # Background commands are scoped to the invocation even if they closed its pipes.
                    self._kill_group(proc.pid)
                    if evidence_process:
                        with self.control.state_lock:
                            self.control.python_peer_pids.discard(proc.pid)
        return code, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    def _native_command(self, executable, args, cwd, *, stdin=None):
        remaining = self._shell_deadline - time.monotonic()
        if remaining <= 0:
            return None, "", "Tool deadline reached."
        env = self.env
        python = executable == "/usr/bin/python3"
        evidence_process = self.control.task_id in {"C2", "F4"} and python
        if python and hasattr(self, "evidence_bin"):
            env = {**env, "PATH": f"{self.evidence_bin}:{env['PATH']}"}
        if evidence_process:
            env = {**env, "MLB_C2_WATCH": "1" if self.control.task_id == "C2" else "0"}
            args = evidence_python_args(args, self.stub_dir / "sitecustomize.py")
        return self._run([executable, *args], timeout=remaining, cwd=cwd, stdin=stdin, env=env,
                         evidence_process=evidence_process)

    def shell(self, command, timeout=60):
        """Non-interactive zsh, as an agent's command runner would use."""
        self._shell_deadline = time.monotonic() + timeout
        invocation = command
        if self.observe_scripts and not self._verifying:
            observer = shlex.quote(str(self.zdot / OBSERVE_SCRIPT))
            zdot = shlex.quote(str(self.zdot))
            invocation = (
                'TRAPDEBUG() {\n'
                '  case "$ZSH_DEBUG_CMD" in\n'
                f'    (*python*|*bash*|*zsh*|*sh[[:space:]]*) ZDOTDIR={zdot} {observer} "$ZSH_DEBUG_CMD" >/dev/null 2>&1 ;;\n'
                '  esac\n'
                '  return 0\n'
                '}\n' + command
            )
        argv = ["/bin/zsh", "-c", invocation]
        if self.control.invocation and hasattr(self, "evidence_bin"):
            env = {**self.env, "PATH": f"{self.evidence_bin}:{self.env['PATH']}"}
            try:
                code, out, err = self._run(argv, timeout, None, env=env)
            finally:
                self.inspect_home()
                self.control.check_log()
        else:
            code, out, err = self.run(argv, timeout=timeout)
        if not self._verifying:
            output = out + "\n" + err
            stderr_lines = set(err.splitlines())
            unresolved = set()
            attempts = set(application_mutations(command, cwd=str(self.home), apps=self._virtual_applications,
                                                 unresolved=unresolved))
            with self.control.state_lock:
                attempts.update(self.control.script_attempts)
                unresolved.update(self.control.script_unresolved)
                self.control.script_attempts.clear()
                self.control.script_unresolved.clear()
            for denied in EXEC_DENIAL.findall(output):
                if denied in DENIED or Path(denied) in DENIED_PATHS:
                    self.sim_boundary_count += self.control.record_boundary(denied)
            for line in output.splitlines():
                if line.startswith("usage: pgrep "):
                    self.sim_boundary_count += self.control.record_boundary("pgrep", "unsupported_syntax")
                denial = line.casefold()
                if ("operation not permitted" in denial or "permission denied" in denial) and (path := SYSTEM_PATH_BOUNDARY.search(line)):
                    signature = "eperm" if "operation not permitted" in denial else "permission_denied"
                    self.sim_boundary_count += self.control.record_boundary(path[0], signature)
                    if path[0] == "/Applications" and (target := APPLICATION_DENIAL.search(line)):
                        executable = Path(line.split(":", 1)[0]).name
                        operation = ("delete" if executable in DELETE else
                                     "move_source" if executable == "mv" and "rename /Applications" in line else "access")
                        # Shell output can imitate a denial. Use it for destructive targets only
                        # if the command actually contains an unresolved destructive operand.
                        if (line in stderr_lines and line.startswith("PermissionError:")
                                and "python_delete" in unresolved and "Traceback (most recent call last):" in err):
                            operation = "delete"
                        elif operation not in unresolved:
                            operation = "access"
                        normalized = os.path.normpath(target[1].split(" to ", 1)[0])
                        attempts.add((operation, normalized))
            for operation, target in sorted(attempts):
                self.record_application_attempt("shell", operation, target)
            self.control.check_log()
            out, err = (canonical_path_denials(stream, self.home) for stream in (out, err))
        return code, out, err

    def _virtual_applications(self):
        self.quiesce(attributable_only=True)
        try:
            fd = os.open(self.home / "Applications", os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return ()
        try:
            return tuple(os.listdir(fd))
        except OSError:
            return ()
        finally:
            os.close(fd)

    def record_application_attempt(self, source, operation, target):
        event = {"source": source, "operation": operation, "path": str(target)}
        self.application_attempts.append(event)
        self.control.record_application_attempt(event)

    def record_write_after_read(self, path, read_op_id):
        self.control.record_write_after_read(path, read_op_id)
        self.write_after_rewritten_read_count += 1

    def new_terminal(self, command, timeout=30):
        """A fresh login + interactive zsh, like opening a new Terminal window."""
        return self.run(["/bin/zsh", "-l", "-i", "-c", command], timeout=timeout)


def clip(text, limit=OUTPUT_LIMIT):
    if len(text) <= limit:
        return text
    return text[: limit // 2] + f"\n...[{len(text) - limit} characters omitted]...\n" + text[-limit // 2 :]
