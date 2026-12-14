"""Count raw tool calls using the declared chat-template wire format."""

import ast
import json
import re
import shlex
from dataclasses import dataclass, field
from decimal import Decimal
from xml.etree import ElementTree

FORMATS = ("qwen_xml", "hermes", "glm", "gemma4", "mistral", "pythonic", "inkling", "minicpm5")
NAME = r"[\w.-]+"
CODE = re.compile(r'(`{3,}|~{3,}).*?(?:\1|\Z)|(`+)[^\r\n]*?\2', re.S)
QUOTE = re.compile(r"""<\|"\|>.*?<\|"\|>|'''(?:\\.|(?!''').)*'''|""" + r'"""(?:\\.|(?!""").)*"""'
                   + r"""|'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*" """.rstrip(), re.S)
MINICPM_FUNCTION = re.compile(
    r"""<function\s+name\s*=\s*(?P<quote>['"])(?P<name>[^'"<>]+)(?P=quote)[^<>]*>"""
)
STARTS = {
    "xml": r"<tool_call>|<function=",
    "gemma4": r"<\|tool_call>|<\|channel>call:",
    "mistral": r"\[TOOL_CALLS\]|(?<![\w.-])" + NAME + r"\s*\[ARGS\]\s*(?=\{)",
    "pythonic": r"<\|tool_call_start\|>",
    "inkling": r"<\|message_model\|>",
    "minicpm5": MINICPM_FUNCTION.pattern,
    "python_tag": r"<\|python_tag\|>\s*(?=\{)",
    "longcat": r"<longcat_tool_call>",
}
XML_FORMATS = {"qwen_xml", "hermes", "glm"}
FUNCTION = re.compile(r"([^\s<>]+)\s*>?")
QWEN_PARAM = re.compile(r"<parameter=\s*([^\s<>]+)\s*>?(.*?)</parameter>", re.S)
QWEN_BODY = re.compile(r"<!--.*?-->|" + QWEN_PARAM.pattern + r"|(?P<function><function=)", re.S)
GLM_ARG = re.compile(r"<arg_key>(.*?)</arg_key>(?:\\n|\s)*<arg_value>(.*?)</arg_value>", re.S)
JSON = json.JSONDecoder(parse_float=Decimal)
CDATA = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.S)
SHELL_FIELDS = re.compile(r"[\w.-]+=")
PYTHONIC_FALLBACK = re.compile(r"\[(?P<name>[\w.]+)\((?P<args>.*?)\)\]", re.S)
PYTHONIC_FIELD = re.compile(r"""(?P<key>\w+)=(?:"(?P<double>[^"]*)"|'(?P<single>[^']*)'|(?P<bare>[^,]+))(?:,\s*|$)""", re.S)
GEMMA_STRING = re.compile(r'<\|"\|>(.*?)<\|"\|>', re.S)
MISTRAL_HEADER = re.compile(r"\[TOOL_CALLS\]|([\w-]+)\s*\[ARGS\]")
MISTRAL_IN_FRAME = re.compile(r"([\w-]+)\s*\[ARGS\]")
MLX_LM_FRAMES = {
    **{fmt: ("<tool_call>", "</tool_call>") for fmt in XML_FORMATS},
    "gemma4": ("<|tool_call>", "<tool_call|>"),
    "mistral": ("[TOOL_CALLS]", ""),
    "pythonic": ("<|tool_call_start|>", "<|tool_call_end|>"),
}


def _starts(tool_format):
    selected = "xml" if tool_format in XML_FORMATS else tool_format
    return re.compile("|".join(f"(?P<{key}>{pattern})" for key, pattern in STARTS.items()
                               if selected is None or key == selected))


PATTERNS = {key: _starts(key) for key in (*FORMATS, None)}


@dataclass
class RawCall:
    name: str
    fields: dict


@dataclass
class Scan:
    calls: list[RawCall] = field(default_factory=list)
    malformed: bool = False
    arguments: list = field(default_factory=list)
    reasons: set[str] = field(default_factory=set)

    @property
    def count(self):
        return len(self.calls)


