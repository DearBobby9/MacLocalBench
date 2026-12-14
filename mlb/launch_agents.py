"""Simulated per-user launchd state backed by episode LaunchAgents plists."""

import json
import plistlib
import re
from dataclasses import dataclass
from pathlib import Path
from xml.parsers.expat import ExpatError

from .sim_commands import GUI_DOMAIN, SIM_USER, Process, error, ok, usage

AGENTS = Path("Library/LaunchAgents")
LABEL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}\Z")
USAGE = "list [label] | print target | load [-w] path | unload [-w] path | bootstrap domain path | bootout target [path] | enable target | disable target"


@dataclass(frozen=True)
class Agent:
    label: str
    path: Path
    program: str
    arguments: tuple
    starts: bool
    disabled: bool


@dataclass(frozen=True)
class LoadedAgent:
    config: Agent
    pid: int | None
    started: float | None


def launch_agent_plist(raw):
    """Read a LaunchAgent dictionary, reporting invalid bytes or structure as ValueError."""
    try:
        data = plistlib.loads(raw)
    except (plistlib.InvalidFileException, ExpatError, ValueError, LookupError,
            TypeError, AttributeError, OverflowError, RecursionError) as exc:
        raise ValueError("invalid launch agent plist") from exc
    if not isinstance(data, dict) or not isinstance(data.get("Label"), str) or not data["Label"]:
        raise ValueError("invalid launch agent label")
    args = data.get("ProgramArguments", [])
    if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
        raise ValueError("invalid launch agent arguments")
    program = data.get("Program", args[0] if args else "")
    if not isinstance(program, str) or not program:
        raise ValueError("invalid launch agent program")
    return data


def read_agent(fs, path):
    raw = fs.read_plist(path)
    try:
        data = launch_agent_plist(raw)
        if not LABEL.fullmatch(data["Label"]):
            raise ValueError
        args = data.get("ProgramArguments", [])
        if len(args) > 32 or any(len(x) > 1024 for x in args):
            raise ValueError
        program = data.get("Program", args[0] if args else "")
        if len(program) > 1024:
            raise ValueError
        return Agent(data["Label"], path, program, tuple(args),
                     data.get("RunAtLoad") is True or bool(data.get("KeepAlive")), data.get("Disabled") is True)
    except ValueError as exc:
        raise ValueError(f"invalid launch agent: {path}") from exc


