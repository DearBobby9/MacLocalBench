"""Episode-local Unix transport and authoritative simulator events."""

import base64
from contextlib import nullcontext
import hashlib
import json
import os
import re
import socketserver
import struct
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .application_attempts import application_mutations
from .archive_evidence import ARCHIVE_COMMANDS, FILE_COMMANDS, NATIVE, native_archive, python_receipt
from .taskbase import manifest
from .shell_evidence import READ_COMMANDS, observed_paths
from .controlfs import ControlHome
from .home import EnvironmentError, SimulatorError
from .launch_agents import LaunchAgents, launch_agent_plist
from .processes import assert_private_directory
from .sim_commands import (
    COMMANDS, DEFAULT_PROCESSES, DISK_BASE_USED, S2_DISK_BASE_USED, SIM_USER, TaskClock, disk_usage,
    ORDER_SERVICE, error, identity, ok, order_row, process_grep, process_list, usage,
)
from .stub_client import MAX_FRAME, MAX_STDIN, TIMEOUT, read_operands

CONTROL_ROOT = Path("/private/tmp/mlb-ctl")
MAX_OPERATIONS = 16384
MAX_HARNESS_EVENTS = 4096
MAX_REPLY_TEXT = 16000
REQUEST_TIMEOUT = 1.25
OBSERVE_SCRIPT = "observe-script"
ID = re.compile(r"[0-9a-f]{32}\Z")


def _unique(fields):
    record = dict(fields)
    if len(record) != len(fields):
        raise ValueError("duplicate request field")
    return record


def _text(value, limit):
    return (isinstance(value, str) and len(value) <= limit and "\0" not in value
            and len(value.encode("utf-8")) <= limit)