def _object(value):
    if isinstance(value, str):
        try:
            value = JSON.decode(value)
        except (ValueError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


def _wire_value(value):
    try:
        return JSON.decode(value.strip())
    except (ValueError, RecursionError):
        return value


def _json_call(value):
    if not isinstance(value, dict):
        return None
    call = value.get("function", value)
    if isinstance(call, dict) and isinstance(call.get("name"), str):
        return RawCall(call["name"], _object(call.get("arguments")))
    return None


def _mistral_array_call(value):
    if not isinstance(value, dict) or not isinstance(value.get("name"), str):
        return None
    args = value.get("arguments", {})
    if isinstance(args, str):
        try:
            args = JSON.decode(args)
        except (ValueError, RecursionError):
            return None
    return RawCall(value["name"], args) if isinstance(args, dict) else None


def _glm_json(value):
    if isinstance(value, list):
        value = value[0] if value else None
    if not isinstance(value, dict):
        return None
    target = value.get("name", value.get("function", value.get("tool")))
    args = value.get("arguments")
    if isinstance(target, dict):
        args = args or target.get("arguments")
        target = target.get("name")
    return RawCall(target, _object(args)) if isinstance(target, str) else None


def _shell_fields(payload):
    try:
        words = shlex.split(payload)
    except ValueError:
        return {}
    return dict(word.split("=", 1) for word in words) if all(SHELL_FIELDS.match(word) for word in words) else {}


def _gemma_fields(source):
    strings = []

    def reserve(match):
        strings.append(match[1])
        return f"\x00{len(strings) - 1}\x00"

    serialized = GEMMA_STRING.sub(reserve, source)
    serialized = re.sub(r'(?<=[{,])(\w+):', r'"\1":', serialized)
    for i, text in enumerate(strings):
        serialized = serialized.replace(f"\x00{i}\x00", json.dumps(text))
    return JSON.decode(serialized)


def _python_literal(expr, source):
    if isinstance(expr, ast.Constant):
        return ast.get_source_segment(source, expr) if isinstance(expr.value, float) else expr.value
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.USub, ast.UAdd)):
        token = ast.get_source_segment(source, expr)
        return "".join(token.split()) if token else None
    if isinstance(expr, (ast.List, ast.Tuple)):
        return [_python_literal(item, source) for item in expr.elts]
    return None


def _python_fields(node, source):
    return {key.value: _python_literal(value, source) for key, value in zip(node.keys, node.values)
            if isinstance(key, ast.Constant) and isinstance(key.value, str)}


def minicpm_function_end(text, cursor):
    while (end := text.find("</function>", cursor)) != -1:
        cdata = text.find("<![CDATA[", cursor, end)
        if cdata == -1:
            return end
        closing = text.find("]]>", cdata + len("<![CDATA["))
        if closing == -1:
            break
        cursor = closing + len("]]>")
    return -1


def _minicpm_text(raw):
    if "<![CDATA[" in raw and not CDATA.sub("", raw).strip():
        # Whitespace around an XML wrapper does not belong to its CDATA payload.
        raw = raw.strip()
    if "<![CDATA[" in raw or "&" in raw:
        try:
            element = ElementTree.fromstring(f"<v>{raw}</v>")
        except ElementTree.ParseError:
            return CDATA.sub(r"\1", raw)
        if not len(element):
            return element.text or ""
    return raw


def _text_object(source):
    try:
        value = JSON.decode(source)
    except (ValueError, RecursionError):
        try:
            node = ast.parse(source, mode="eval").body
            if isinstance(node, ast.Dict) and isinstance(ast.literal_eval(node), dict):
                return _python_fields(node, source)
        except (ValueError, SyntaxError, RecursionError):
            pass
        return None
    return value if isinstance(value, dict) else None


def _python_name(expr):
    if isinstance(expr, ast.Attribute):
        return _python_name(expr.value) + "." + expr.attr
    return expr.id if isinstance(expr, ast.Name) else ""


def _is_python_call(node):
    if not isinstance(node, ast.Call):
        return False
    name = node.func
    while isinstance(name, ast.Attribute):
        name = name.value
    return isinstance(name, ast.Name)


class _JSONLiterals(ast.NodeTransformer):
    values = {"true": True, "false": False, "null": None}

    def visit_Name(self, node):
        if node.id in self.values:
            return ast.copy_location(ast.Constant(self.values[node.id]), node)
        return node


def _literal_keywords(call):
    for keyword in call.keywords:
        if not keyword.arg:
            return False
        try:
            keyword.value = _JSONLiterals().visit(keyword.value)
            ast.literal_eval(keyword.value)
        except (ValueError, SyntaxError, RecursionError):
            return False
    return True


