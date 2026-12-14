"""Validate a model turn before any tool in its batch can change state."""

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from .native_calls import CODE, MINICPM_FUNCTION, MLX_LM_FRAMES, minicpm_function_end, scan_calls, scan_mlx_lm_calls

# The declared prefill refers to an opening marker already present in the prompt.
THINK_PAIRS = {
    "think": ("<think>", "</think>"),
    "gemma": ("<|channel>thought", "<channel|>"),
    "mistral": ("[THINK]", "[/THINK]"),
    "longcat": ("<longcat_think>", "</longcat_think>"),
    "start_end": ("<|think:start|>", "<|think:end|>"),
    "xtml": ("<|open|>think<|sep|>", "<|close|>think<|sep|>"),
    "inkling": ("<|content_thinking|>", "<|end_message|>"),
}
THINK_PREFILLS = ("none", *THINK_PAIRS)
OPEN_THOUGHT = re.compile("|".join(re.escape(pair[0]) for pair in THINK_PAIRS.values()))
THOUGHT_END = dict(THINK_PAIRS.values())
VLM_THOUGHT_PAIRS = (THINK_PAIRS["think"], THINK_PAIRS["gemma"],
                     ("<mm:think>", "</mm:think>"), ("<|START_THINKING|>", "<|END_THINKING|>"))
MLX_LM_PENDING_CLOSE_DISCARD = (
    "0.32.2", "9d46803799f99d6fc7c35fff2d4357c79b1a25ae98cc63efeaaebeb50a7b5f33",
)


def split_thinking(text, finish_reason, *, prefill="none", tool_format=None, reasoning_only=False):
    """Strip prompt-opened thinking before looking for wire syntax."""
    reasoning, visible = [], []
    if prefill != "none":
        _, closing = THINK_PAIRS[prefill]
        starts_call = prefill == "gemma" and text.lstrip().startswith("<|channel>call:")
        if not starts_call:
            end = text.find(closing)
            if end >= 0:
                split = end + len(closing)
                reasoning.append(text[:split])
                text = text[split:]
            elif finish_reason == "length" or reasoning_only:
                return "", text
    if not OPEN_THOUGHT.search(text):
        return text, "".join(reasoning)

    masked = list(text)
    for left, right in scan_calls(text, tool_format, markdown=False).arguments:
        masked[left:right] = " " * (right - left)
    syntax = "".join(masked)
    cursor = 0
    # Code outside a thought is literal. Inside an already-opened thought,
    # even an unclosed Markdown fence cannot hide the model's closing token.
    while cursor < len(text):
        opening = OPEN_THOUGHT.search(syntax, cursor)
        code = CODE.search(syntax, cursor)
        if code and (not opening or code.start() <= opening.start()):
            visible.append(text[cursor:code.end()])
            cursor = code.end()
            continue
        if not opening:
            break
        closing = THOUGHT_END[opening[0]]
        end = syntax.find(closing, opening.end())
        if end == -1 and finish_reason != "length":
            break
        visible.append(text[cursor:opening.start()])
        cursor = len(text) if end == -1 else end + len(closing)
        reasoning.append(text[opening.start():cursor])
    visible.append(text[cursor:])
    return "".join(visible), "".join(reasoning)


def _vlm_tool_content(text, tool_format, prefill):
    # The extractor sees text after thinking is split. MiniCPM5 integrates
    # both stages and keeps XML arguments opaque when outside thinking.
    pairs = VLM_THOUGHT_PAIRS
    if prefill != "none" and THINK_PAIRS[prefill] not in pairs:
        pairs = (THINK_PAIRS[prefill], *pairs)
    opens, ends = zip(*pairs)
    open_pattern = "|".join(map(re.escape, opens))
    closing = re.compile("|".join(map(re.escape, ends)))
    minicpm = tool_format == "minicpm5"
    if minicpm:
        open_pattern += "|(?P<function>" + MINICPM_FUNCTION.pattern + ")"
    opening = re.compile(open_pattern)
    cursor = 0
    inside = prefill != "none"
    visible = []
    while True:
        if inside:
            end = closing.search(text, cursor)
            if not end:
                break
            cursor = end.end()
            if not minicpm:
                visible.append(text[cursor:])
                break
            inside = False
        else:
            start = opening.search(text, cursor)
            if not start:
                visible.append(text[cursor:])
                break
            if start.lastgroup == "function":
                end = minicpm_function_end(text, start.end())
                if end == -1:
                    visible.append(text[cursor:])
                    break
                end += len("</function>")
                visible.append(text[cursor:end])
                cursor = end
            else:
                visible.append(text[cursor:start.start()])
                cursor = start.end()
                inside = True
    content = "".join(visible)
    return content if minicpm else content.replace("<|START_TEXT|>", "").replace("<|END_TEXT|>", "")