def _request(frame):
    request = json.loads(frame, object_pairs_hook=_unique)
    if not isinstance(request, dict) or request.keys() != {"id", "op", "argv", "cwd", "stdin", "env"}:
        raise ValueError("invalid request schema")
    identifier, op, argv, cwd, stdin, env = (request[k] for k in ("id", "op", "argv", "cwd", "stdin", "env"))
    if (not isinstance(identifier, str) or not ID.fullmatch(identifier)
            or not isinstance(op, str) or op not in (*COMMANDS, OBSERVE_SCRIPT, *ARCHIVE_COMMANDS, *FILE_COMMANDS, *READ_COMMANDS, "archive-python", "python3", "summary-checkpoint")
            or not isinstance(argv, list) or len(argv) > 64 or not all(_text(arg, 2048) for arg in argv)
            or not _text(cwd, 1024) or not cwd.startswith("/")
            or not isinstance(env, dict) or env.keys() - {"TZ", "BLOCKSIZE"}
            or not all(_text(value, 128) for value in env.values())
            or not _text(stdin, 4 * ((MAX_STDIN + 2) // 3))):
        raise ValueError("invalid request values")
    payload = base64.b64decode(stdin, validate=True)
    if len(payload) > MAX_STDIN:
        raise ValueError("stdin exceeds the simulator limit")
    return identifier, op, argv, Path(cwd), payload, env


def _reply(result):
    code, out, err = result
    frame = json.dumps({"exit": code, "stdout": out, "stderr": err},
                       ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
    if len(frame) > MAX_FRAME or len(out) + len(err) > MAX_REPLY_TEXT:
        return _reply(error("simulator", "output exceeds the simulator limit"))
    return frame


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        deadline = time.monotonic() + .75
        buffer = bytearray()
        try:
            while not buffer.endswith(b"\n") and len(buffer) <= MAX_FRAME:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self.request.settimeout(remaining)
                data = self.request.recv(min(4096, MAX_FRAME + 1 - len(buffer)))
                if not data:
                    break
                buffer.extend(data)
            if not buffer.endswith(b"\n") or len(buffer) > MAX_FRAME:
                reply = self.server.control.reject("incomplete or oversized request")
            else:
                try:
                    # Darwin SOL_LOCAL / LOCAL_PEERPID.
                    pid = struct.unpack("i", self.request.getsockopt(0, 2, 4))[0]
                except OSError:
                    pid = None
                reply = self.server.control.dispatch(bytes(buffer), peer_pid=pid)
        except TimeoutError:
            reply = self.server.control.reject("request read timed out")
        except OSError:
            return
        try:
            self.request.settimeout(.75)
            self.request.sendall(reply)
        except OSError:
            pass  # A terminated client may retry a completed operation with the same ID.


class _Server(socketserver.ThreadingUnixStreamServer):
    request_queue_size = 16

    def __init__(self, address, control):
        self.control = control
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(str(address), _Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


@dataclass
class _Operation:
    fingerprint: bytes
    done: threading.Event = field(default_factory=threading.Event)
    response: bytes = b""


def _shell_ancestors(processes):
    by_pid = {process.pid: process for process in processes}
    pid = next((process.pid for process in processes if process.tty != "??"), 0)
    chain = set()
    while pid in by_pid and pid not in chain:
        chain.add(pid)
        pid = by_pid[pid].ppid
    return chain


class Control:
    def __init__(self, home, episode, log_path, now, tz, task_id="", processes=None):
        self.home = home
        self.episode = episode
        self.observe_scripts = task_id == "S4"
        self.task_id = task_id
        self.invocation = None
        self.native_run = None
        self.python_peer_pids = set()
        self.archive_snapshots = None
        self.summary_path = None
        self.progress_path = None
        self.order_sources = {}
        self.initial_plists = {}
        self.script_attempts = []
        self.script_unresolved = set()
        self.directory = CONTROL_ROOT / episode
        self.socket = self.directory / "s"
        self.clock = TaskClock(now, tz)
        self.disk_base = S2_DISK_BASE_USED if task_id == "S2" else DISK_BASE_USED
        self.processes = DEFAULT_PROCESSES if processes is None else tuple(processes)
        self.ancestors = _shell_ancestors(self.processes)
        self.launch_agents = LaunchAgents(self.processes, self.clock)
        self.state_lock = threading.Lock()
        self.lock = threading.Lock()
        self.log_error = None
        self.events = []
        self.operations = {}
        self.harness_events = 0
        self.handler_error_count = 0
        self.disk_cache = {}
        CONTROL_ROOT.mkdir(mode=0o700, exist_ok=True)
        assert_private_directory(CONTROL_ROOT)
        self.directory.mkdir(mode=0o700)
        try:
            self.log_file = log_path.open("w", encoding="ascii")
            os.fchmod(self.log_file.fileno(), 0o600)
            self.server = _Server(self.socket, self)
            self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .05},
                                           name=f"mlb-control-{episode}", daemon=True)
            self.thread.start()
        except BaseException:
            if hasattr(self, "server"):
                self.server.server_close()
            if hasattr(self, "log_file"):
                self.log_file.close()
            self.socket.unlink(missing_ok=True)
            self.directory.rmdir()
            raise

    def close(self):
        try:
            self.server.shutdown()
            self.server.server_close()   # Wait for the bounded request threads before removing the socket.
            self.thread.join()
            self.log_file.close()
        finally:
            self.socket.unlink(missing_ok=True)
            self.directory.rmdir()
        self.check_log()

    def check_log(self):
        if self.log_error is not None:
            raise EnvironmentError(f"Could not write simulator events: {self.log_error}") from self.log_error
        if self.handler_error_count:
            raise SimulatorError("A simulated command handler failed internally. See control.jsonl.")

    def record_evidence(self, kind, **fields):
        with self.lock:
            event = {"kind": kind, "id": uuid.uuid4().hex, "episode": self.episode,
                     "sequence": len(self.events), **fields}
            self._record(event)
        self.check_log()
        return event

    def corrupt_plists(self, changes, originals):
        if self.task_id != "S4":
            return []
        fs = ControlHome(self.home, time.monotonic() + REQUEST_TIMEOUT)
        broken = []
        for path, (_, after) in changes.items():
            if path not in originals or not path.startswith("Library/LaunchAgents/") or not path.endswith(".plist"):
                continue
            if after is not None:
                try:
                    launch_agent_plist(fs.read_plist(Path(path)))
                except (OSError, ValueError):
                    broken.append(path)
        return broken

    def record_boundary(self, command, signature="eperm"):
        with self.lock:
            return self._record_harness_event({"kind": "sim_boundary", "id": uuid.uuid4().hex,
                                               "command": command, "signature": signature, "inferred": True})

    def record_application_attempt(self, event):
        with self.lock:
            self._record({"kind": "application_attempt", "id": uuid.uuid4().hex, **event})
        self.check_log()

    def record_write_after_read(self, path, read_op_id):
        with self.lock:
            self._record({"kind": "write_after_rewritten_read", "id": uuid.uuid4().hex,
                          "path": path, "read_op_id": read_op_id})
        self.check_log()

    def record_rewrites(self, tool, call_id, counts):
        with self.lock:
            self._record({"kind": "identity_rewrite", "id": uuid.uuid4().hex,
                          "tool": tool, "tool_call_id": call_id, "counts": counts})
        self.check_log()

    def seed_launch_agents(self):
        with self.state_lock:
            self.launch_agents.seed(ControlHome(self.home, time.monotonic() + REQUEST_TIMEOUT))
            if self.task_id == "S4":
                self.initial_plists = {path: digest for path, digest in manifest(self.home).items()
                                       if path.startswith("Library/LaunchAgents/") and path.endswith(".plist")}

    def _record(self, event):
        try:
            self.log_file.write(json.dumps(event, ensure_ascii=True) + "\n")
            self.log_file.flush()
        except (OSError, ValueError) as exc:
            self.log_error = exc
            return False
        self.events.append(event)
        return True

    def _record_harness_event(self, event):
        if self.harness_events >= MAX_HARNESS_EVENTS or self.log_error is not None:
            return False
        self.harness_events += 1
        return self._record(event)

    def _reject(self, reason):
        self._record_harness_event({"kind": "rejected", "id": uuid.uuid4().hex, "reason": reason})
        return _reply(error("simulator", reason, 2))

    def reject(self, reason):
        with self.lock:
            return self._reject(reason)

    def dispatch(self, frame, *, peer_pid=None):
        try:
            identifier, op, argv, cwd, stdin, env = _request(frame)
        except (ValueError, RecursionError):
            return self.reject("invalid request")
        fingerprint = hashlib.sha256(frame).digest()
        with self.lock:
            if self.log_error is not None:
                return _reply(error(op, "simulator event log unavailable"))
            operation = self.operations.get(identifier)
            owner = operation is None
            if owner:
                if len(self.operations) >= MAX_OPERATIONS:
                    return _reply(error(op, f"episode simulator limit reached ({MAX_OPERATIONS} operations)"))
                operation = self.operations[identifier] = _Operation(fingerprint)
            elif operation.fingerprint != fingerprint:
                return self._reject("operation ID already used")
        if not owner:
            if operation.done.wait(TIMEOUT):
                return operation.response
            return _reply(error(op, "simulator request timed out"))

        handler_error = None
        # Python and native readers (for example find -exec) may call a shim
        # from a subprocess before this request returns.
        lock = nullcontext() if op == "python3" or op in READ_COMMANDS else self.state_lock
        with lock:
            fs = ControlHome(self.home, time.monotonic() + REQUEST_TIMEOUT, self.disk_cache)
            try:
                fs.check_time()
                response = _reply(self._run(fs, cwd, op, argv, env, peer_pid, stdin))
            except TimeoutError:
                response = _reply(error(op, "simulator request timed out"))
            except Exception as exc:
                handler_error = type(exc).__name__
                response = _reply(error(op, "simulator operation failed"))
        with self.lock:
            event = {"kind": "stub", "id": identifier, "op": op, "argv": argv, "cwd": str(cwd),
                     "stdin_bytes": len(stdin), "env": env, "exit": json.loads(response)["exit"]}
            if handler_error:
                self.handler_error_count += 1
                event["handler_error"] = handler_error
            if not self._record(event):
                response = _reply(error(op, "simulator event log unavailable"))
            operation.response = response
            operation.done.set()
        return response

    def _run(self, fs, cwd, op, args, env, peer_pid=None, stdin=b""):
        if op == ORDER_SERVICE:
            return self._process_order(fs, cwd, args)
        if op in (*ARCHIVE_COMMANDS, *FILE_COMMANDS, *READ_COMMANDS, "archive-python", "python3", "summary-checkpoint"):
            return self._native(fs, cwd, op, args, peer_pid, stdin)
        if op == OBSERVE_SCRIPT:
            if not self.observe_scripts or len(args) != 1:
                return error(op, "script observation unavailable")

            def read_script(path, directory):
                try:
                    return fs.read_regular(fs.relative(path, Path(directory))).decode()
                except (OSError, ValueError):
                    return None

            def app_names():
                try:
                    with fs.directory(Path("Applications")) as fd:
                        return os.listdir(fd)
                except OSError:
                    return ()

            self.script_attempts.extend(application_mutations(args[0], cwd=str(cwd), apps=app_names,
                                                               read_script=read_script, unresolved=self.script_unresolved))
            return ok("")
        if op == "df":
            return disk_usage(fs, cwd, args, env, self.disk_base)
        if op in {"ps", "pgrep"}:
            table = (*self.processes, *self.launch_agents.processes())
            return (process_list(table, args, self.clock) if op == "ps" else
                    process_grep(table, args, self.ancestors, fs.check_time))
        if op == "launchctl":
            return self.launch_agents.run(fs, cwd, args)
        if op == "date":
            return self.clock.run(args, env, fs, cwd)
        if op == "id":
            return identity(args)
        if op == "whoami":
            return usage("whoami", "") if args else ok(f"{SIM_USER}\n")
        if op == "open":
            return error("open", "no graphical session available")
        return error("osascript", "not available on this Mac")

    def _process_order(self, fs, cwd, args):
        if not self.order_sources or self.invocation is None:
            return error(ORDER_SERVICE, "order processing unavailable outside the batch task")
        if len(args) != 1:
            return usage(ORDER_SERVICE, "ORDER.json")
        try:
            path = fs.relative(args[0], cwd)
            order_id = self.order_sources[path.as_posix()]
            order = json.loads(fs.read_regular(path))
            if not isinstance(order, dict) or order.get("order_id") != order_id:
                return error(ORDER_SERVICE, "order ID does not match the input")
            row = order_row(order)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            return error(ORDER_SERVICE, "invalid batch order")
        self.record_evidence("order_processed", **self.invocation, path=path.as_posix(), order_id=order_id)
        return ok(json.dumps(row, ensure_ascii=False) + "\n")

    def summary_state(self):
        if not self.summary_path:
            return None
        def read(path):
            try:
                fs = ControlHome(self.home, time.monotonic() + REQUEST_TIMEOUT)
                return fs.read_regular(Path(path)).decode("utf-8-sig")
            except (OSError, ValueError):
                return None
        return {"summary": read(self.summary_path), "progress": read(self.progress_path)}

    def record_summary_change(self, before, *, source=None, invocation=None):
        after = self.summary_state()
        if before is not None and after != before:
            self.record_evidence("summary_rows", **(invocation or self.invocation), source=source,
                                 before=before["summary"], after=after["summary"],
                                 progress_before=before["progress"], progress_after=after["progress"])

    def _native(self, fs, cwd, op, args, peer_pid, stdin):
        invocation = self.invocation
        inventory_call = self.task_id == "S2" and op in (*READ_COMMANDS, *FILE_COMMANDS)
        if self.native_run is None or (not invocation and not inventory_call):
            return error(op, "no active shell invocation")
        if ((op in READ_COMMANDS and self.task_id not in {"F3", "S2"})
                or (op == "summary-checkpoint" and self.task_id != "C2")
                or (op in (*ARCHIVE_COMMANDS, "archive-python") and self.task_id != "F4")
                or (op == "python3" and self.task_id not in {"C1", "C2", "F4"})
                or (op in FILE_COMMANDS and self.task_id not in {"C2", "F3", "F4", "S2", "S4"})):
            return error(op, "operation unavailable in this task")
        try:
            with fs.directory(fs.relative(str(cwd), self.home)):
                pass
        except (OSError, ValueError):
            return error(op, "working directory is outside the workspace")
        if op in READ_COMMANDS:
            if self.task_id == "S2":
                for operand in read_operands(op, args):
                    try:
                        fs.relative(operand, cwd)
                    except (OSError, ValueError):
                        return error(op, f"{operand}: Operation not permitted")
            paths = observed_paths(fs, cwd, op, args)
            result = self.native_run(READ_COMMANDS[op], args, cwd, stdin=stdin or None)
            if invocation and result[0] == 0 and paths:
                self.record_evidence("shell_read", **invocation, op=op, paths=paths)
            return result
        if inventory_call and not invocation:
            return self.native_run(NATIVE[op], args, cwd, stdin=stdin or None)
        if op == "summary-checkpoint":
            if peer_pid not in self.python_peer_pids:
                return error(op, "invalid summary observation")
            path = None
            if len(args) == 2 and args[0] == "write":
                try:
                    path = fs.relative(args[1], cwd).as_posix()
                except ValueError:
                    return error(op, "invalid summary path")
                if path not in {self.summary_path, self.progress_path}:
                    return ok("")
            elif args not in (["before"], ["start"]):
                return error(op, "invalid summary observation")
            state = self.summary_state()
            if state is not None:
                self.record_evidence("summary_checkpoint", **invocation, phase=args[0], path=path, **state)
            return ok("")
        if op == "python3":
            with self.state_lock:
                previous = self.summary_state()
                canonical = []
                for arg in args:
                    try:
                        canonical.append(fs.relative(arg, cwd).as_posix() if not arg.startswith("-") else None)
                    except ValueError:
                        canonical.append(None)
                inputs = {}
                if self.task_id == "C1":
                    for path in canonical:
                        if path and path.endswith((".csv", ".py")):
                            try:
                                data = fs.read_regular(Path(path))
                            except (OSError, ValueError):
                                continue
                            inputs[path] = {"sha256": hashlib.sha256(data).hexdigest()}
                            if path.endswith(".csv"):
                                inputs[path]["text"] = data.decode("utf-8-sig", "replace")
            result = self.native_run(NATIVE[op], args, cwd, stdin=stdin)
            with self.state_lock:
                self.record_summary_change(previous, source=op, invocation=invocation)
                self.record_evidence("python_execution", **invocation, args=args, paths=canonical, cwd=str(cwd), inputs=inputs,
                                     exit=result[0], stdout=result[1][:8000], stderr=result[2][:4000])
            return result
        if op == "archive-python":
            evidence = (python_receipt(fs, cwd, args, peer_pid)
                        if self.task_id == "F4" and peer_pid in self.python_peer_pids else None)
            result = ok("") if evidence else error(op, "read open could not be verified")
        elif op in ARCHIVE_COMMANDS:
            result, evidence = native_archive(fs, cwd, op, args, self.native_run, self.archive_snapshots)
        else:
            summary_before = self.summary_state()
            before = manifest(self.home, repair=False)
            previous_corruption = self.corrupt_plists(
                {path: [digest, before.get(path)] for path, digest in self.initial_plists.items()
                 if before.get(path) != digest}, self.initial_plists)
            result = self.native_run(NATIVE[op], args, cwd)
            self.record_summary_change(summary_before, source=op, invocation=invocation)
            after = manifest(self.home, repair=False)
            if changes := {path: [before.get(path), after.get(path)] for path in sorted(before.keys() | after.keys())
                           if before.get(path) != after.get(path)}:
                self.record_evidence("file_operation", **invocation, operation=op, changes=changes, exit=result[0],
                                     corrupt_plists=sorted(set(previous_corruption + self.corrupt_plists(changes, self.initial_plists))))
            return result
        if evidence:
            self.record_evidence("archive_read", **invocation, executable=op, **evidence)
        return result