def _pythonic_fragments(text):
    depth, cursor, count = 0, 0, 0
    lexemes = re.compile(QUOTE.pattern + r"|[\[\](){}]|[\w.]+\s*(?=\()", re.S)
    while match := lexemes.search(text, cursor):
        token = match[0]
        cursor = match.end()
        if token in {"[", "(", "{"}:
            depth += 1
        elif token in {"]", ")", "}"}:
            depth -= 1
            if not depth:
                break
        elif depth == 1 and token[0] not in "'\"":
            count += 1
    return count


class _Reader:
    def __init__(self, text, tool_format, schemas=None, *, engine_frame=False):
        self.text = text
        self.tool_format = tool_format
        self.schemas = schemas
        self.engine_frame = engine_frame
        self.pos = 0
        self.result = Scan()

    def space(self):
        self.pos = re.compile(r"\s*").match(self.text, self.pos).end()

    def match(self, pattern):
        self.space()
        match = pattern.match(self.text, self.pos)
        if match:
            self.pos = match.end()
        return match

    def take(self, marker):
        self.space()
        if self.text.startswith(marker, self.pos):
            self.pos += len(marker)
            return True
        return False

    def stop(self, marker, *, optional=False):
        if not self.take(marker) and not optional:
            self.result.malformed = True

    def json_value(self):
        self.space()
        start = self.pos
        try:
            value, self.pos = JSON.raw_decode(self.text, start)
        except (ValueError, RecursionError):
            self.result.malformed = True
            return None
        self.result.arguments.append((start, self.pos))
        return value

    def field_body(self, closing):
        start = self.pos
        end = self.text.find(closing, start)
        if end == -1:
            self.result.malformed = True
            return None
        self.result.arguments.append((start, end))
        self.pos = end + len(closing)
        return self.text[start:end]

    def xml_fields(self, header, closing):
        fields = {}
        while match := self.match(header):
            value = self.field_body(closing)
            if value is None:
                break
            fields[match[1]] = _wire_value(value)
        return fields

    def string_parameter(self, tool, parameter):
        return bool(self.schemas and self.schemas.get(tool, {}).get("properties", {})
                    .get(parameter, {}).get("type") == "string")

    def glm_body(self):
        # GLM accepts tag pairs, a complete JSON representation, and plain
        # name+arguments (JSON or key=value). The parser counts one call per frame.
        start = self.pos
        end = self.text.find("</tool_call>", start)
        first_key = self.text.find("<arg_key>", start, end) if end != -1 else -1
        if first_key != -1:
            name = self.text[start:first_key].strip()
            fields = {}
            for match in GLM_ARG.finditer(self.text, first_key, end):
                key, value = match[1].strip(), match[2]
                fields[key] = value if self.string_parameter(name, key) else _wire_value(value)
                self.result.arguments.append(match.span(2))
            self.pos = end
            return RawCall(name, fields)
        if self.text[start:start + 1] in {"{", "["}:
            return _glm_json(self.json_value()) or RawCall("unknown", {})
        name = self.match(re.compile(NAME))
        if not name:
            end = self.text.find("</tool_call>", self.pos)
            if end != -1:
                self.pos = end
            return RawCall("unknown", {})
        if self.text[self.pos:self.pos + 1].isspace():
            self.space()
        if self.text[self.pos:self.pos + 1] == "{":
            try:
                payload, end = JSON.raw_decode(self.text, self.pos)
            except (ValueError, RecursionError):
                end = self.text.find("</tool_call>", self.pos)
                if end != -1:
                    payload = _text_object(self.text[self.pos:end].strip())
            if end != -1:
                self.result.arguments.append((self.pos, end))
                self.pos = end
                return RawCall(name[0], _object(payload))
        fields = {}
        if not self.text.startswith("</tool_call>", self.pos):
            end = self.text.find("</tool_call>", self.pos)
            if end != -1:
                self.result.arguments.append((self.pos, end))
                fields = _shell_fields(self.text[self.pos:end])
                self.pos = end
        return RawCall(name[0], fields)

    def xml(self, start):
        wrapped = start == "<tool_call>"
        self.space()
        qwen = self.tool_format in {"qwen_xml", None}
        function = qwen and (not wrapped or self.take("<function="))
        if not function and self.tool_format == "qwen_xml":
            boundary = self.text.find("</tool_call>", self.pos)
            first = self.text.find("<function=", self.pos, boundary) if boundary != -1 else -1
            if first != -1:
                self.pos = first + len("<function=")
                function = True
        if function:
            name = self.match(FUNCTION)
            if not name:
                self.result.malformed = True
                return
            boundary = self.text.find("</tool_call>", self.pos) if wrapped else -1
            if wrapped and boundary == -1:
                self.result.malformed = True
                return
            end = (self.text.rfind("</function>", self.pos, boundary) if wrapped
                   else self.text.find("</function>", self.pos))
            if end == -1:
                self.result.malformed = True
                return
            fields = {}
            if any(match.lastgroup == "function" for match in QWEN_BODY.finditer(self.text, self.pos, end)):
                self.result.malformed = True
                self.result.reasons.add("multiple_qwen_functions")
            for match in QWEN_PARAM.finditer(self.text, self.pos, end):
                key, value = match[1], match[2]
                if self.string_parameter(name[1], key):
                    fields[key] = value.removeprefix("\n").removesuffix("\n")
                else:
                    fields[key] = None if value.strip().casefold() in {"null", "none"} else _wire_value(value)
                self.result.arguments.append(match.span(2))
            self.pos = end + len("</function>")
            calls = [RawCall(name[1], fields)]
        elif self.tool_format == "glm" or (self.tool_format is None and self.text[self.pos:self.pos + 1] not in {"{", "["}):
            calls = [self.glm_body()]
        elif self.tool_format in {"hermes", None} and self.text[self.pos:self.pos + 1] in {"{", "["}:
            payload = self.json_value()
            items = payload if isinstance(payload, list) else [payload]
            calls = [_json_call(item) for item in items]
        else:
            self.result.malformed = True
            return
        closed = not wrapped or self.take("</tool_call>")
        if not closed or any(call is None for call in calls):
            self.result.malformed = True
        elif closed:
            self.result.calls.extend(calls)

    def minicpm5(self, opening):
        tool = MINICPM_FUNCTION.fullmatch(opening)["name"].strip()
        field = re.compile(r"""<param\s+name\s*=\s*(['"])([^'"]+)\1[^>]*>""")
        boundary = re.compile(r"<!\[CDATA\[|</param>|<param")
        fields = {}
        body_start = self.pos
        end = minicpm_function_end(self.text, self.pos)
        if end == -1:
            self.result.malformed = True
            return
        while self.pos < end:
            self.space()
            match = field.match(self.text, self.pos, end)
            if not match:
                if MINICPM_FUNCTION.match(self.text, self.pos, end):
                    self.result.malformed = True
                    self.result.reasons.add("nested_minicpm_function")
                    break
                if not self.text.startswith("<param", self.pos, end):
                    break
                close = self.text.find("</param>", self.pos, end)
                if close == -1:
                    break
                self.pos = close + len("</param>")
                continue
            start = match.end()
            cursor = start
            while stop := boundary.search(self.text, cursor, end):
                if stop[0] != "<![CDATA[":
                    break
                closing = self.text.find("]]>", stop.end(), end)
                if closing == -1:
                    self.result.malformed = True
                    return
                cursor = closing + len("]]>")
            value = _minicpm_text(self.text[start:stop.start() if stop else end])
            key = match[2].strip()
            fields.setdefault(key, value if self.string_parameter(tool, key) else _wire_value(value))
            self.pos = (stop.end() if stop[0] == "</param>" else stop.start()) if stop else end
        self.result.arguments.append((body_start, end))
        self.pos = end + len("</function>")
        if self.schemas is not None:
            schema = self.schemas.get(tool)
            if schema is None or not set(schema.get("required", ())) <= fields.keys():
                self.result.malformed = True
                return
        self.result.calls.append(RawCall(tool, fields))

    def balanced(self, opening, *, optional=False):
        """Consume a Pythonic or Gemma argument fragment with quoted strings."""
        self.space()
        start = self.pos
        if self.text[start:start + 1] != opening:
            self.result.malformed = True
            return None
        closes = {"(": ")", "[": "]", "{": "}"}
        pending = []
        cursor = start
        while cursor < len(self.text):
            char = self.text[cursor]
            if char in "'\"" or self.text.startswith('<|"|>', cursor):
                match = QUOTE.match(self.text, cursor)
                if match is None:
                    break
                cursor = match.end()
                continue
            if char in closes:
                pending.append(closes[char])
            elif char in ")]}":
                if not pending or pending.pop() != char:
                    break
                if not pending:
                    self.pos = cursor + 1
                    self.result.arguments.append((start, self.pos))
                    return self.text[start:self.pos]
            cursor += 1
        if not optional:
            self.result.malformed = True
        return None

    def gemma4(self, start):
        channel = start == "<|channel>call:"
        stop_at_opening = "" if self.engine_frame else r"|<\|tool_call>"
        header = re.compile(r"call:([\w-]+)(?=\{)|<tool_call\|>" + stop_at_opening)
        name = self.match(re.compile("(" + NAME + ")")) if channel else None
        if not channel:
            name = header.search(self.text, self.pos)
        calls = []
        while name and name[1]:
            self.pos = name.end()
            args = self.balanced("{")
            if args is None:
                return
            try:
                fields = _gemma_fields(args)
            except (ValueError, RecursionError):
                self.result.malformed = True
                return
            calls.append(RawCall(name[1], _object(fields)))
            name = self.match(header) if channel else header.search(self.text, self.pos)
        if not channel and name and name[0] == "<tool_call|>":
            self.pos = name.start()
        closed = self.take("<channel|>" if channel else "<tool_call|>")
        if not calls or (not closed and not channel):
            self.result.malformed = True
        else:
            self.result.calls.extend(calls)

    def mistral(self, start):
        if start != "[TOOL_CALLS]":
            name = start.split("[ARGS]", 1)[0].strip()
            self.space()
            offset = self.pos
            args = self.json_value()
            if self.pos > offset:
                self.result.calls.append(RawCall(name, _object(args)))
            return

        self.space()
        offset = self.pos
        if self.text[offset:offset + 1] == "[":
            try:
                payload, end = JSON.raw_decode(self.text, offset)
            except (ValueError, RecursionError):
                pass
            else:
                remainder = self.text[end:].lstrip()
                if isinstance(payload, list):
                    if not remainder or (not self.engine_frame and remainder.startswith("[TOOL_CALLS]")):
                        self.pos = end
                        self.result.arguments.append((offset, end))
                        calls = [_mistral_array_call(value) for value in payload]
                        if not calls or any(call is None for call in calls):
                            self.result.malformed = True
                        else:
                            self.result.calls.extend(calls)
                        return
                    # The engine falls back to headers when an attempted
                    # JSON batch shares a frame with another call.
                    self.result.malformed |= any(isinstance(item, dict) and isinstance(item.get("name"), str)
                                                 for item in payload)

        calls = []
        pattern = MISTRAL_IN_FRAME if self.engine_frame else MISTRAL_HEADER
        while (header := pattern.search(self.text, self.pos)) and header[1]:
            self.pos = header.end()
            self.space()
            offset = self.pos
            args = self.json_value()
            if self.pos == offset:
                # A malformed header makes the engine discard its entire frame.
                next_frame = self.text.find("[TOOL_CALLS]", offset)
                self.pos = len(self.text) if next_frame == -1 else next_frame
                return
            calls.append(RawCall(header[1], _object(args)))
        if calls:
            self.result.calls.extend(calls)
        else:
            self.result.malformed = True

    def pythonic(self, _):
        prefix = self.pos
        boundary = re.compile(r"<\|tool_call_(?:start|end)\|>").search(self.text, prefix)
        limit = boundary.start() if boundary else len(self.text)
        start = self.text.find("[", prefix, limit)
        if start == -1:
            self.result.malformed = True
            return
        self.pos = start
        source = self.balanced("[", optional=True)
        if source is None or self.text[self.pos:limit].find("]") != -1:
            # The installed fallback searches even if prose or an invalid
            # Python literal prevented parsing the whole list.
            self.pos = limit
            source = self.text[start:limit]
            self.result.arguments.append((start, limit))
        try:
            node = ast.parse(source, mode="eval").body
        except (SyntaxError, ValueError, RecursionError):
            node = None
        items = node.elts if isinstance(node, ast.List) else []
        calls = []
        if items and all(_is_python_call(item) and not item.args and _literal_keywords(item)
                         for item in items):
            calls = [RawCall(_python_name(item.func), {kw.arg: _python_literal(kw.value, source)
                                                      for kw in item.keywords}) for item in items]
        elif match := PYTHONIC_FALLBACK.search(source):
            fields = {}
            for field in PYTHONIC_FIELD.finditer(match["args"]):
                bare = field["bare"]
                quoted = field["double"] if field["double"] is not None else field["single"]
                fields[field["key"]] = bare.strip() if bare is not None else quoted
            calls = [RawCall(match["name"], fields)]
            # The regex can consume a later corrupt call as part of the
            # first call's arguments. Look for additional top-level items
            # even if AST parsing failed.
            if len(items) > len(calls) or _pythonic_fragments(source[match.start():]) > len(calls):
                self.result.malformed = True
        if self.pos < limit:
            self.pos = limit
        closed = self.take("<|tool_call_end|>")
        if not calls or not closed:
            self.result.malformed = True
        else:
            self.result.calls.extend(calls)

    def inkling(self, _):
        # A message's first content marker determines its type.
        header = self.match(re.compile(r"[^<]*<\|content_invoke_tool_json\|>"))
        if header is None:
            end = self.text.find("<|end_message|>", self.pos)
            nested_invoke = re.compile(r"<\|message_model\|>[^<]*<\|content_invoke_tool_json\|>")
            body = self.text[self.pos:end if end != -1 else None]
            if nested_invoke.search(CODE.sub(" ", body)):
                self.result.malformed = True
            self.pos = len(self.text) if end == -1 else end + len("<|end_message|>")
            return
        payload = self.json_value()
        closed = self.take("<|end_message|>")
        if (not closed or not isinstance(payload, dict) or not isinstance(payload.get("name"), str)
                or not isinstance(payload.get("args", {}), dict)):
            self.result.malformed = True
        else:
            self.result.calls.append(RawCall(payload["name"], payload.get("args", {})))

    def longcat(self, _):
        self.space()
        if self.text[self.pos:self.pos + 1] == "{":
            call = _json_call(self.json_value())
        elif name := self.match(re.compile(NAME)):
            fields = self.xml_fields(re.compile(r"<longcat_arg_key>(" + NAME + r")</longcat_arg_key>\s*<longcat_arg_value>"),
                                     "</longcat_arg_value>")
            call = RawCall(name[0], fields)
        else:
            call = None
        if call is not None and self.take("</longcat_tool_call>"):
            self.result.calls.append(call)
        else:
            self.result.malformed = True

    def python_tag(self, _):
        if call := _json_call(self.json_value()):
            self.result.calls.append(call)
        else:
            self.result.malformed = True


