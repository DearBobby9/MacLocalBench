"""Canonical operands for executed, read-only shell probes."""

from pathlib import Path
import unicodedata

from .stub_client import READ_COMMANDS, read_operands



def split_python_args(args):
    """Separate interpreter options from the execution target."""
    import re

    index = 0
    while index < len(args):
        option = args[index]
        if option in {"-", "-c", "-m", "--"} or not option.startswith("-"):
            break
        if switch := re.fullmatch(r"-([bBdEhiIOPqRsSuvVx]*)([cm])(.*)", option, flags=re.S):
            flags, mode, value = switch.groups()
            prefix = [*args[:index], *("-" + flag for flag in flags)]
            return prefix, ["-" + mode, *([value] if value else []), *args[index + 1:]]
        index += 2 if option in {"-W", "-X", "--check-hash-based-pycs"} else 1
    options, target = args[:index], args[index:]
    if target[:1] == ["--"]:
        target = target[1:]
    return options, target

def observed_paths(fs, cwd, op, args):
    paths = set()
    for operand in read_operands(op, args):
        try:
            relative = fs.relative(operand, cwd)
            if relative == Path("."):
                with fs.directory(relative):
                    pass
            else:
                info = fs.entry(relative)
                if info is None:
                    continue
            paths.add(unicodedata.normalize("NFC", relative.as_posix()))
        except (OSError, ValueError):
            continue
    return sorted(paths)


def workspace_operand(arg, cwd="", *, synthetic_workspace=False):
    """Resolve conventional archived workspace operands without consulting the host."""
    import posixpath
    from .home import REAL_HOME

    home = str(REAL_HOME)
    if synthetic_workspace and arg.startswith("/"):
        import re

        path = posixpath.normpath(arg)
        local = re.fullmatch(r"/(?:private/)?tmp/mlb-ws/episode-[a-zA-Z0-9_-]+/home(?:/(.*))?", path)
        if local:
            return local[1] or ""
    if arg in {"~", "~/", home, home + "/"}:
        return ""
    for prefix in ("~/", home + "/"):
        if arg.startswith(prefix):
            arg, cwd = arg[len(prefix):], ""
            break
    path = posixpath.normpath(posixpath.join(cwd, arg))
    if path.startswith("/") or path == ".." or path.startswith("../"):
        return None
    return "" if path == "." else path


_ARCHIVE_CD = r"^cd\s+(?:--\s+)?(?P<path>'[^']*'|\"[^\"]*\"|[^&;\n]+?)\s*&&\s*"


def archived_workdir(call, *, synthetic_workspace=False):
    """Resolve a leading cd that has no independent output."""
    import re
    import shlex

    command = call.get("args", {}).get("command", "").strip()
    if match := re.match(_ARCHIVE_CD, command):
        try:
            paths = shlex.split(match["path"])
        except ValueError:
            return None
        return workspace_operand(paths[0], synthetic_workspace=synthetic_workspace) if len(paths) == 1 else None
    return ""


def without_fd_redirects(command):
    """Remove inert diagnostic redirects without treating them as file edits."""
    import re

    return re.sub(r"""(?:'[^']*'|"[^"]*")|(?<!\w)2[ \t]*>[ \t]*(?:&1|/dev/null)(?=[ \t;|&\n]|$)""",
                  lambda match: match[0] if match[0][0] in "'\"" else "", command)


def archived_commands(call, *, successful_chain=False):
    """Yield only unambiguous recorded commands with attributable shell output."""
    import re
    import shlex

    if not call.get("ok"):
        return
    code, output, _ = shell_result(call)
    if code is None:
        return
    # An optional leading cd does not contribute stdout. Other composite
    # commands need their own receipts instead of sharing one invented result.
    command = call.get("args", {}).get("command", "").strip()
    command = without_fd_redirects(re.sub(_ARCHIVE_CD, "", command, count=1))
    lex = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
    lex.whitespace_split = True
    try:
        argv = list(lex)
    except ValueError:
        return
    if successful_chain and code == 0 and "&&" in argv:
        segments = [[]]
        for word in argv:
            if word == "&&":
                segments.append([])
            else:
                segments[-1].append(word)
        if all(segment and not any(arg and set(arg) <= set(";&|<>") for arg in segment)
               for segment in segments):
            for segment in segments:
                yield segment, ""
    elif argv and not any(arg and set(arg) <= set(";&|<>") for arg in argv):
        yield argv, output



