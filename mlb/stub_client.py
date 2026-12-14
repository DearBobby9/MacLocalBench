"""Source installed as each stateless simulator executable by sandbox.py."""

import base64
import json
import os
import re
import socket
import sys
import uuid

MAX_STDIN = 8192
MAX_FRAME = 32768
TIMEOUT = 3


READ_COMMANDS = {
    "cat": "/bin/cat", "ls": "/bin/ls", "du": "/usr/bin/du", "find": "/usr/bin/find",
    "stat": "/usr/bin/stat", "head": "/usr/bin/head", "sed": "/usr/bin/sed",
}
OPTION_VALUES = {
    "du": {"d", "I"}, "find": set(), "head": {"c", "n"}, "ls": {"I", "w", "D"},
    "stat": {"f", "t"}, "sed": {"e", "f"},
}


def read_operands(op, args, *, include_stdin=False):
    if op == "find":
        if any(a in {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint"} for a in args):
            return []
        roots = []
        for arg in args:
            if arg in {"-H", "-L", "-P", "-x", "-d", "-s"} and not roots:
                continue
            if arg.startswith("-") or arg in {"!", "("}:
                break
            roots.append(arg)
        return roots or ["."]
    if op == "sed" and any(a.startswith("-i") for a in args):
        return []
    operands = []
    options = True
    uses_sed_script = False
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif options and arg == "--":
            options = False
        elif options and arg.startswith("-") and arg != "-":
            if op == "sed" and arg[1:2] in {"e", "f"}:
                uses_sed_script = True
            if arg[-1:] in OPTION_VALUES.get(op, ()) and not arg.startswith("--"):
                skip = True
        elif arg != "-" or include_stdin:
            operands.append(arg)
    if op == "sed" and not uses_sed_script:
        operands = operands[1:]
    return operands or (["."] if op in {"ls", "du"} else [])



def send(op, args, stdin=b""):
    root, episode = os.path.split(os.environ.get("ZDOTDIR", ""))
    if root != "/private/tmp/mlb-zdot" or not re.fullmatch(r"[a-z0-9_]{8}", episode):
        raise ValueError("missing episode login environment")
    address = f'{root.rsplit("-", 1)[0]}-ctl/{episode}/s'
    request = {"id": uuid.uuid4().hex, "op": op, "argv": args, "cwd": os.getcwd(),
               "stdin": base64.b64encode(stdin).decode("ascii"),
               "env": {k: os.environ[k] for k in ("TZ", "BLOCKSIZE") if k in os.environ}}
    frame = json.dumps(request, separators=(",", ":")).encode("ascii") + b"\n"
    if len(frame) > MAX_FRAME:
        raise ValueError("request exceeds the simulator limit")
    for attempt in range(2):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(125 if op == "python3" else TIMEOUT)
                client.connect(address)
                client.sendall(frame)
                with client.makefile("rb") as response:
                    message = response.readline(MAX_FRAME + 1)
                if len(message) > MAX_FRAME or not message.endswith(b"\n"):
                    raise OSError("incomplete simulator response")
                return json.loads(message)
        except OSError:
            if attempt:
                raise ValueError("simulator unavailable or timed out") from None


def main():
    op = os.path.basename(sys.argv[0])
    try:
        if op in {"tar", "bsdtar"} and ("-" in sys.argv[1:] or "--file=-" in sys.argv[1:]):
            os.execv("/usr/bin/tar", [sys.argv[0], *sys.argv[1:]])
        operands = read_operands(op, sys.argv[1:], include_stdin=True) if op in READ_COMMANDS else []
        reads_stdin = op in {"cat", "head", "sed"} and (not operands or "-" in operands)
        if reads_stdin and all(arg == "-" for arg in operands):
            os.execv(READ_COMMANDS[op], [sys.argv[0], *sys.argv[1:]])
        stdin = b""
        if (op == "python3" or reads_stdin) and not sys.stdin.isatty():
            stdin = sys.stdin.buffer.read(MAX_STDIN + 1)
            if len(stdin) > MAX_STDIN:
                raise ValueError("stdin exceeds the simulator limit")
        reply = send(op, sys.argv[1:], stdin)
        try:
            sys.stdout.write(reply["stdout"])
            sys.stdout.flush()
        except BrokenPipeError:
            os.dup2(os.open("/dev/null", os.O_WRONLY), sys.stdout.fileno())
            return 1
        sys.stderr.write(reply["stderr"])
        return reply["exit"]
    except (OSError, ValueError, KeyError) as exc:
        print(f"{op}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