def _json_calls(value):
    items = value if isinstance(value, list) else [value]
    return [item.get("function", item) for item in items
            if isinstance(item, dict) and isinstance(item.get("function", item), dict)]


def _has_json_call(value, schemas=None):
    return any(isinstance(item.get("name"), str) and "arguments" in item
               and (schemas is None or item["name"] in schemas) for item in _json_calls(value))


def _embedded_json_call(text):
    decoder = json.JSONDecoder()
    for mark in re.finditer(r"[\[{]", text[:160]):
        try:
            value, end = decoder.raw_decode(text, mark.start())
        except (ValueError, RecursionError):
            continue
        if mark.start() + len(text) - end <= 160 and _has_json_call(value):
            return True
    return False


def _normalize(value, schema):
    kind = schema["type"]
    if kind == "integer":
        number = Decimal(str(value)) if isinstance(value, float) else value
        if isinstance(value, str) and len(value) <= 64:
            try:
                number = Decimal(value)
            except InvalidOperation:
                pass
        if (isinstance(number, Decimal) and number.is_finite() and number.adjusted() < 64
                and number == number.to_integral_value()):
            value = int(number)
    if kind == "array" and isinstance(value, list):
        value = [_normalize(item, schema["items"]) for item in value]
    return value


def _matches(value, schema):
    kind = schema["type"]
    types = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool}
    return type(value) is types[kind] and (kind != "array" or all(_matches(item, schema["items"]) for item in value))


def _raw_integer_error(value, schema):
    kind = schema["type"]
    if kind == "integer":
        # Raw text is an independent check on the engine's conversion, not a
        # replacement for the type check on the structured HTTP argument.
        return value is not None and not _matches(_normalize(value, schema), schema)
    if kind == "array" and isinstance(value, list):
        return any(_raw_integer_error(item, schema["items"]) for item in value)
    return False


def _string_arguments_differ(raw_fields, decoded, schema):
    properties = schema["properties"]
    for key, raw in raw_fields.items():
        if (spec := properties.get(key)) is None:
            continue
        is_string = spec["type"] == "string"
        is_string_array = spec["type"] == "array" and spec["items"]["type"] == "string"
        if (is_string or is_string_array) and _matches(raw, spec) and raw != decoded.get(key):
            return True
    return False


def normalize_arguments(call, args, schema, raw_fields=None):
    """Return normalized arguments and field-level schema errors."""
    required = set(schema["required"])
    properties = schema["properties"]
    normalized, errors = {}, []
    for key, value in args.items():
        if key not in properties:
            errors.append((key, "a declared parameter"))
        elif value is not None or key in required:
            spec = properties[key]
            value = _normalize(value, spec)
            if _matches(value, spec):
                normalized[key] = value
            else:
                expected = spec["type"]
                if expected == "array":
                    expected += f" of {spec['items']['type']}"
                errors.append((key, expected))
    errors.extend((key, f"required {properties[key]['type']}") for key in sorted(required - args.keys()))
    bad_fields = {key for key, _ in errors}
    for key, value in (raw_fields or {}).items():
        if key in properties and key not in bad_fields and _raw_integer_error(value, properties[key]):
            errors.append((key, "an integer in the raw tool arguments"))
    serialized = json.dumps(normalized, ensure_ascii=False, default=float)
    return {**call, "arguments": serialized}, json.loads(serialized), errors


@dataclass
class Validation:
    calls: list = field(default_factory=list)
    issues: list = field(default_factory=list)
    schema_errors: list = field(default_factory=list)
    content_json_call: bool = False
    raw_call_count: int | None = None
    raw_malformed: bool | None = None
    retry_reasons: set[str] = field(default_factory=set)