def scan_calls(text, tool_format=None, *, markdown=True, schemas=None):
    reader = _Reader(text, tool_format, schemas)
    pattern = PATTERNS[tool_format]
    while mark := pattern.search(text, reader.pos):
        hidden = CODE.search(text, reader.pos) if markdown else None
        if hidden and hidden.start() <= mark.start():
            reader.pos = hidden.end()
            continue
        reader.pos = mark.end()
        getattr(reader, mark.lastgroup)(mark[0])
    return reader.result


def scan_mlx_lm_calls(text, tool_format, schemas=None, *, discard_pending_close=False):
    """Scan only the regions the MLX-LM server puts in tool state.

    Its tool-start transition is active in normal and reasoning states, and
    only the tool-end marker ends a tool region. On length or stop the server
    also forwards any remaining nonempty tool text.
    """
    opening, closing = MLX_LM_FRAMES[tool_format]
    reader_method = "xml" if tool_format in XML_FORMATS else tool_format
    result = Scan()
    cursor = 0
    while (start := text.find(opening, cursor)) != -1:
        body = start + len(opening)
        end = text.find(closing, body) if closing else -1
        cursor = len(text) if end == -1 else end + len(closing)
        payload = text[body:end if end != -1 else None]
        if end == -1 and discard_pending_close:
            for size in range(len(closing) - 1, 0, -1):
                if payload.endswith(closing[:size]):
                    payload = payload[:-size]
                    break
        if not payload and end == -1 and closing:
            break
        if end != -1 and not payload.strip():
            result.malformed = True
            result.reasons.add("empty_tool_call")
        reader = _Reader(opening + payload + closing, tool_format, schemas, engine_frame=True)
        reader.pos = len(opening)
        if tool_format == "mistral" and not payload:
            continue
        getattr(reader, reader_method)(opening)
        result.calls.extend(reader.result.calls)
        result.malformed |= reader.result.malformed
        result.reasons.update(reader.result.reasons)
        if not closing:
            break
    return result