class LaunchAgents:
    def __init__(self, task_processes, clock):
        self.clock = clock
        self.reserved_pids = {process.pid for process in task_processes}
        self.next_pid = 1000
        self.overrides = {}
        self.loaded = {}
        self.initial_disabled = {}
        self.initial_loaded = {}

    @staticmethod
    def _target(target):
        prefix, _, label = target.rpartition("/")
        if prefix != GUI_DOMAIN or not LABEL.fullmatch(label):
            raise ValueError("expected a service target in " + GUI_DOMAIN)
        return label

    def disabled(self, target):
        return self.overrides.get(self._target(target), False)

    def changed_since_login(self, target):
        label = self._target(target)
        return (self.loaded.get(label) != self.initial_loaded.get(label)
                or self.disabled(target) != self.initial_disabled.get(label, False))

    def seed(self, fs):
        self.loaded.clear()
        self.next_pid = 1000
        try:
            paths = fs.plists(AGENTS)
        except (FileNotFoundError, NotADirectoryError):
            paths = []
        for path in paths:
            fs.check_time()
            try:
                agent = read_agent(fs, path)
            except TimeoutError:
                raise
            except (ValueError, OSError):
                continue
            if not self.overrides.get(agent.label, agent.disabled):
                self._load(agent, self.clock.start)
            elif agent.disabled:
                self.overrides.setdefault(agent.label, True)
        self.initial_loaded = self.loaded.copy()
        self.initial_disabled = self.overrides.copy()

    def _load(self, agent, started):
        pid = None
        if agent.starts:
            while self.next_pid in self.reserved_pids:
                self.next_pid += 1
            pid = self.next_pid
            self.next_pid += 1
        self.loaded[agent.label] = LoadedAgent(agent, pid, started if pid is not None else None)

    def processes(self):
        return [Process(service.pid, 1, SIM_USER, service.config.program, argv=service.config.arguments,
                        started=service.started) for service in self.loaded.values() if service.pid is not None]

    def _print(self, fs, service):
        agent = service.config
        path = fs.home / agent.path
        def safe(text):
            return json.dumps(text, ensure_ascii=False)[1:-1]

        args = "".join(f"\t\t{safe(arg)}\n" for arg in agent.arguments)
        pid = f"\tpid = {service.pid}\n" if service.pid is not None else ""
        state = "running" if service.pid is not None else "not running"
        return (f"{GUI_DOMAIN}/{agent.label} = {{\n"
                f"\tpath = {safe(str(path))}\n\tstate = {state}\n\tprogram = {safe(agent.program)}\n"
                f"\targuments = {{\n{args}\t}}\n{pid}\tlast exit code = 0\n}}\n")

    def run(self, fs, cwd, args):
        if not args:
            return usage("launchctl", USAGE)
        verb, *args = args
        try:
            if verb in {"enable", "disable"} and len(args) == 1:
                self.overrides[self._target(args[0])] = verb == "disable"
                return ok()
            if verb == "print-disabled" and args == [GUI_DOMAIN]:
                entries = "".join(f'\t"{label}" => {"disabled" if disabled else "enabled"}\n'
                                  for label, disabled in sorted(self.overrides.items()))
                return ok(f"disabled services = {{\n{entries}}}\n")
            if verb in {"list", "print"} and len(args) <= 1:
                agents = dict(sorted(self.loaded.items()))
                if verb == "list" and not args:
                    text = "".join(f"{service.pid or '-'}\t0\t{label}\n" for label, service in agents.items())
                    return ok("PID\tStatus\tLabel\n" + text)
                if verb == "print" and args == [GUI_DOMAIN]:
                    text = "".join(f"\t\t{label}\n" for label in agents)
                    return ok(f"{GUI_DOMAIN} = {{\n\tservices = {{\n{text}\t}}\n}}\n")
                if not args:
                    return usage("launchctl", USAGE)
                label = self._target(args[0]) if verb == "print" else args[0]
                agent = agents.get(label)
                if agent is None:
                    return error("launchctl", f'Could not find service "{label}" in domain for user GUI: {GUI_DOMAIN}')
                return ok(self._print(fs, agent))
            if verb == "bootout" and len(args) == 1:
                label = self._target(args[0])
                if label not in self.loaded:
                    return error("launchctl", "Boot-out failed: 3: No such process")
                return self._unload(label, persistent=False)
            persistent = verb in {"load", "unload"} and args[:1] == ["-w"]
            if persistent:
                args = args[1:]
            if verb in {"bootstrap", "bootout"} and len(args) == 2 and args[0] == GUI_DOMAIN:
                args = args[1:]
            elif verb not in {"load", "unload"}:
                return usage("launchctl", USAGE)
            if len(args) != 1 or args[0].startswith("-"):
                return usage("launchctl", USAGE)
            path = fs.relative(args[0], cwd)
            if verb in {"unload", "bootout"}:
                loaded = next((service.config for service in self.loaded.values() if service.config.path == path), None)
                return self._unload((loaded or read_agent(fs, path)).label, persistent)
            agent = read_agent(fs, path)
            if verb == "bootstrap" and agent.label in self.loaded:
                return error("launchctl", "Bootstrap failed: 5: Input/output error")
            if persistent:
                self.overrides[agent.label] = False
            if self.overrides.get(agent.label, agent.disabled):
                return error("launchctl", "Bootstrap failed: 5: Service is disabled")
            if agent.label not in self.loaded:
                self._load(agent, self.clock.instant())
            return ok()
        except TimeoutError:
            raise
        except (ValueError, OSError):
            if verb in {"load", "bootstrap"}:
                return error("launchctl", "Bootstrap failed: 5: Input/output error")
            if verb in {"unload", "bootout"}:
                return error("launchctl", "Boot-out failed: 5: Input/output error")
            return error("launchctl", "Invalid service target")

    def _unload(self, label, persistent):
        if persistent:
            self.overrides[label] = True
        self.loaded.pop(label, None)
        return ok()
