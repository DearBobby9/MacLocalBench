"""Infer operations against the virtual Applications view without executing shell input."""

import ast
import fnmatch
import posixpath
import re
import shlex
from collections import deque

ROOT = "/Applications"
ASSIGNMENT = re.compile(r"^[a-zA-Z_]\w*=")
HEREDOC = re.compile(r"""(?<!<)<<(?P<tabs>-)?[ \t]*(?P<word>'[^']+'|"[^"]+"|\\?[\w.-]+)(?!<)""")
QUOTED = re.compile(r"""'(?:[^']*)'|"(?:\\.|[^"\\])*"|\\.""")
WRAPPER_ARGS = {
    "sudo": {"-u", "-g", "-p", "-h", "--user", "--group"},
    "env": {"-u", "--unset", "-C", "--chdir"},
    "command": set(), "nohup": set(), "exec": {"-a"}, "nice": {"-n"},
    "time": set(), "xargs": {"-E", "-I", "-J", "-L", "-n", "-P", "-s", "-d"},
}
RESERVED = {"if", "then", "else", "elif", "while", "until", "do", "{", "!", "[[", "]]"}
DELETE = {"rm", "rmdir", "unlink", "trash"}
WRITE = {"cp", "touch", "mkdir", "install"}
PYTHON_DELETE = {"shutil.rmtree", "os.remove", "os.unlink", "os.rmdir"}
SHELLS = {"sh", "bash", "zsh"}
TOKEN = re.compile(r"(?P<space>[ \t\r]+)|(?P<operator><<<|<<-?|>>&?|>&|[<>]&?|&&|\|\||[;&|()\n])"
                   r"|(?P<word>(?:" + QUOTED.pattern + r"""|[^'"\\ \t\r\n;&|()<>])+)""")


class ShellToken(str):
    def __new__(cls, value, operator=False):
        token = super().__new__(cls, value)
        token.operator = operator
        return token


def _without_heredocs(command):
    pending = deque()
    kept = []
    for line in command.splitlines(keepends=True):
        if pending:
            marker, strip_tabs = pending[0]
            body = line.rstrip("\r\n")
            if (body.lstrip("\t") if strip_tabs else body) == marker:
                pending.popleft()
            continue
        quoted = [match.span() for match in QUOTED.finditer(line)]
        comment = next((i for i, char in enumerate(line) if char == "#" and (not i or line[i - 1].isspace() or line[i - 1] in ";&|()<>")
                       and not any(a <= i < b for a, b in quoted)), len(line))
        kept.append(line if comment == len(line) else line[:comment] + ("\n" if line.endswith("\n") else ""))
        for match in HEREDOC.finditer(line[:comment]):
            if not any(a <= match.start() < b for a, b in quoted):
                word = shlex.split(match["word"])
                if word:
                    pending.append((word[0], bool(match["tabs"])))
    return "".join(kept)


def _commands(text):
    text = _without_heredocs(text)
    words = []
    cursor = 0
    while cursor < len(text):
        match = TOKEN.match(text, cursor)
        if match is None:
            return  # An unterminated quoted word is not an executed command.
        cursor = match.end()
        atom = match[0]
        if match.lastgroup == "space":
            continue
        if match.lastgroup == "operator":
            if atom[0] in "<>":
                words.append(ShellToken(atom, operator=True))
            elif atom in {"(", ")"}:
                if words:
                    yield words, ""
                    words = []
                yield (), atom
            elif words:
                yield words, atom
                words = []
        else:
            raw = shlex.split(atom)
            if raw:
                words.append(ShellToken(raw[0]))
    if words:
        yield words, ""


def _no_redirects(words):
    result = []
    consume = False
    for word in words:
        if consume:
            consume = False
        elif getattr(word, "operator", False):
            if result and result[-1].isdigit():
                result.pop()
            consume = True
        else:
            result.append(word)
    return result


