"""Compare scanner counts to the installed MLX parser modules, without inference."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from mlb.models import Reply
from mlb.provenance import SOURCE_PINS, digest
from mlb.protocol import MLX_LM_PENDING_CLOSE_DISCARD, RETRY_DETAILS, THINK_PAIRS, retry_feedback, validate_reply
from mlb.tools import SCHEMAS
from scripts.run_models import RELEASE_CONFIG, load_lineup, protocol_args
from test_protocol import native_batch

FIXTURES = Path(__file__).with_name("fixtures")
SOURCES = json.loads((FIXTURES / "engine_parser_sources.json").read_text())
TOOLS = SCHEMAS["shell"] + SCHEMAS["forms"] + SCHEMAS["files"]
SCHEMA_BY_NAME = {tool["function"]["name"]: tool["function"]["parameters"] for tool in TOOLS}
PADDED_STRING = '\n  Unicode 世界 "quotes" \\ backslash\n\t'
REVIEW_FULL_CALLS = {
    "literal newlines between arguments": 1,
    "literal newline before closing frame": 1,
    "non-call list prefix": 1,
    "named parameter inside anonymous parameter": 1,
    "prose ends parameter scan": 1,
    "two thoughts with a stray function opener": 1,
    "repeated opener in tool state": 2,
    "literal CRLF between fields": 1,
    "literal tab between fields": 1,
    "comma between fields": 1,
    "trailing prose after fields": 1,
    "GLM partial closer on length": 1,
    "function opener inside XML comment": 1,
    "complete text quotes invoke prefix": 1,
    "unquoted XML example before call": 1,
    "empty XML name in backticks before call": 1,
}
FRAMES = {
    "qwen_xml": ("<tool_call>", "</tool_call>"),
    "hermes": ("<tool_call>", "</tool_call>"),
    "glm": ("<tool_call>", "</tool_call>"),
    "gemma4": ("<|tool_call>", "<tool_call|>"),
    "mistral": ("[TOOL_CALLS]", ""),
    "pythonic": ("<|tool_call_start|>", "<|tool_call_end|>"),
    "inkling": ("<|message_model|>", "<|end_message|>"),
    "minicpm5": ("", ""),
}
CASES = {
    "qwen_xml": [
        ("canonical", '<function=run_shell><parameter=command>true</parameter></function>'),
        ("whitespace", '\n<function= run_shell >\n<parameter= command >\ntrue\n</parameter>\n</function>\n'),
        ("no arguments", "<function=form_list></function>"),
        ("omitted header closer", "<function=form_list</function>"),
        ("text before function", "payload:<function=form_list></function>"),
        ("text between header and parameter", "<function=run_shell>payload:<parameter=command>true</parameter></function>"),
        ("exact integer", '<function=run_shell><parameter=command>true</parameter><parameter=timeout_seconds>3.0</parameter></function>'),
        ("uppercase null", "<function=run_shell><parameter=command>true</parameter><parameter=timeout_seconds>NULL</parameter></function>"),
        ("rounded by engine", '<function=run_shell><parameter=command>true</parameter><parameter=timeout_seconds>3.0000000000000001</parameter></function>'),
    ],
    "hermes": [
        ("canonical", '{"name":"run_shell","arguments":{"command":"true"}}'),
        ("whitespace", '\n { "name": "run_shell", "arguments": {"command": "true"} } \n'),
        ("no arguments", '{"name":"form_list","arguments":{}}'),
        ("omitted arguments", '{"name":"form_list"}'),
        ("argument string", '{"name":"run_shell","arguments":"{\\"command\\":\\"true\\"}"}'),
        ("list", '[{"name":"form_list","arguments":{}},{"name":"form_list","arguments":{}}]'),
    ],
    "glm": [
        ("canonical", 'run_shell<arg_key>command</arg_key><arg_value>true</arg_value>'),
        ("whitespace", '\n run_shell \n<arg_key>command</arg_key>\n  <arg_value>true</arg_value>'),
        ("no arguments", "form_list"),
        ("JSON name and omitted arguments", '{"function":"form_list","arguments":null}'),
        ("inline JSON", 'run_shell {"command":"true"}'),
        ("newline JSON", 'run_shell\n{"command":"true"}'),
        ("literal dictionary fallback", "run_shell {'command':'true'}"),
        ("key value", "run_shell command='true' timeout_seconds=3"),
        ("JSON nested tool", '{"tool":{"name":"form_list","arguments":{}}}'),
        ("JSON list fallback", '[{"name":"form_list","arguments":{}},{"name":"form_list","arguments":{}}]'),
        ("raw fallback", "form_list unstructured args"),
        ("empty frame decoder fallback", ""),
        ("literal newlines between arguments", r"run_shell<arg_key>command</arg_key>\n"
            r"<arg_value>true</arg_value>\n<arg_key>timeout_seconds</arg_key><arg_value>3</arg_value>"),
        ("literal newline before closing frame", r"run_shell<arg_key>command</arg_key><arg_value>true</arg_value>\n"),
    ],
    "gemma4": [
        ("canonical", 'call:run_shell{command:<|"|>true<|"|>}'),
        ("whitespace", '\n call:run_shell{command:<|"|>true<|"|>} \n'),
        ("no arguments", "call:form_list{}"),
        ("quoted JSON", 'call:run_shell{"command":"true"}'),
        ("two in one block", 'call:form_list{} call:run_shell{command:<|"|>true<|"|>}'),
        ("text around calls", 'first call:form_list{} then call:form_list{} done'),
        ("repeated opener in tool state", 'call:form_list{}<|tool_call>call:run_shell{command:<|"|>true<|"|>}'),
    ],
    "mistral": [
        ("canonical", 'run_shell[ARGS]{"command":"true"}'),
        ("whitespace", '\n run_shell \t[ARGS] \n {"command":"true"} \n'),
        ("no arguments", 'form_list[ARGS]{}'),
        ("omitted arguments", '[{"name":"form_list"}]'),
        ("scalar header payload", 'form_list[ARGS]null'),
        ("JSON array", '[{"name":"form_list","arguments":{}},{"name":"run_shell","arguments":"{\\"command\\":\\"true\\"}"}]'),
        ("two in one block", 'form_list[ARGS]{} run_shell[ARGS]{"command":"true"}'),
        ("text around headers", "prefix form_list[ARGS]{} suffix"),
        ("second scalar payload", "form_list[ARGS]{} form_list[ARGS]null"),
        ("non-call list prefix", "[1] form_list[ARGS]{}"),
    ],
    "pythonic": [
        ("canonical", "[run_shell(command='true')]"),
        ("whitespace", '\n [  run_shell(command = "true" ) ] \n'),
        ("no arguments", "[form_list()]"),
        ("omitted optional argument", "[run_shell(command='true')]"),
        ("two in one list", "[form_list(), run_shell(command='true')]"),
        ("fallback", "[run_shell(command=echo hello)]"),
        ("text around list", "prefix [form_list()] suffix"),
        ("regex tolerates unclosed quote", '[run_shell(command="unfinished), form_list()]'),
    ],
    "inkling": [
        ("canonical", 'run_shell<|content_invoke_tool_json|>{"name":"run_shell","args":{"command":"true"}}'),
        ("whitespace", '  run_shell \t<|content_invoke_tool_json|>  {"name":"run_shell","args":{"command":"true"}} '),
        ("no arguments", 'form_list<|content_invoke_tool_json|>{"name":"form_list","args":{}}'),
        ("omitted arguments", 'form_list<|content_invoke_tool_json|>{"name":"form_list"}'),
        ("omitted recipient", '<|content_invoke_tool_json|>{"name":"form_list"}'),
        ("recipient is routing text", 'route-alias<|content_invoke_tool_json|>{"name":"form_list"}'),
        ("non-tool message", '<|content_text|>{"name":"form_list","args":{}}'),
    ],
    "minicpm5": [
        ("canonical", '<function name="run_shell"><param name="command">true</param></function>'),
        ("whitespace", "<function  name = 'run_shell' role='tool'>\n<param name = 'command' >true</param>\n</function>"),
        ("no arguments", '<function name="form_list"></function>'),
        ("omitted optional argument", '<function name="run_shell"><param name="command">true</param></function>'),
        ("CDATA", '<function name="run_shell"><param name="command"><![CDATA[true </param> </function>]]></param></function>'),
        ("unnamed parameter", '<function name="run_shell"><param>ignored</param><param name="command">true</param></function>'),
        ("malformed parameter", '<function name="run_shell"><param name=>ignored</param><param name="command">true</param></function>'),
        ("omitted parameter close", '<function name="run_shell"><param name="command">true<param name="timeout_seconds">3</param></function>'),
        ("named parameter inside anonymous parameter", '<function name="run_shell"><param name="command">true</param>'
            '<param><param name="timeout_seconds">3.0000000000000001</param></param></function>'),
        ("prose ends parameter scan", '<function name="run_shell"><param name="command">true</param>'
            ' prose <param name="timeout_seconds">3.0000000000000001</param></function>'),
    ],
}
CORRUPT = {
    "qwen_xml": "<function=run_shell>",
    "hermes": '{"name":"run_shell","arguments":',
    "glm": None,
    "gemma4": "call:bad{never closed",
    "mistral": 'bad[ARGS]{"argument":',
    "pythonic": "[bad(]",
    "inkling": 'run_shell<|content_invoke_tool_json|>{"name":"run_shell","args":[]}',
    "minicpm5": '<function name="run_shell"><param name="timeout_seconds">3</param></function>',
}


def test_nanbeige_uses_pinned_qwen_xml_differential():
    nanbeige = next(m for m in load_lineup(RELEASE_CONFIG) if m["id"] == "nanbeige4.3-3b")
    tool_format = nanbeige["tool_call_format"]
    assert tool_format == "qwen_xml"
    sources = [entry for entry in SOURCES[tool_format] if entry["venv"] == nanbeige["venv"]]
    assert len(sources) == 1 and sources[0]["parser"] == "mlx_lm/tool_parsers/qwen3_coder.py"
    prefills, markers = settings(tool_format, sources[0])
    assert "think" in prefills and markers == ("<think>", "</think>")
    assert any(name == "canonical" for name, _ in CASES[tool_format])


def settings(tool_format, source):
    models = [model for cfg in (FIXTURES.parents[1] / "configs").glob("models-*.json")
              for model in json.loads(cfg.read_text())["models"]
              if model["tool_call_format"] == tool_format and model.get("venv", "venv") == source["venv"]]
    prefills = set()
    for model in models:
        prefills.add(protocol_args(model, model["sampling"])[-1])
        control = model.get("thinking_prefill_control")
        if control == "reasoning_effort":
            off = {"chat_template_kwargs": {"reasoning_effort": "off"}}
        elif control == "vlm_enable_thinking":
            off = {"enable_thinking": False}
        else:
            off = {"chat_template_kwargs": {"enable_thinking": False}}
        prefills.add(protocol_args(model, off)[-1])
    markers = THINK_PAIRS["gemma" if tool_format == "gemma4" else "think"] if (
        tool_format in {"qwen_xml", "glm", "gemma4", "minicpm5", "pythonic"}) else ("", "")
    return sorted(prefills or {"none"}), markers


def corpus(tool_format, source):
    prefixes, markers = settings(tool_format, source)
    prefix, suffix = FRAMES[tool_format]

    def frame(*payloads):
        return "\n".join(prefix + body + suffix for body in payloads)

    samples = {label: (frame(body), "stop", "") for label, body in CASES[tool_format]}
    canonical = CASES[tool_format][0][1]
    empty = next(body for label, body in CASES[tool_format] if label == "no arguments")
    samples["two framed calls"] = (frame(canonical, empty), "stop", "")
    samples["string leading and trailing whitespace"] = (
        native_batch(tool_format, [("write_file", {"path": "notes.txt", "content": PADDED_STRING})]), "stop", "")
    bad = CORRUPT[tool_format]
    if bad:
        samples["one corrupt among valid"] = (
            frame(canonical, bad, empty), "stop", "A: one malformed call in a real batch")
    if tool_format == "hermes":
        samples["omitted arguments"] = (frame('{"name":"form_list"}'), "stop",
                                       "A: formatter requires the arguments key")
    if tool_format == "glm":
        samples["empty frame decoder fallback"] = (frame(""), "stop", "A: empty invocation becomes an unknown tool")
        samples["summary prose"] = ('Summary {"total": 5}', "stop", "")
        samples["JSON prose"] = ('json\n{"total": 5}', "stop", "")
        samples["bare run_shell is prose"] = ('run_shell {"command":"true"}', "stop", "")
        samples["engine decodes a corrupt tool name"] = (frame(canonical, "garbled", empty), "stop", "")
        next_field = "<arg_key>timeout_seconds</arg_key><arg_value>3</arg_value>"
        for label, gap in (("literal CRLF between fields", r"\r\n"), ("literal tab between fields", r"\t"),
                           ("comma between fields", ", ")):
            samples[label] = (frame(canonical + gap + next_field), "stop", "")
        samples["trailing prose after fields"] = (frame(canonical + " done"), "stop", "")
        samples["GLM partial closer on length"] = (prefix + canonical + "</tool", "length", "")
    if tool_format == "gemma4":
        samples["channel marker without tool frame"] = ("<|channel>call:form_list{}<channel|>", "stop", "")
        samples["one corrupt call in a shared frame"] = (
            frame("call:form_list{} call:bad{"), "stop", "A: engine regex salvages only the first Gemma call")
    if tool_format == "qwen_xml":
        raw, finish, _ = samples["whitespace"]
        samples["whitespace"] = (raw, finish, "A: engine includes a malformed parameter delimiter in the string")
        samples["bare XML is prose"] = (canonical, "stop", "")
        samples["multiple functions in one frame"] = (frame(
            '<function=run_shell><parameter=command>first</parameter></function>'
            '<function=run_shell><parameter=command>last</parameter></function>'), "stop",
            "A: the engine merges two function attempts into one")
        samples["function marker inside argument"] = (frame(
            '<function=run_shell><parameter=command>echo \'<function=example>\'</parameter></function>'), "stop", "")
        samples["function opener inside XML comment"] = (frame(
            '<function=run_shell><!-- example: <function=example> -->'
            '<parameter=command>true</parameter></function>'), "stop", "")
        for finish in ("stop", "length"):
            expected = "" if source["venv"] == "venv" and finish == "stop" else (
                "A: the engine flushes a partial closing marker into a rejected payload")
            samples[f"partial closer ({finish})"] = (prefix + canonical + "</tool", finish, expected)
    if tool_format in {"qwen_xml", "glm", "hermes"}:
        samples["empty frame beside a valid call"] = (frame(canonical, ""), "stop",
                                                       "A: empty invocation beside a valid call")
    if tool_format == "mistral":
        samples["bare args marker is prose"] = ("form_list[ARGS]{}", "stop", "")
        samples["corrupt within one frame"] = (frame("form_list[ARGS]{} junk[ARGS]{"), "stop",
                                               "A: malformed arguments invalidate the single Mistral frame")
        samples["corrupt within JSON list"] = (frame(
            '[{"name":"form_list"},{"name":"run_shell","arguments":"broken"}]'), "stop",
            "A: malformed arguments invalidate the Mistral JSON list")
        samples["JSON list followed by header"] = (frame('[{"name":"form_list"}]', 'form_list[ARGS]{}'), "stop",
                                                     "A: Mistral falls back to only the header call")
    if tool_format == "pythonic":
        samples["regex tolerates unclosed quote"] = (
            samples["regex tolerates unclosed quote"][0], "stop", "A: regex consumes another call after an unclosed quote")
        samples["corrupt item with valid AST"] = (frame("[form_list(), run_shell(command=echo)]"), "stop",
                                                  "A: regex hides a second invalid call")
        samples["corrupt item with invalid AST"] = (frame("[form_list(), run_shell(command=)]"), "stop",
                                                    "A: regex hides a second unparseable call")
    if tool_format == "inkling":
        invoke = '<|content_invoke_tool_json|>{"name":"form_list","args":{}}'
        samples["orphan content marker"] = (invoke + suffix, "stop", "")
        samples["invoke marker is part of a text segment"] = (frame("<|content_text|> example " + invoke), "stop", "")
        samples["complete text quotes invoke prefix"] = (
            frame("<|content_text|>saved example `" + prefix + invoke + "`", invoke), "stop", "")
        samples["function frame truncated"] = (prefix + canonical, "length",
                                                 "A: chat extractor rejects a genuine unclosed call")
        samples["text message swallows invocation"] = (
            prefix + "<|content_text|>some text" + frame(invoke), "stop",
            "A: an unterminated text message swallows a subsequent invoke frame")
    if tool_format == "minicpm5":
        samples["unquoted XML example before call"] = (
            'example <function name=foo>\n' + frame(canonical), "stop", "")
        samples["empty XML name in backticks before call"] = (
            'example `<function name="">`\n' + frame(canonical), "stop", "")
        samples["nested MiniCPM5 function"] = ('<function name="form_list">' + frame(canonical), "stop",
                                               "A: the outer frame consumes the intended inner function")
        samples["CDATA wrapping whitespace"] = (
            '<function name="run_shell"><param name="command"> \n<![CDATA[  echo ok\n]]> \n</param></function>',
            "stop", "")
        samples["text and CDATA with significant edge whitespace"] = (
            '<function name="run_shell"><param name="command">  echo <![CDATA[ok]]> \n</param></function>',
            "stop", "A: MiniCPM5 trims text mixed with CDATA")
    result = {}
    for prefill in prefixes:
        thought_open = "" if prefill != "none" else markers[0]
        lead = "reasoning " + markers[1] if prefill != "none" else ""
        for label, (raw, finish, deviation) in samples.items():
            result[prefill, label] = dict(raw=lead + raw, finish=finish, deviation=deviation,
                                          thinking_markers=markers, prefill=prefill != "none")
        if markers[0]:
            for finish in ("stop", "length"):
                tail = markers[1] if finish == "stop" else ""
                label = f"call emitted in thinking ({finish})"
                result[prefill, label] = dict(raw=thought_open + "possibly " + frame(canonical) + tail,
                                              finish=finish, deviation="", thinking_markers=markers,
                                              prefill=prefill != "none")
            result[prefill, "thinking only (length)"] = dict(raw=thought_open + "reasoning only", finish="length",
                                                             deviation="", thinking_markers=markers,
                                                             prefill=prefill != "none")
            if tool_format == "qwen_xml":
                result[prefill, "call complete but outer frame truncated"] = dict(
                    raw=thought_open + "reasoning " + prefix + canonical, finish="length",
                    deviation="", thinking_markers=markers, prefill=prefill != "none")
                result[prefill, "call payload truncated"] = dict(
                    raw=thought_open + "reasoning " + prefix + "<function=run_shell>", finish="length",
                    deviation="A: tool-state flush contains a truncated function payload", thinking_markers=markers,
                    prefill=prefill != "none")
        if tool_format in {"inkling", "minicpm5"}:
            result[prefill, "VLM alternate thinking delimiters"] = dict(
                raw="<mm:think>" + frame(canonical) + "</mm:think>", finish="stop",
                deviation="", thinking_markers=markers, prefill=prefill != "none")
        if tool_format == "minicpm5":
            result[prefill, "thinking marker inside XML text"] = dict(
                raw=lead + '<function name="run_shell"><param name="command"><![CDATA[echo <think>]]>'
                           '</param></function>', finish="stop", deviation="",
                thinking_markers=markers, prefill=prefill != "none")
            result[prefill, "two thoughts with a stray function opener"] = dict(
                raw=thought_open + '<function name="run_shell"></think>'
                     '<think><function name="form_list"></function></think>' + frame(canonical),
                finish="stop", deviation="", thinking_markers=markers, prefill=prefill != "none")
    return result


@pytest.fixture(scope="module", params=[
    (tool_format, source) for tool_format, entries in SOURCES.items() for source in entries
], ids=[f"{key}-{source['venv']}" for key, entries in SOURCES.items() for source in entries])
def oracle(request):
    tool_format, source = request.param
    configured = os.environ.get("MLB_PARSER_INSTALL_ROOT")
    root = Path(configured) if configured else Path(__file__).resolve().parents[1] / ".local"
    env = root / source["venv"]
    executable = env / "bin/python"
    site = next((env / "lib").glob("python*/site-packages"), None)
    if site is None or not (site / source["parser"]).is_file() or not executable.is_file():
        if configured:
            pytest.fail(f"Configured parser installation is incomplete for {tool_format}/{source['venv']}")
        pytest.skip("Set MLB_PARSER_INSTALL_ROOT to the installed MLX engine environments.")
    samples = corpus(tool_format, source)
    patched_sha256 = {name: patched for pins in SOURCE_PINS.values() for name, (original, patched) in pins.items()
                      if source["sha256"].get(name) == original}
    if tool_format == "glm" and digest(site / source["parser"]) == source["sha256"][source["parser"]]:
        for (_, label), sample in samples.items():
            if label == "string leading and trailing whitespace":
                sample["deviation"] = "A: unpatched GLM parser trims string arguments"
    payload = dict(source, site=str(site), format=tool_format, schemas=TOOLS, cases=list(samples.values()),
                   patched_sha256=patched_sha256)
    result = subprocess.run([str(executable), "-I", "-B", str(FIXTURES / "engine_parser_probe.py")],
                            input=json.dumps(payload), capture_output=True, text=True, timeout=12)
    if result.returncode:
        error = result.stderr.splitlines()[-1] if result.stderr else f"exit {result.returncode}"
        pytest.fail(f"Installed parser probe failed for {tool_format}/{source['venv']}: "
                    + error.replace(str(root), "<engine installations>"))
    return tool_format, samples, json.loads(result.stdout)


def test_installed_engine_framing_and_counter_agree(oracle):
    tool_format, samples, decoded_batches = oracle
    engine = "mlx_vlm.server" if tool_format in {"inkling", "minicpm5"} else "mlx_lm.server"
    disagreements = []
    for ((prefill, label), case), decoded in zip(samples.items(), decoded_batches, strict=True):
        calls = decoded["calls"]
        reply = Reply(tool_calls=calls, native_text=case["raw"], finish_reason=decoded["finish"],
                      reasoning=decoded["reasoning"], content=decoded["content"], tool_format=tool_format,
                      thinking_prefill=prefill, engine=engine, engine_version=decoded["engine_version"],
                      engine_framing_sha256=decoded["engine_framing_sha256"])
        observed = validate_reply(reply, SCHEMA_BY_NAME)
        rejected = bool(observed.issues)
        if label in REVIEW_FULL_CALLS:
            assert len(calls) == len(observed.calls) == REVIEW_FULL_CALLS[label]
        if label.startswith("partial closer"):
            assert len(calls) == (0 if case["deviation"] else 1)
            if not case["deviation"]:
                reply.engine_version = MLX_LM_PENDING_CLOSE_DISCARD[0] + "+rev"
                assert len(validate_reply(reply, SCHEMA_BY_NAME).calls) == 1
                reply.engine_framing_sha256 = "0" * 64
                assert validate_reply(reply, SCHEMA_BY_NAME).issues == ["partial_batch"]
        if case["deviation"]:
            if not rejected or observed.calls:
                disagreements.append((prefill, label, "A did not retry", len(calls),
                                      observed.raw_call_count, observed.issues))
        elif observed.raw_call_count != len(calls) or rejected:
            disagreements.append((prefill, label, "B", len(calls), observed.raw_call_count, observed.issues,
                                  decoded["frames"], decoded["errors"]))
        if label == "string leading and trailing whitespace":
            if case["deviation"]:
                assert calls[0]["arguments"]["content"] == PADDED_STRING.strip()
                assert observed.issues == ["string_argument_mismatch"]
            else:
                assert calls[0]["arguments"]["content"] == observed.calls[0][1]["content"] == PADDED_STRING
        if tool_format == "qwen_xml" and label == "whitespace":
            assert observed.issues == ["string_argument_mismatch"]
        if label == "CDATA wrapping whitespace":
            assert observed.calls[0][1]["command"] == "  echo ok\n"
        if label == "text and CDATA with significant edge whitespace":
            assert observed.issues == ["string_argument_mismatch"]
        if label == "rounded by engine":
            assert calls[0]["arguments"]["timeout_seconds"] == 3
            assert not observed.calls and observed.schema_errors[0]["field"] == "timeout_seconds"
        if label == "uppercase null":
            assert calls[0]["arguments"]["timeout_seconds"] is None
            assert "timeout_seconds" not in observed.calls[0][1]
        if label == "engine decodes a corrupt tool name":
            assert not observed.calls and observed.schema_errors[0]["field"] == "name"
        if label in {"named parameter inside anonymous parameter", "prose ends parameter scan"}:
            assert observed.calls[0][1] == {"command": "true"}
        if label.startswith("literal newline"):
            assert not observed.schema_errors and observed.calls[0][1]["command"] == "true"
        if label == "multiple functions in one frame":
            assert len(calls) == 1 and calls[0]["arguments"]["command"] == "last"
            assert RETRY_DETAILS["multiple_qwen_functions"] in retry_feedback(observed.retry_reasons)
        if label == "empty frame beside a valid call":
            assert RETRY_DETAILS["empty_tool_call"] in retry_feedback(observed.retry_reasons)
        if label == "text message swallows invocation":
            assert not calls and observed.raw_call_count == 0 and "partial_batch" in observed.issues
        if label == "nested MiniCPM5 function":
            assert [call["name"] for call in calls] == ["form_list"]
            assert RETRY_DETAILS["nested_minicpm_function"] in retry_feedback(observed.retry_reasons)
    assert not disagreements, disagreements