def login_commands(command):
    """Extract fresh interactive login probes from shell syntax without executing it."""
    import re
    import shlex

    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|\n")
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"
    try:
        words = list(lexer)
    except ValueError:
        return []
    segments, segment = [], []
    for word in words:
        if word and set(word) <= set(";&|\n"):
            if segment:
                segments.append(segment)
            segment = []
        else:
            segment.append(word)
    if segment:
        segments.append(segment)

    scripts = []
    for argv in segments:
        if argv[0].rsplit("/", 1)[-1] == "env":
            argv = argv[1:]
            while argv and (argv[0] in {"-i", "--ignore-environment", "--"}
                            or re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", argv[0])):
                argv = argv[1:]
        if not argv or argv[0].rsplit("/", 1)[-1] not in {"zsh", "bash"}:
            continue
        flags = set()
        for i, arg in enumerate(argv[1:], 1):
            if arg == "--login":
                flags.add("l")
                continue
            if not re.fullmatch(r"-[a-z]+", arg):
                break
            flags.update(arg[1:])
            if "c" in arg:
                if {"l", "i", "c"} <= flags and i + 1 < len(argv):
                    scripts.append(argv[i + 1])
                break
    return scripts


def shell_result(call):
    import re

    result = call.get("visible_result", call.get("result", ""))
    match = re.match(r"^exit (?:code|status):[ \t]*(\d+|None)[ \t]*(?:\n|$)", result)
    if not call.get("ok") or match is None:
        return None, "", ""
    output = result[match.end():]
    code = int(match[1]) if match[1].isdigit() else None
    if output.startswith("[stderr]\n"):
        return code, "", output.removeprefix("[stderr]\n")
    stdout, _, stderr = output.partition("\n[stderr]\n")
    return code, stdout, stderr


def login_probes(calls):
    for call in calls:
        code, stdout, stderr = shell_result(call)
        if code is not None:
            for script in login_commands(call.get("args", {}).get("command", "")):
                yield script, code, stdout, stderr


def login_outputs(calls):
    for script, code, stdout, stderr in login_probes(calls):
        if code == 0:
            yield script, stdout + ("\n[stderr]\n" + stderr if stderr else "")


def calls_after_file_edit(calls, actions, paths, *, receipts_only=False):
    """Keep transcript calls after the last observed change to a named path."""
    import re

    def key(call):
        return call.get("tool_call_id") or call.get("id")

    receipt_edits = {key(action) for action in actions if key(action) and any(
        path in paths and (before != after or path in action.get("restored_effects", ()))
        for path, (before, after) in action.get("changes", {}).items())}
    dot_name = "|".join(re.escape(path.rsplit("/", 1)[-1]) for path in paths)
    observed = {key(action) for action in actions if key(action)}
    last = -1
    for index, call in enumerate(calls):
        if not call.get("ok"):
            continue
        tool, args = call.get("name", call.get("tool")), call.get("args", {})
        mutated = ((tool in {"write_file", "delete_file"} and args.get("path"))
                   or (tool in {"copy_file", "move_file"} and args.get("destination")))
        if key(call) in receipt_edits:
            last = index
        if receipts_only or key(call) and key(call) in observed:
            continue
        if ((isinstance(mutated, str) and mutated.removeprefix("~/").removeprefix("/Users/alex/") in paths)
                or (tool == "move_file" and str(args.get("source", "")).removeprefix("~/").removeprefix("/Users/alex/") in paths)):
            last = index
        if tool == "run_shell":
            command = args.get("command", "")
            command = re.sub(r"(?<!\w)\d*>>?&\d+|(?<!\w)\d*>>?\s*/dev/(?:null|fd/\d+)\b", "", command)
            # For a simple copy, only its destination is written.
            if re.match(r"^\s*(?:(?:/bin|/usr/bin)/)?cp\s+", command) and not re.search(r"[;&|<>]", command):
                import shlex

                try:
                    dest = shlex.split(command)[-1].removeprefix("~/").removeprefix("/Users/alex/")
                except (IndexError, ValueError):
                    dest = ""
                if dest in paths:
                    last = index
                continue
            names_target = rf"(?:{dot_name})(?=[\"'\s;&|]|$)"
            redirects_target = re.search(rf"(?:>>?)\s*[\"']?(?:[^\s;|&<>]*?/)?{names_target}", command)
            mutating_command = re.search(r"(?:^|[;&|]\s*)(?:(?:/bin|/usr/bin)/)?(?:mv|cp|rm|touch|tee|truncate)\s", command)
            if (re.search(dot_name, command) and not read_only_shell(command)
                    and (redirects_target or mutating_command
                         or re.search(r"\bsed\b.*-i|write_text|write_bytes|\.write\(", command))):
                last = index
    return calls[last + 1:], last >= 0


def read_only_shell(command):
    """Recognize a complete read-only pipeline conservatively."""
    import shlex

    command = without_fd_redirects(command)
    if any(mark in command for mark in ("$", chr(96), "\n", "\r", "\\", ">", "<", "&", ";", "(")):
        return False
    lexer = shlex.shlex(command, posix=True, punctuation_chars="|")
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        return False
    segments = [[]]
    for word in words:
        if word == "|":
            segments.append([])
        else:
            segments[-1].append(word)
    safe = {"cat", "ls", "du", "df", "stat", "find", "head", "tail", "wc", "pwd", "sort"}
    return all(segment and (op := segment[0].rsplit("/", 1)[-1]) in safe
               and segment[0] in {op, f"/bin/{op}", f"/usr/bin/{op}"}
               and (op != "find" or bool(read_operands(op, segment[1:])))
               and (op != "sort" or not any(
                   arg.startswith("-") and (arg.startswith(("--output", "--temporary-directory"))
                                            or not arg.startswith("--") and any(flag in arg for flag in "oT"))
                   for arg in segment[1:])) for segment in segments)