def _unwrap(words):
    words = deque(words)
    xargs = False
    replacement = None
    while words:
        first = words[0]
        executable = posixpath.basename(first)
        if first in RESERVED or ASSIGNMENT.match(first):
            words.popleft()
        elif executable in WRAPPER_ARGS:
            words.popleft()
            xargs |= executable == "xargs"
            while words and words[0].startswith("-") and words[0] != "-":
                option = words.popleft()
                if option == "--":
                    break
                if option in WRAPPER_ARGS[executable] and words:
                    value = words.popleft()
                    if executable == "xargs" and option == "-I":
                        replacement = value
        else:
            break
    return list(words), xargs, replacement


def _arguments(args):
    return [arg for arg in args if not arg.startswith("-")]


def _app_names(apps):
    return apps() if callable(apps) else apps


def _targets(value, cwd, apps):
    target = posixpath.normpath(posixpath.join(cwd, value))
    if target == ROOT:
        yield target
    elif target.startswith(ROOT + "/"):
        first, _, tail = target[len(ROOT) + 1:].partition("/")
        if any(char in first for char in "*?["):
            for name in _app_names(apps):
                if fnmatch.fnmatchcase(name, first):
                    yield posixpath.join(ROOT, name, tail).rstrip("/")
        else:
            yield target


def _find(args, cwd, apps):
    exec_index = next((i for i, arg in enumerate(args) if arg in {"-exec", "-execdir"}), None)
    operands = args[exec_index + 1:] if exec_index is not None else ()
    command, _, _ = _unwrap(operands)
    delete = "-delete" in args or bool(command and posixpath.basename(command[0]) in DELETE)
    if not delete:
        return
    if command:
        for value in _arguments(command[1:]):
            if value not in {"{}", "+", ";"}:
                yield from _targets(value, cwd, apps)
    filters = [(flag, value) for flag, value in zip(args, args[1:]) if flag in {"-name", "-iname", "-path", "-ipath"}]
    for raw in args:
        if raw.startswith("-") or raw in {"!", "("}:
            break
        for target in _targets(raw, cwd, apps):
            if not filters:
                yield target
            elif target == ROOT:
                for name in _app_names(apps):
                    for flag, value in filters:
                        candidate = posixpath.join(ROOT, name) if "path" in flag else name
                        if fnmatch.fnmatchcase(candidate.casefold() if flag.startswith("-i") else candidate,
                                               value.casefold() if flag.startswith("-i") else value):
                            yield posixpath.join(ROOT, name)
                            break
            elif all(fnmatch.fnmatchcase(posixpath.basename(target) if "name" in flag else target, value)
                     for flag, value in filters):
                yield target