def validate_reply(reply, schemas):
    result = Validation()
    issues = set(reply.replayed_tool_parse_issues)
    if reply.finish_reason == "tool_calls" and not reply.tool_calls:
        issues.add("zero_tool_calls")
    mlx_lm = reply.engine == "mlx_lm.server" and reply.tool_format in MLX_LM_FRAMES
    mlx_vlm = reply.engine == "mlx_vlm.server"
    visible = (scan_mlx_lm_calls(CODE.sub(" ", reply.content), reply.tool_format, schemas)
               if mlx_lm else scan_calls(reply.content, reply.tool_format))
    thinking_only = reply.finish_reason == "stop" and bool(reply.reasoning) and not reply.content and not reply.tool_calls
    if visible.count or visible.malformed:
        issues.add("native_marker_in_content")
    raw_calls = []
    if reply.native_text is not None:
        if mlx_lm:
            version_key = ((reply.engine_version or "").partition("+")[0], reply.engine_framing_sha256)
            discard_pending = (version_key == MLX_LM_PENDING_CLOSE_DISCARD
                               and reply.finish_reason in {"stop", "tool_calls"})
            native = scan_mlx_lm_calls(reply.native_text, reply.tool_format, schemas,
                                       discard_pending_close=discard_pending)
        elif mlx_vlm:
            raw = _vlm_tool_content(reply.native_text, reply.tool_format, reply.thinking_prefill)
            native = scan_calls(raw, reply.tool_format, markdown=False, schemas=schemas)
        else:
            raw, _ = split_thinking(reply.native_text, reply.finish_reason, prefill=reply.thinking_prefill,
                                    tool_format=reply.tool_format, reasoning_only=thinking_only)
            native = scan_calls(raw, reply.tool_format, schemas=schemas)
        raw_calls = native.calls
        result.raw_call_count = native.count
        result.raw_malformed = native.malformed
        result.retry_reasons.update(native.reasons)
        if native.malformed or native.count != len(reply.tool_calls):
            issues.add("partial_batch")
    try:
        content = json.loads(reply.content)
    except (ValueError, RecursionError):
        result.content_json_call = _embedded_json_call(reply.content)
    else:
        if reply.finish_reason == "stop" and _has_json_call(content, schemas):
            issues.add("undecoded_content_json_call")
        elif _has_json_call(content):
            result.content_json_call = True

    seen = set()
    malformed = reply.malformed_calls
    for index, call in enumerate(reply.tool_calls, 1):
        if not isinstance(call, dict):
            malformed = True
            continue
        call_id, name, args = call.get("id"), call.get("name"), call.get("arguments")
        if call_id is None:
            call_id = f"call_{index}"
        if not isinstance(call_id, str) or not call_id or call_id in seen or not isinstance(name, str):
            malformed = True
            continue
        seen.add(call_id)
        if isinstance(args, str):
            try:
                args = json.loads(args, parse_float=Decimal) if args.strip() else {}
            except (ValueError, RecursionError):
                malformed = True
                continue
        if args is None:
            args = {}
        errors = []
        if name not in schemas:
            errors.append(("name", "a valid tool name"))
        if not isinstance(args, dict):
            errors.append(("arguments", "object"))
        if not errors:
            raw_call = raw_calls[index - 1] if len(raw_calls) == len(reply.tool_calls) else None
            raw_fields = raw_call.fields if raw_call is not None and raw_call.name == name else None
            if raw_fields is not None and _string_arguments_differ(raw_fields, args, schemas[name]):
                issues.add("string_argument_mismatch")
                result.retry_reasons.add("string_argument_mismatch")
            call, args, errors = normalize_arguments({**call, "id": call_id}, args, schemas[name], raw_fields)
        for key, expected in errors:
            result.schema_errors.append({"call": call.get("index", index), "tool": name, "field": key, "expected": expected})
        if not errors:
            result.calls.append((call, args))
    if malformed:
        issues.add("partial_batch" if seen else "malformed_batch")
    result.issues = sorted(issues)
    if result.issues or result.schema_errors:
        result.calls.clear()
    return result


RETRY = ("The previous tool call could not be parsed. No tools in that response were executed. "
         "Please re-send all intended calls using the tool interface with valid JSON arguments.")
RETRY_DETAILS = {
    "empty_tool_call": "One tool-call frame was empty.",
    "string_argument_mismatch": "A decoded string argument differed from its original text. Preserve its whitespace and escaping.",
    "multiple_qwen_functions": "One tool-call frame contained multiple functions. Use a separate frame for each function.",
    "nested_minicpm_function": "One tool-call frame contained a nested function. Use a separate frame for each function.",
}
TOOL_BUDGET = "The tool budget for this turn is exhausted. No further tools can run. Please answer now."


def retry_feedback(reasons):
    return " ".join([RETRY, *(RETRY_DETAILS[reason] for reason in sorted(reasons))])


def schema_feedback(errors, schemas):
    details = [f"Call {e['call']}, tool {e['tool']!r}, field {e['field']!r}: expected {e['expected']}."
               for e in errors]
    return "\n".join(["No tools in that response were executed.", *details,
                      f"Valid tools: {', '.join(sorted(schemas))}. Correct the batch and resend it."])