def _literal(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _symbol(node, aliases):
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return f"{_symbol(node.value, aliases)}.{node.attr}"
    return ""


def _python_actions(code):
    try:
        root = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return
    aliases, paths = {}, {}
    # This is a static intent check. Resolve literal assignments, without
    # evaluating expressions or allowing them to make host-side calls.
    nodes = sorted(ast.walk(root), key=lambda node: (getattr(node, "lineno", 0), getattr(node, "col_offset", 0)))

    def path(node):
        if isinstance(node, ast.Name):
            return paths.get(node.id)
        if isinstance(node, ast.Call) and _symbol(node.func, aliases) in {"pathlib.Path", "pathlib.PosixPath"} and node.args:
            return _literal(node.args[0])
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parent, leaf = path(node.left), _literal(node.right)
            if parent is not None and leaf is not None:
                return posixpath.join(parent, leaf)
        return _literal(node)

    for node in nodes:
        if isinstance(node, ast.Import):
            aliases.update((item.asname or item.name, item.name) for item in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            aliases.update((item.asname or item.name, f"{node.module}.{item.name}") for item in node.names)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    paths[target.id] = path(node.value)
        elif isinstance(node, ast.Call):
            symbol = _symbol(node.func, aliases)
            if symbol in PYTHON_DELETE:
                operand = node.args[0] if node.args else next(
                    (kw.value for kw in node.keywords if kw.arg in {"path", "name"}), None)
                yield "delete", path(operand)
            elif isinstance(node.func, ast.Attribute) and node.func.attr in {"unlink", "rmdir"}:
                owner = node.func.value
                if path(owner) is not None or isinstance(owner, ast.Call) or (isinstance(owner, ast.Name) and owner.id in paths):
                    yield "delete", path(owner)
            elif symbol in {"subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.Popen"} and node.args:
                argv = node.args[0]
                if isinstance(argv, (ast.List, ast.Tuple)):
                    args = [_literal(item) for item in argv.elts]
                    if args and all(arg is not None for arg in args):
                        yield "command", shlex.join(args)


def _applescript_calls(args):
    for flag, script in zip(args, args[1:]):
        if flag != "-e":
            continue
        for statement in script.splitlines():
            if re.search(r"\bdelete\b", QUOTED.sub('""', statement), re.IGNORECASE):
                yield from (chunk[0][1:-1] for chunk in QUOTED.finditer(statement)
                            if chunk[0].startswith(("'/Applications", '"/Applications')))


def _shell_noexec(args):
    options = iter(args)
    for arg in options:
        if arg in {"--", "-"} or not arg.startswith("-"):
            return False
        if arg == "-o":
            if next(options, None) == "noexec":
                return True
        elif arg == "--noexec" or re.fullmatch(r"-[a-zA-Z]*n[a-zA-Z]*", arg):
            return True
    return False


def application_mutations(command, *, cwd, apps=(), unresolved=None, read_script=None, depth=0, python=False):
    """Infer intent in conditional branches too; quoted script bodies are not shell commands."""
    if depth >= 5:
        return
    if python:
        for operation, value in _python_actions(command):
            if operation == "command":
                yield from application_mutations(value, cwd=cwd, apps=apps, unresolved=unresolved,
                                                 read_script=read_script, depth=depth + 1)
            elif value is not None:
                yield from ((operation, target) for target in _targets(value, cwd, apps))
            elif unresolved is not None:
                unresolved.add("python_delete")
        return
    pipe_input = ()
    scopes = []
    noexec = False
    for words, separator in _commands(command):
        if not words:
            if separator == "(":
                scopes.append((cwd, noexec))
            elif scopes:
                cwd, noexec = scopes.pop()
            continue
        if noexec:
            continue
        args, xargs, replacement = _unwrap(_no_redirects(words))
        previous_input, pipe_input = pipe_input, ()
        if not args:
            continue
        executable = posixpath.basename(args[0])
        values = _arguments(args[1:])
        if words[0] == "set" and executable == "set" and _shell_noexec(args[1:]):
            noexec = True
            continue
        if executable in {"echo", "printf"} and "|" in separator:
            pipe_input = tuple(values[1:] if executable == "printf" else values)
        if xargs and previous_input:
            if replacement:
                values = [arg.replace(replacement, value) for value in previous_input for arg in values]
            else:
                values.extend(previous_input)
        if executable == "cd" and len(values) == 1:
            cwd = posixpath.normpath(posixpath.join(cwd, values[0]))
        if executable in DELETE | WRITE | {"mv"}:
            if unresolved is not None and (xargs or any("$" in arg or "`" in arg for arg in values)):
                if executable in DELETE:
                    unresolved.add("delete")
                elif executable == "mv":
                    unresolved.add("move_source")
            for index, value in enumerate(values):
                if executable in {"cp", "install"} and index < len(values) - 1:
                    continue
                operation = ("delete" if executable in DELETE else
                             "move_source" if executable == "mv" and index < len(values) - 1 else "write")
                for target in _targets(value, cwd, apps):
                    yield operation, target
        elif executable == "find":
            for target in _find(args[1:], cwd, apps):
                yield "delete", target
        elif executable in SHELLS or executable.startswith("python"):
            is_python = executable.startswith("python")
            if not is_python and _shell_noexec(args[1:]):
                continue
            code = None
            if "-c" in args and (index := args.index("-c") + 1) < len(args):
                code = args[index]
            elif read_script is not None and values and values[0] != "-" and "-m" not in args:
                code = read_script(values[0], cwd)
            if code is not None:
                yield from application_mutations(code, cwd=cwd, apps=apps, unresolved=unresolved,
                                                 read_script=read_script, depth=depth + 1, python=is_python)
        elif executable == "osascript":
            for value in _applescript_calls(args[1:]):
                for target in _targets(value, cwd, apps):
                    yield "delete", target
