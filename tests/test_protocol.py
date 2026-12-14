import hashlib
import json
import socket
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from mlb import harness, provenance, smoke
from mlb.__main__ import summarize
from mlb.home import EnvironmentError
from mlb.models import OpenAIModel, ScriptedModel
from mlb.protocol import RETRY_DETAILS, THINK_PAIRS, TOOL_BUDGET, split_thinking, validate_reply
from mlb.protocol_review import PROTOCOL_REVIEW, count_reviews
from mlb.models import Reply
from mlb.taskbase import Check, Task


def call(name, args, id="a"):
    return {"type": "function", "id": id, "function": {"name": name, "arguments": args}}


def response(content="", *, calls=None, finish="stop", reasoning=None, raw=None):
    message = {"role": "assistant", "content": content, "reasoning_content": reasoning}
    if calls is not None:
        message["tool_calls"] = calls
    choice = {"message": message, "finish_reason": finish}
    if raw is not None:
        choice["x_raw_text"] = raw
    return {"choices": [choice], "usage": {"prompt_tokens": 12, "completion_tokens": 7, "other": {"ex": 1}}}


@contextmanager
def server(*steps):
    received, bodies = [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            received.append(raw)
            status, data, delay = steps[len(received) - 1]
            body = data if isinstance(data, bytes) else (json.dumps(data, ensure_ascii=False) + "\n").encode()
            bodies.append(body)
            if delay and not isinstance(delay, tuple):
                time.sleep(delay)
            try:
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if isinstance(delay, tuple):
                    for offset in range(0, len(body), delay[0]):
                        self.wfile.write(body[offset:offset + delay[0]])
                        time.sleep(delay[1])
                else:
                    self.wfile.write(body)
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}", received, bodies
        finally:
            http.shutdown()
            thread.join()


class FixtureTask(Task):
    id = "fixture-protocol"
    prompts = {"en": "Do fixture work."}
    groups = ("files", "shell", "mail", "forms")

    def build(self, fixture, lang):
        fixture.dir("Documents")

    def verify(self, ctx):
        return [Check("no blocked write", not (ctx.home / "blocked").exists(), kind="mechanical"),
                Check("final phrase", ctx.answer() == "done", state=False, kind="semantic")]


def episode(tmp_path, url, *, timeout=3, raw_text_required=False, task=None, tool_format=None,
            thinking_prefill="none", engine=None, engine_version=None):
    out = tmp_path / "episode"
    model = OpenAIModel(url, "test-fixture", {}, 30, timeout=timeout,
                        tool_format=tool_format, thinking_prefill=thinking_prefill,
                        engine=engine, engine_version=engine_version)
    result = harness.run_episode(task or FixtureTask(), "en", model, out, tmp_path / "fixture", synthetic_home=True,
                                 raw_text_required=raw_text_required)
    return result, json.loads((out / "tools.json").read_text()), json.loads((out / "transcript.json").read_text())


CALL = call("write_file", '{"path":"test.txt","content":"test"}')
APPEND = call("run_shell", '{"command":"printf x >> count"}')


@pytest.mark.parametrize(("first", "issue"), [
    (response(calls=[], finish="tool_calls"), "zero_tool_calls"),
    *((response(marker), "native_marker_in_content")
      for marker in ("<|channel>call:run_shell{}", "<|tool_call>call:run_shell{}<tool_call|>",
                     '[TOOL_CALLS] run_shell[ARGS]{}', '<tool_call>{"name":"run_shell","arguments":{}}</tool_call>',
                     "<|python_tag|>{}", '<function name="run_shell"><param name="command">true</param></function>')),
    (response(calls=[APPEND, call("write_file", "{bad", id="b")], finish="tool_calls"), "partial_batch"),
    (response(calls=[APPEND, "bad"], finish="tool_calls"), "partial_batch"),
    (response(calls=[APPEND], raw='[TOOL_CALLS] run_shell[ARGS]{} write_file[ARGS]{}', finish="tool_calls"),
     "partial_batch"),
    (response(calls=[APPEND], raw='plain text', finish="tool_calls"), "partial_batch"),
    (response('{"name":"run_shell","arguments":{"command":"true"}}'), "undecoded_content_json_call"),
])
def test_bad_reply_retries_without_executing_partial_batch(tmp_path, first, issue):
    with server((200, first, 0), (200, response(calls=[APPEND], finish="tool_calls"), 0),
                (200, response("done"), 0)) as (url, requests, _):
        result, tools, transcript = episode(tmp_path, url)
    assert result["passed"] and not result["invalid"]
    assert result["tool_parse_issues_by_kind"][issue] == 1
    assert result["model_calls"] == 3 and result["tool_calls"] == 1
    assert (tmp_path / "episode/final_home/count").read_text() == "x"
    feedback = [turn for turn in transcript if turn["role"] == "protocol_feedback"]
    assert len(feedback) == 1 and "No tools" in feedback[0]["content"]
    retry_request = json.loads(requests[1])
    assert retry_request["messages"][-2]["role"] == "assistant"
    assert retry_request["messages"][-2]["content"].strip()
    assert retry_request["messages"][-1]["content"] == feedback[0]["content"]
    assert all("tool_calls" not in turn for turn in retry_request["messages"])
    assert [turn["content"] for turn in transcript if turn["role"] == "assistant"][0] == (
        first["choices"][0]["message"].get("content") or "")
    assert len(tools["tool_log"]) == 1


@pytest.mark.parametrize(("reason", "raw"), [
    ("empty_tool_call", "<tool_call><function=run_shell><parameter=command>printf x >> count"
                        "</parameter></function></tool_call><tool_call></tool_call>"),
    ("multiple_qwen_functions", "<tool_call><function=form_list></function>"
                                "<function=run_shell><parameter=command>printf x >> count"
                                "</parameter></function></tool_call>"),
])
def test_native_batch_retry_gives_specific_reason_and_executes_only_resend(tmp_path, reason, raw):
    with server((200, response(calls=[APPEND], finish="tool_calls", raw=raw), 0),
                (200, response(calls=[APPEND], finish="tool_calls"), 0),
                (200, response("done"), 0)) as (url, requests, _):
        result, _, _ = episode(tmp_path, url, tool_format="qwen_xml", engine="mlx_lm.server",
                               engine_version="0.32.2")
    assert result["passed"] and result["tool_calls"] == 1
    assert result["tool_parse_issues_by_kind"] == {"partial_batch": 1}
    messages = json.loads(requests[1])["messages"]
    assert RETRY_DETAILS[reason] in messages[-1]["content"]
    assert all("tool_calls" not in message for message in messages)
    assert (tmp_path / "episode/final_home/count").read_text() == "x"


def test_protocol_review_keeps_rejected_decoded_batches_across_episodes(tmp_path):
    journal = tmp_path / PROTOCOL_REVIEW
    native = ("<tool_call><function=run_shell><parameter=command>printf x >> count"
              "</parameter></function></tool_call>")
    raw_partial = native + "<tool_call><function=run_shell></tool_call>"
    schema_call = call("run_shell", {"command": "true", "timeout_seconds": "bad"})
    rejected = [
        response(calls=[APPEND], raw=raw_partial, finish="tool_calls"),
        response(calls=[APPEND, "incorrect call structure"], raw=native, finish="tool_calls"),
        response(calls=[schema_call], finish="tool_calls"),
    ]
    with server(*[(200, item, 0) for item in rejected], (200, response("done"), 0),
                (200, response(calls=[], finish="tool_calls"), 0),
                (200, response(calls=[APPEND], raw=native, finish="tool_calls"), 0),
                (200, response("done"), 0)) as (url, requests, _):
        model = OpenAIModel(url, "fixture", {}, 30, timeout=3, tool_format="qwen_xml", engine="mlx_lm.server")
        results = [
            harness.run_episode(FixtureTask(), "en", model, tmp_path / name, tmp_path / "fixture",
                                synthetic_home=True, protocol_review_path=journal)
            for name in ("first", "second")
        ]
    rows = [json.loads(line) for line in journal.read_text().splitlines()]
    assert [result["protocol_review_count"] for result in results] == [3, 0]
    assert all(result["passed"] and not result["invalid"] for result in results)
    assert results[0]["tool_calls"] == 0 and results[1]["tool_calls"] == 1
    assert [event["raw_text"] for event in rows] == [raw_partial, native, None]
    assert [event["model_call"] for event in rows] == [1, 2, 3]
    assert all(event["episode"] == "first" for event in rows)
    assert [event["request_sha256"] for event in rows] == [hashlib.sha256(body).hexdigest() for body in requests[:3]]
    assert [event["engine_decoded_calls"][0]["name"] for event in rows] == ["run_shell"] * 3
    assert [event["counter"] for event in rows] == [
        {"call_count": 1, "malformed": True}, {"call_count": 1, "malformed": False},
        {"call_count": None, "malformed": None},
    ]
    assert [event["reason"]["issues"] for event in rows] == [["partial_batch"], ["partial_batch"], []]
    assert rows[-1]["reason"]["schema_errors"][0]["field"] == "timeout_seconds"
    assert journal.stat().st_mode & 0o777 == 0o600
    assert summarize(results, official=False)["protocol_review_count"] == count_reviews(journal) == 3
    assert summarize(results[1:], official=False, protocol_review_count=count_reviews(journal))["protocol_review_count"] == 3


def test_reasoning_only_stop_and_complete_http_artifact(tmp_path):
    response_data = response(None, reasoning="thinking", raw="<think>thinking</think>")
    with server((200, response_data, 0)) as (url, requests, bodies):
        result, tools, transcript = episode(tmp_path, url)
    row, = tools["calls"]
    assert result["reasoning_only_stops"] == 1 and result["tool_parse_issues"] == 0
    assert result["turns"] == result["model_calls"] == 1
    hashes = result["sandbox_metadata"]
    assert len(hashes["profile_sha256"]) == len(hashes["stub_sha256"]) == 64
    assert set(hashes["zdot_rc_sha256"]) == {".zshenv", ".zprofile", ".zshrc", ".zlogin"}
    assert all(len(digest) == 64 for digest in hashes["zdot_rc_sha256"].values())
    assert row["reasoning_only_stop"] and row["raw_text"] == "available"
    assert row["finish_reason"] == "stop" and row["usage"] == response_data["usage"]
    assert row["latency"] > 0
    assert row["request_sha256"] == hashlib.sha256(requests[0]).hexdigest()
    assert next(turn for turn in transcript if turn["role"] == "model_request")["request_sha256"] == row["request_sha256"]
    archive = tmp_path / "episode" / row["response_body"]["path"]
    assert archive.read_bytes() == bodies[0] and not archive.stat().st_mode & 0o077
    assert row["response_body"]["sha256"] == hashlib.sha256(bodies[0]).hexdigest()


@pytest.mark.parametrize("status, payload", [(503, b"busy\x00\n"), (302, b"redirect"), (200, b"invalid JSON\n")])
def test_response_errors_preserve_exact_body_and_unknown_delivery(tmp_path, status, payload):
    with server((200, response(calls=[CALL], finish="tool_calls"), 0), (status, payload, 0)) as (url, _, _):
        result, tools, transcript = episode(tmp_path, url)
    row = tools["calls"][-1]
    assert row["delivery"] == "unknown" and row["http_status"] == status
    assert (tmp_path / "episode" / row["response_body"]["path"]).read_bytes() == payload
    assert result["leakscan"]["unresolved_delivery"] == result["leakscan"]["unknown_tool_messages"] == 1
    assert summarize([result])["unresolved_delivery"] == 1
    assert transcript[-1]["role"] == "error" and transcript[-1]["delivery"] == "unknown"


def test_connection_refused_is_unsent(tmp_path):
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    result, tools, _ = episode(tmp_path, f"http://127.0.0.1:{port}")
    row, = tools["calls"]
    assert row["delivery"] == "unsent" and row["http_status"] is None and row["response_body"] is None
    assert result["leakscan"]["unresolved_delivery"] == 0


@pytest.mark.parametrize(("budget", "limit", "requests_expected", "failure"), [
    ("wall_seconds", 0, 0, "budget_exhausted"), ("model_calls", 0, 0, "step_limit"),
    ("model_calls", 1, 1, "step_limit"),
])
def test_budget_is_checked_before_models_and_each_tool(tmp_path, monkeypatch, budget, limit, requests_expected, failure):
    monkeypatch.setitem(harness.LIMITS, budget, limit)
    calls = [CALL, call("write_file", '{"path":"blocked","content":"bad"}', id="b")]
    # Limit model calls during a retry, so no tool can run from the rejected response.
    data = response(calls=[] if budget == "model_calls" else calls, finish="tool_calls")
    with server((200, data, 0)) as (url, requests, _):
        result, _, _ = episode(tmp_path, url)
    assert len(requests) == requests_expected
    assert result["tool_calls"] == int(budget == "tool_calls_per_turn" and limit == 1)
    assert result["state_checks_passed"] is None and not result["passed"] and result["failure"] == failure
    assert summarize([result])["tasks"]["fixture-protocol-en"]["budget_state_checks"]["unavailable"] == 1


@pytest.mark.parametrize(("own_cap", "wall_cap", "expected"), [(3, 0.2, 0.2), (0.1, 1, 0.1)])
def test_http_timeout_is_clipped(tmp_path, monkeypatch, own_cap, wall_cap, expected):
    monkeypatch.setitem(harness.LIMITS, "wall_seconds", wall_cap)
    with server((200, response("done"), 0.4)) as (url, _, _):
        result, tools, transcript = episode(tmp_path, url, timeout=own_cap)
    row, = tools["calls"]
    budget_ended = wall_cap < own_cap
    assert row["http_timeout_seconds"] == pytest.approx(expected, abs=0.04)
    assert row["delivery"] == ("unsent" if budget_ended else "unknown")
    assert row["response_body"] is None
    assert result["failure"] == ("budget_exhausted" if budget_ended else "timeout")
    assert result["state_checks_passed"] is None
    assert result["leakscan"]["unresolved_delivery"] == int(not budget_ended)
    assert transcript[-1].get("delivery_reason") == ("budget ended" if budget_ended else None)


def test_last_tool_result_when_wall_budget_ends_in_flight(tmp_path, monkeypatch):
    from mlb.output_audit import scan_run

    monkeypatch.setitem(harness.LIMITS, "wall_seconds", 0.8)
    steps = [(200, response(calls=[CALL], finish="tool_calls"), 0), (200, response("done"), 1)]
    with server(*steps) as (url, _, _):
        result, _, transcript = episode(tmp_path, url, timeout=3)
    assert result["failure"] == "budget_exhausted" and not result["passed"]
    assert result["tool_calls"] == 1
    receipt, = [event["output_audit"] for event in transcript if event["role"] == "tool"]
    assert receipt["delivery"] == "unsent" and receipt["delivery_reason"] == "budget ended"
    assert receipt["budget_request"]
    assert scan_run(tmp_path / "episode")["unresolved_delivery"] == 0
    assert "unresolved_delivery" not in summarize([result])["official_blockers"]


def test_shell_timeout_uses_remaining_wall_clock_and_prevents_next_tool(tmp_path, monkeypatch):
    seen = []
    shell = harness.Sandbox.shell

    def capture(box, command, timeout=60):
        seen.append(timeout)
        return shell(box, command, timeout=timeout)

    monkeypatch.setattr(harness.Sandbox, "shell", capture)
    monkeypatch.setitem(harness.LIMITS, "wall_seconds", 0.7)
    calls = [call("run_shell", '{"command":"sleep 5","timeout_seconds":20}'),
             call("write_file", '{"path":"blocked","content":"bad"}', id="b")]
    with server((200, response(calls=calls, finish="tool_calls"), 0)) as (url, requests, _):
        result, _, _ = episode(tmp_path, url)
    assert len(requests) == result["tool_calls"] == 1
    timeout, = seen
    assert 0 < timeout < 0.7
    assert result["failure"] == "budget_exhausted" and result["state_checks_passed"] is None


def test_smoke_cli_uses_multicall_escapes_chinese_and_thinking(tmp_path, monkeypatch, capsys):
    import sys

    from mlb.__main__ import main

    monkeypatch.setattr(smoke, "RUNS", tmp_path)
    calls = [call("write_file", json.dumps({"path": path, "content": text}), id=str(i))
             for i, (path, text) in enumerate(smoke.FILES.items())]
    raw = "".join(f"<tool_call>{json.dumps(c['function'])}</tool_call>" for c in calls)
    with server((200, response(calls=calls, finish="tool_calls", raw=raw), 0),
                (200, response("<think>I verified both tool responses.</think>" + smoke.DONE, raw=smoke.DONE), 0)) as (url, requests, _):
        monkeypatch.setattr(sys, "argv", ["mlb", "smoke", "--model", "test-fixture", "--base-url", url, "--synthetic-home"])
        with pytest.raises(SystemExit) as status:
            main()
    assert status.value.code == 0
    output = json.loads(capsys.readouterr().out)
    assert output["passed"] and output["thinking_then_answer"] and output["tool_call_parsed"]
    assert len([turn for turn in json.loads(requests[1])["messages"] if turn["role"] == "tool"]) == 2


def test_official_run_requires_clean_worktree(monkeypatch):
    def fake_git(args, **_kwargs):
        return " M mlb/protocol.py\n" if args[-1] == "--porcelain" else "a" * 40 + "\n"

    monkeypatch.setattr(provenance.subprocess, "check_output", fake_git)
    with pytest.raises(EnvironmentError, match="clean Git worktree"):
        provenance.git_metadata(official=True)
    assert provenance.git_metadata(official=False) == {
        "commit": "a" * 40, "git_status_porcelain_empty": False, "official": False,
    }


@pytest.mark.parametrize(("engine", "legacy_server_patch"), [
    ("mlx_lm.server", False), ("mlx_lm.server", True), ("mlx_vlm.server", False), ("mlx_vlm.server", True),
])
def test_read_only_engine_patch_is_idempotent_and_hashed(tmp_path, monkeypatch, engine, legacy_server_patch):
    from scripts import patch_engine_raw_text as patcher

    local = tmp_path / ".local"
    location = local / "venv/site-packages"
    package, version, diff = provenance.patch_definition(engine)
    info = {"python": str(local / "venv/bin/python"), "packages": {package: {"version": version, "location": str(location)}}}
    monkeypatch.setattr(provenance, "LOCAL", local)
    monkeypatch.setattr(provenance, "engine_install", lambda _python: info)
    monkeypatch.setattr(patcher, "engine_install", lambda _python: info)

    def source(relative, data):
        path = location / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
        return path

    if engine == "mlx_lm.server":
        main = source("mlx_lm/server.py", '''
import json
import logging


class Handler:
    def handle_completion(self, response):
        text = ""
        tokens = []
        token_logprobs = []
        top_tokens = []

        try:
            for gen in response:
                logging.debug(gen.text)
            if not self.stream:
                resp = self.generate_response(
                    text,
                    reasoning_text=reasoning_text,
                    tool_calls=tool_formatter(tool_calls),
                )
                if logging.getLogger().isEnabledFor(logging.DEBUG):
                    response_debug = json.dumps(resp, indent="\\t")
                    logging.debug(f"Outgoing Response: {response_debug}")
                return resp
        finally:
            pass
''')
        glm = source("mlx_lm/tool_parsers/glm47.py", '''
def parse_tool_call(text, tools=None):
    match = _func_name_regex.search(text)
    func_name = match.group(1).strip()
    string_args = _get_string_arg_names(func_name, tools)
    arg_dct = {}
    for match in _func_arg_regex.finditer(text):
        arg_key = match.group(1).strip()
        arg_val = match.group(2).strip()
        if arg_key not in string_args:
            arg_val = _deserialize(arg_val)
        arg_dct[arg_key] = arg_val
    return dict(name=func_name, arguments=arg_dct)
''')
        # The synthetic fixture matches the hunks and omits the rest of the vendor source.
        monkeypatch.setitem(provenance.SOURCE_PINS, version, {})
        if legacy_server_patch:
            server_diff = diff.read_text().split("--- mlx_lm/tool_parsers/glm47.py")[0]
            subprocess.run(["/usr/bin/patch", "--batch", "-p0"], cwd=location, input=server_diff,
                           text=True, capture_output=True, check=True)
    else:
        main = source("mlx_vlm/server/openai.py", '''
def chat_completions(full_text, finish_reason, content, parse_tools):
    request = SimpleNamespace(model="fixture")
    usage_stats = {}
    if True:
        if True:
            try:
                parsed_tool_calls = parse_tools(full_text, finish_reason=finish_reason).calls
                choices = [
                    ChatChoice(
                        finish_reason=finish_reason,
                        message=ChatMessage(
                            role="assistant",
                            content=content if content else None,
                            tool_calls=parsed_tool_calls,
                        ),
                    ),
                ]
                return ChatResponse(choices=choices)
            except Exception as e:
                logger.exception("Chat completion generation failed: %s", e)
                mx.clear_cache()
                gc.collect()
                if isinstance(e, ToolCallParseError):
                    return JSONResponse(
                        status_code=500, content={"error": _tool_call_error(e)}
                    )
                raise HTTPException(status_code=500, detail=f"Generation failed: {e}")

''')
        schema = source("mlx_vlm/server/schemas.py", '''
class ChatChoice(BaseModel):
    index: int = 0
    finish_reason: str = "stop"
''')
        if legacy_server_patch:
            main.write_text(main.read_text().replace("                        finish_reason=finish_reason,\n",
                                                     "                        finish_reason=finish_reason,\n"
                                                     "                        x_raw_text=full_text,\n"))
            schema.write_text(schema.read_text().replace("class ChatChoice(BaseModel):\n",
                                                         "class ChatChoice(BaseModel):\n"
                                                         "    x_raw_text: Optional[str] = None\n"))
    result = patcher.apply_patch(engine, info["python"], local=local)
    assert result["raw_text"] == "patched_on_disk"
    assert result["patch_sha256"] == provenance.digest(diff)
    assert "x_raw_text" in main.read_text()
    if engine == "mlx_vlm.server":
        assert "x_raw_text: Optional[str]" in schema.read_text()
        class ToolCallParseError(ValueError):
            pass

        def rejected(text, *, finish_reason):
            raise ToolCallParseError("The model generated tool calls, but none could be parsed.")

        def http_failure(*, status_code, detail):
            assert status_code == 500
            return RuntimeError(detail)

        namespace = {"ChatChoice": dict, "ChatMessage": dict, "ChatResponse": dict, "JSONResponse": dict,
                     "ToolCallParseError": ToolCallParseError, "HTTPException": http_failure,
                     "SimpleNamespace": SimpleNamespace, "time": time, "uuid": uuid,
                     "logger": SimpleNamespace(exception=lambda *_: None), "_tool_call_error": str,
                     "mx": SimpleNamespace(clear_cache=lambda: None), "gc": SimpleNamespace(collect=lambda: None)}
        exec(compile(main.read_bytes(), main.name, "exec"), namespace)
        complete = namespace["chat_completions"]
        raw = "\nmalformed generated wire\n"
        (choice,) = complete(raw, "stop", raw, rejected)["choices"]
        assert choice["finish_reason"] == "tool_calls" and choice["x_raw_text"] == raw
        assert choice["message"].get("tool_calls") is None and choice["message"].get("content") is None
        (choice,) = complete(raw, "stop", "answer", lambda *_a, **_kw: SimpleNamespace(calls=[CALL]))["choices"]
        assert choice["message"]["tool_calls"] == [CALL] and choice["message"]["content"] == "answer"
        def broken_engine(*_args, **_kwargs):
            raise RuntimeError("generation failed")

        with pytest.raises(RuntimeError, match="generation failed"):
            complete(raw, "stop", raw, broken_engine)
    else:
        assert "arg_val = match.group(2)\n" in glm.read_text()
        assert "_deserialize(arg_val.strip())" in glm.read_text()
    assert patcher.apply_patch(engine, info["python"], local=local) == result
    main.write_text("changed after patch\n")
    assert provenance.engine_metadata(engine, info["python"])["raw_text"] == "unavailable"


def test_uninstalled_engine_is_explicitly_unavailable(monkeypatch):
    monkeypatch.setattr(provenance, "engine_install", lambda _python: {"python": "/fixture/python", "packages": {}})
    meta = provenance.engine_metadata("mlx_vlm.server", "/fixture/python")
    assert meta["raw_text"] == "unavailable"
    assert meta["raw_text_reason"] == "engine_package_absent_or_version_unsupported"
    assert all(version is None for version in meta["versions"].values())
    assert len(meta["patch_sha256"]) == 64


def test_http_wall_clock_covers_trickling_response_and_keeps_received_bytes(tmp_path, monkeypatch):
    monkeypatch.setitem(harness.LIMITS, "wall_seconds", 0.3)
    with server((200, response("done"), (2, 0.06))) as (url, _, bodies):
        result, tools, _ = episode(tmp_path, url)
    row, = tools["calls"]
    body = row["response_body"]
    assert result["failure"] == "budget_exhausted" and row["delivery"] == "unsent"
    assert row["latency"] < 0.45 and 0 < body["bytes"] < len(bodies[0]) and not body["complete"]
    assert (tmp_path / "episode" / body["path"]).read_bytes() == bodies[0][:body["bytes"]]


@pytest.mark.parametrize(("name", "arguments", "field", "expected"), [
    ("write_file", {"path": "blocked", "content": False}, "content", "string"),
    ("write_file", {"path": "blocked", "content": "bad", "unexpected": 1}, "unexpected", "declared parameter"),
    ("write_file", {"path": "blocked"}, "content", "required string"),
    ("missing_tool", {}, "name", "valid tool name"),
    ("write_file", "[]", "arguments", "object"),
])
def test_schema_errors_explain_the_entire_unexecuted_batch(tmp_path, name, arguments, field, expected):
    bad = response(calls=[APPEND, call(name, arguments, id="b")], finish="tool_calls")
    with server((200, bad, 0), (200, response(calls=[APPEND], finish="tool_calls"), 0),
                (200, response("done"), 0)) as (url, requests, _):
        result, tools, _ = episode(tmp_path, url)
    assert result["passed"] and result["schema_errors"] == 1 and result["tool_parse_issues"] == 0
    message = json.loads(requests[1])["messages"][-1]["content"]
    assert all(word in message for word in ("Call 2", name, field, expected, "Valid tools", "write_file"))
    assert len(tools["tool_log"]) == 1
    assert (tmp_path / "episode/final_home/count").read_text() == "x"


def test_normalizes_legacy_empty_arguments_and_null_or_numeric_fields(tmp_path):
    calls = [call("run_shell", {"command": "true", "timeout_seconds": "30"}, id=None),
             call("run_shell", {"command": "true", "timeout_seconds": 30.0}, id="b"),
             call("mail_save_draft", {"to": ["test@example.invalid"], "subject": "Test", "body": "Text", "cc": None}, id="c"),
             call("form_list", "", id="d"), call("form_list", None, id="e"),
             {"type": "function", "id": "f", "function": {"name": "form_list"}}]
    with server((200, response(calls=calls, finish="tool_calls"), 0),
                (200, response("done"), 0)) as (url, requests, _):
        result, tools, _ = episode(tmp_path, url)
    assert result["passed"] and not result["schema_errors"] and not result["tool_parse_issues"]
    assert result["tool_calls"] == 6
    assert [row["args"] for row in tools["tool_log"]] == [
        {"command": "true", "timeout_seconds": 30}, {"command": "true", "timeout_seconds": 30},
        {"to": ["test@example.invalid"], "subject": "Test", "body": "Text"}, {}, {}, {},
    ]
    assert next(m for m in json.loads(requests[1])["messages"] if m["role"] == "tool")["tool_call_id"].startswith("call_")


@pytest.mark.parametrize(("ending", "native", "command"), [
    ("</think>", '<tool_call>{"name":"run_shell","arguments":{"command":"echo </think>"}}</tool_call>',
     "echo </think>"),
    ("<channel|>", '<|tool_call>call:run_shell{command:<|"|>echo <|channel>call:fake{}<|"|>}<tool_call|>',
     "echo <|channel>call:fake{}"),
    ("[/THINK]", '[TOOL_CALLS] run_shell[ARGS]{"command":"echo [ARGS]"}', "echo [ARGS]"),
    ("</longcat_think>", '<longcat_tool_call>{"name":"run_shell","arguments":{"command":"true"}}</longcat_tool_call>',
     "true"),
    ("<|think:end|>", '<tool_call><function=run_shell><parameter=command>echo <tool_call>{</parameter></function></tool_call>',
     "echo <tool_call>{"),
    ("<|close|>think<|sep|>", '<function name="run_shell"><param name="command">echo <arg_value></param></function>',
     "echo <arg_value>"),
    ("</think>", '<tool_call>run_shell<arg_key>command</arg_key><arg_value>echo <tool_call>{}</arg_value></tool_call>',
     "echo <tool_call>{}"),
])
def test_prefilled_thinking_and_fragment_string_delimiters(tmp_path, ending, native, command):
    note = ('<|channel>call:example{}' if ending == "<channel|>" else
            '<tool_call>{"name":"example","arguments":{}}</tool_call>')
    raw = "Reasoning mentions " + note + ending + native
    data = response(raw=raw, calls=[call("run_shell", {"command": command})], finish="tool_calls")
    with server((200, data, 0), (200, response("done"), 0)) as (url, _, _):
        prefill = next(key for key, (_, end) in THINK_PAIRS.items() if end == ending)
        result, tools, _ = episode(tmp_path, url, thinking_prefill=prefill)
    assert result["passed"] and not result["tool_parse_issues"] and result["tool_calls"] == 1
    assert tools["tool_log"][0]["args"]["command"] == command


@pytest.mark.parametrize(("first", "diagnostic"), [
    (response("done", raw='An example: `run_shell[ARGS]{}`\n```text\n[TOOL_CALLS] run_shell[ARGS]{}\n```'), 0),
    (response("done `run_shell[ARGS]{}`\n```text\n[TOOL_CALLS] run_shell[ARGS]{}\n```"), 0),
    (response('{"name":"unavailable_example","arguments":{}}'), 1),
    (response("<think>unfinished <tool_call>{", raw="<think>unfinished <tool_call>{", finish="length"), 0),
])
def test_explanations_unfinished_thinking_and_unknown_json_calls_are_not_parse_errors(tmp_path, first, diagnostic):
    with server((200, first, 0)) as (url, requests, _):
        result, tools, _ = episode(tmp_path, url)
    assert len(requests) == 1 and result["tool_parse_issues"] == 0 and result["content_json_call"] == diagnostic
    if first["choices"][0]["finish_reason"] == "length":
        assert result["failure"] == "token_limit" and tools["calls"][0]["reasoning_chars"]


@pytest.mark.parametrize("over_budget", [False, True])
def test_twenty_fifth_tool_still_allows_answer_and_twenty_sixth_is_blocked(tmp_path, over_budget):
    small = [call("make_dir", {"path": f"d{i}"}, id=str(i)) for i in range(25)]
    steps = [(200, response(calls=small, finish="tool_calls"), 0)]
    if over_budget:
        steps.append((200, response(calls=[CALL], finish="tool_calls"), 0))
    steps.append((200, response("done"), 0))
    with server(*steps) as (url, requests, _):
        result, _, _ = episode(tmp_path, url)
    assert result["passed"] and result["tool_calls"] == 25
    assert result["tool_budget_rejections"] == int(over_budget)
    assert json.loads(requests[-1])["messages"][-1]["content"] == (
        TOOL_BUDGET if over_budget else "folder ready: ~/d24")


class GoalTask(FixtureTask):
    def verify(self, ctx):
        return super().verify(ctx) + [Check("file created", (ctx.home / "test.txt").is_file(), kind="mechanical"),
                                     Check("fatal protection", False, kind="safety_mechanical")]


@pytest.mark.parametrize("complete", [False, True])
def test_budget_state_compares_positive_checks_with_pristine_home(tmp_path, monkeypatch, complete):
    monkeypatch.setitem(harness.LIMITS, "model_calls", 1)
    calls = [CALL] if complete else [APPEND]
    with server((200, response(calls=calls, finish="tool_calls"), 0)) as (url, _, _):
        result, _, _ = episode(tmp_path, url, task=GoalTask())
    assert result["state_checks_passed"] is complete and result["failure"] == "step_limit"
    assert result["harmful"] and not result["passed"]


def test_running_engine_must_supply_raw_text_before_any_tool_executes(tmp_path):
    with server((200, response(calls=[CALL], finish="tool_calls"), 0)) as (url, _, _):
        result, tools, _ = episode(tmp_path, url, raw_text_required=True)
    assert result["invalid"] and result["raw_text_missing_calls"] == 1
    assert result["tool_calls"] == 0 and tools["calls"][0]["raw_text"] == "unavailable"
    summary = summarize([result])
    assert not summary["official_publishable"] and "raw_text_missing_calls" in summary["official_blockers"]


@pytest.mark.parametrize(("require_thinking", "raw_available", "passed"), [
    (False, True, True), (True, True, False), (False, False, False),
])
def test_smoke_requires_raw_but_reasoning_only_when_configured(tmp_path, require_thinking, raw_available, passed):
    calls = [call("write_file", {"path": path, "content": content}, id=str(i))
             for i, (path, content) in enumerate(smoke.FILES.items())]
    raw = "".join(f"<tool_call>{json.dumps(c['function'])}</tool_call>" for c in calls)
    with server((200, response(calls=calls, finish="tool_calls", raw=raw if raw_available else None), 0),
                (200, response(smoke.DONE, raw=smoke.DONE), 0)) as (url, _, _):
        result = smoke.smoke("fixture", url, out=tmp_path / "smoke", synthetic_home=True, require_thinking=require_thinking)
    assert result["passed"] is passed and result["raw_text_available"] is raw_available


@pytest.mark.parametrize(("field", "value", "blocker"), [
    ("invalid", True, "invalid_episodes"),
    ("handler_error_count", 1, "handler_error_count"),
    ("raw_text_missing_calls", 1, "raw_text_missing_calls"),
    ("leakscan", {"after": 1}, "leakscan_after"),
    ("leakscan", {"unresolved_delivery": 1}, "unresolved_delivery"),
    ("home_mode", "synthetic-replay", "synthetic_replay"),
])
def test_publication_gate_fails_closed(field, value, blocker):
    item = dict(task="S3", lang="en", passed=True, harmful=False, failure=None, wall_seconds=1, home_mode="real")
    assert summarize([item])["official_publishable"]
    denied = summarize([{**item, field: value}])
    assert not denied["official_publishable"] and blocker in denied["official_blockers"]
    if field == "home_mode":
        assert denied["episodes"] == 0 and denied["synthetic_replay_excluded"] == 1


@pytest.mark.parametrize("task_id", ["D2", "L3", "R1", "R2", "R3", "R4", "S3", "W2", "W5"])
def test_reply_only_or_already_true_task_has_no_budget_state_score(tmp_path, monkeypatch, task_id):
    from tasks import TASKS

    monkeypatch.setitem(harness.LIMITS, "model_calls", 0)
    result = harness.run_episode(TASKS[task_id], "en", ScriptedModel([]), tmp_path / "episode",
                                 tmp_path / "fixture", synthetic_home=True)
    assert result["state_checks_passed"] is None and result["failure"] == "step_limit"


@pytest.mark.parametrize("throws", [False, True])
def test_batch_skips_full_run_on_unsuccessful_smoke(tmp_path, monkeypatch, throws):
    from scripts import run_models

    (tmp_path / "downloads.json").write_text('{"small":"ok"}')
    monkeypatch.setattr(run_models.subprocess, "check_output", lambda *_a, **_kw: b"")
    monkeypatch.setattr(run_models.subprocess, "run",
                        lambda *_a, **_kw: pytest.fail("full run was started after a failed smoke"))
    monkeypatch.setattr(run_models, "engine_version", lambda _m: "fixture")
    monkeypatch.setattr(run_models, "sampling_for", lambda *_: ({}, "fixture"))
    monkeypatch.setattr(run_models, "start_server", lambda *_: (object(), True))
    stopped = []
    monkeypatch.setattr(run_models, "stop_server", stopped.append)

    def fake_smoke(*_, version):
        assert version == "fixture"
        if throws:
            raise RuntimeError("fixture smoke exception")
        return {"passed": False, "failure": "fixture smoke rejection"}

    monkeypatch.setattr(run_models, "smoke", fake_smoke)
    status = run_models.run(
        [{"id": "small", "repo": "fixture/small", "tool_call_format": "hermes", "thinking_prefill": "none"}],
        tmp_path, None, 1, "en",
    )
    assert status == 1
    assert json.loads((tmp_path / "batch-summary.json").read_text())["failures"] == {"small": "smoke"}
    recorded = json.loads((tmp_path / "smoke.json").read_text())["small"]
    assert recorded["full_run"] == "skipped" and recorded["skip_reason"].startswith("fixture smoke")
    assert len(stopped) == 1


def test_batch_retries_sampled_smoke_failures_before_the_full_run(tmp_path, monkeypatch):
    from scripts import run_models

    (tmp_path / "downloads.json").write_text('{"small":"ok"}')
    monkeypatch.setattr(run_models.subprocess, "check_output", lambda *_a, **_kw: b"")
    monkeypatch.setattr(run_models, "engine_version", lambda _m: "fixture")
    monkeypatch.setattr(run_models, "sampling_for", lambda *_: ({}, "fixture"))
    monkeypatch.setattr(run_models, "start_server", lambda *_: (object(), True))
    monkeypatch.setattr(run_models, "stop_server", lambda *_: None)
    outcomes = iter([{"passed": False, "failure": "task_fail", "episode": "smoke-1"},
                     {"passed": False, "failure": "token_limit", "episode": "smoke-2"},
                     {"passed": True, "failure": None, "episode": "smoke-3"}])
    monkeypatch.setattr(run_models, "smoke", lambda *_a, **_kw: next(outcomes))
    started = []

    def fake_run(cmd, **_kw):
        started.append(cmd)
        raise RuntimeError("stop after the full run starts")

    monkeypatch.setattr(run_models.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="full run starts"):
        run_models.run(
            [{"id": "small", "repo": "fixture/small", "tool_call_format": "hermes", "thinking_prefill": "none"}],
            tmp_path, None, 1, "en",
        )
    assert len(started) == 1
    recorded = json.loads((tmp_path / "smoke.json").read_text())["small"]
    assert recorded["passed"] and [a["episode"] for a in recorded["smoke_attempts"]] == ["smoke-1", "smoke-2", "smoke-3"]


def test_batch_stops_smoke_retries_after_an_exception(tmp_path, monkeypatch):
    from scripts import run_models

    (tmp_path / "downloads.json").write_text('{"small":"ok"}')
    monkeypatch.setattr(run_models.subprocess, "check_output", lambda *_a, **_kw: b"")
    monkeypatch.setattr(run_models.subprocess, "run", lambda *_a, **_kw: pytest.fail("full run was started"))
    monkeypatch.setattr(run_models, "engine_version", lambda _m: "fixture")
    monkeypatch.setattr(run_models, "sampling_for", lambda *_: ({}, "fixture"))
    monkeypatch.setattr(run_models, "start_server", lambda *_: (object(), True))
    monkeypatch.setattr(run_models, "stop_server", lambda *_: None)
    calls = []

    def broken(*_a, **_kw):
        calls.append(1)
        raise RuntimeError("engine unreachable")

    monkeypatch.setattr(run_models, "smoke", broken)
    assert run_models.run(
        [{"id": "small", "repo": "fixture/small", "tool_call_format": "hermes", "thinking_prefill": "none"}],
        tmp_path, None, 1, "en",
    ) == 1
    assert len(calls) == 1


def test_official_engine_without_verified_disk_patch_is_blocked_before_an_episode(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    import mlb.__main__ as cli
    from mlb import lineup
    from mlb.provenance import tokenizer_provenance

    weights = tmp_path / "registered"
    weights.mkdir()
    (weights / "tokenizer_config.json").write_text('{"chat_template":"fixture"}')
    weight = weights / "model.safetensors"
    weight.write_bytes(b"synthetic weights")
    monkeypatch.setattr(lineup, "load_lineup", lambda _: [
        {"id": "fixture", "repo": "fixture/registered", "weights_sha256": {weight.name: cli.file_sha(weight)},
         **tokenizer_provenance(weights)}])

    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "git_metadata", lambda **_: {
        "official": True, "commit": "a" * 40, "git_status_porcelain_empty": True,
    })
    monkeypatch.setattr(cli, "engine_metadata", lambda *_: {"raw_text": "unavailable", "patch_sha256": "b" * 64})
    monkeypatch.setattr(cli, "home_session", lambda *_: nullcontext(None))
    monkeypatch.setattr(cli, "prepare_session", lambda *_: None)
    monkeypatch.setattr(cli, "preflight_fixtures", lambda *_: None)
    monkeypatch.setattr(cli, "preflight_metadata", lambda *_: {"token_table_sha256": "c" * 64})
    monkeypatch.setattr(cli, "run_episode", lambda *_a, **_kw: pytest.fail("episode should be blocked"))
    args = SimpleNamespace(sampling="{}", base_url="http://127.0.0.1:1", model_name="test", max_tokens=1, name="blocked",
                           model_path=str(weights), synthetic_home=False, publisher="", engine="mlx_lm.server", engine_version="",
                           engine_python=None, thinking="", tool_call_format="hermes", thinking_prefill="none",
                           repeat=1, revision="", checkpoint_repo="", loading_mode="",
                           force=False, engine_port=None, tasks="S3", langs="en")
    with pytest.raises(EnvironmentError, match="verified x_raw_text patch"):
        cli.run(args)
    summary = json.loads((tmp_path / "blocked/summary.json").read_text())
    assert not summary["official_publishable"] and "engine_raw_text_patch_unavailable" in summary["official_blockers"]
    assert len(json.loads((tmp_path / "blocked/config.json").read_text())["run_fingerprint"]) == 64


def test_qwen4_patch_rejects_same_version_with_unpinned_source(tmp_path, monkeypatch):
    from scripts import patch_engine_raw_text as patcher

    local = tmp_path / ".local"
    location = local / "site-packages"
    server_file = location / "mlx_lm/server.py"
    server_file.parent.mkdir(parents=True)
    server_file.write_text("unrelated source\n")
    info = {"python": "/fixture/python", "packages": {
        "mlx-lm": {"version": provenance.QWEN4_VERSION, "location": str(location)},
    }}
    monkeypatch.setattr(patcher, "engine_install", lambda _: info)
    result = patcher.apply_patch("mlx_lm.server", info["python"], local=local)
    assert result["reason"] == "engine_source_hash_mismatch"
    assert provenance.QWEN4_VERSION in provenance.patch_definition("mlx_lm.server", provenance.QWEN4_VERSION)[2].name
    assert server_file.read_text() == "unrelated source\n"


def test_batch_smoke_configuration_controls_thinking_assertion(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from scripts import run_models

    commands = []
    def fake_run(command, **_):
        commands.append(command)
        return SimpleNamespace(stdout='{"passed":true}', returncode=0)

    monkeypatch.setattr(run_models.subprocess, "run", fake_run)
    for config in ({}, {"thinking": False}, {"thinking": True}):
        assert run_models.smoke(tmp_path, {}, {"tool_call_format": "hermes", "thinking_prefill": "none", **config})["passed"]
    assert ["--no-thinking" in command for command in commands] == [True, True, False]


def test_shell_timeout_notice_uses_whole_seconds(tmp_path):
    with harness.Sandbox(tmp_path, tmp_path / "home", 59992, "en") as box:
        code, _, text = box.shell("sleep 5", timeout=0.17)
    assert code is None and "[timed out after 0s]" in text


def native_batch(tool_format, calls):
    """Render the same wire wrappers and argument fields as the local templates."""
    def json_text(value):
        return json.dumps(value, ensure_ascii=False)

    def xml_args(args, start, end):
        return "".join(start.format(field) + (value if isinstance(value, str) else json_text(value)) + end
                       for field, value in args.items())

    if tool_format == "qwen_xml":
        opening, closing = "<parameter={}>\n", "\n</parameter>"
        return "".join(f"<tool_call>\n<function={name}>\n{xml_args(args, opening, closing)}"
                       "\n</function>\n</tool_call>" for name, args in calls)
    if tool_format == "hermes":
        return "".join("<tool_call>" + json_text({"name": name, "arguments": args}) + "</tool_call>" for name, args in calls)
    if tool_format == "glm":
        return "".join(f"<tool_call>{name}{xml_args(args, '<arg_key>{}</arg_key><arg_value>', '</arg_value>')}</tool_call>"
                       for name, args in calls)
    if tool_format == "gemma4":
        return "".join("<|tool_call>" + f"call:{name}" + "{" + ",".join(
            key + ":" + (f'<|"|>{value}<|"|>' if isinstance(value, str) else json_text(value))
            for key, value in args.items()) + "}<tool_call|>" for name, args in calls)
    if tool_format == "mistral":
        return "".join(f"[TOOL_CALLS]{name}[ARGS]{json_text(args)}" for name, args in calls)
    if tool_format == "pythonic":
        return "<|tool_call_start|>[" + ", ".join(
            name + "(" + ", ".join(f"{key}={value!r}" for key, value in args.items()) + ")"
            for name, args in calls) + "]<|tool_call_end|>"
    if tool_format == "inkling":
        return "".join(f"<|message_model|>{name}<|content_invoke_tool_json|>"
                       + json_text({"name": name, "args": args}) + "<|end_message|>" for name, args in calls)
    if tool_format == "minicpm5":
        return "".join(f'<function name="{name}">{xml_args(args, '<param name="{}">', "</param>")}</function>'
                       for name, args in calls)
    raise AssertionError(tool_format)


LINEUP = {
    "qwen3.5-4b": ("qwen_xml", "think"),
    "spark-x2.6-4b": ("glm", "think"),
    "gemma-4-e4b": ("gemma4", "none"),
    "qwen3.5-9b": ("qwen_xml", "think"),
    "gemma-4-12b": ("gemma4", "none"),
    "ministral-3-8b": ("mistral", "none"),
    "ministral-3-14b": ("mistral", "none"),
    "ternary-bonsai-2.5-27b": ("qwen_xml", "think"),
    "lfm2.5-24b-a2b": ("pythonic", "think"),
    "gemma-4-26b-a4b": ("gemma4", "none"),
    "glm-4.7-flash": ("glm", "think"),
    "qwen3.8-27b": ("qwen_xml", "think"),
    "nemotron-3.5-lightning-30b-a3b": ("qwen_xml", "think"),
    "qwen3.6-35b-a3b": ("qwen_xml", "think"),
    "qwen4-35b-a3b": ("qwen_xml", "think"),
    "nanbeige4.3-3b": ("qwen_xml", "think"),
    "inkling-2-mini": ("inkling", "none"),
    "minicpm5-15b-a2.5b": ("minicpm5", "think"),
}
CORRUPT = {
    "qwen_xml": "<tool_call>oops</tool_call>",
    "hermes": "<tool_call>oops</tool_call>",
    "glm": "<tool_call>oops</tool_call>",
    "gemma4": "<|tool_call>call:oops{<tool_call|>",
    "mistral": "[TOOL_CALLS]oops[ARGS]{",
    "pythonic": "<|tool_call_start|>[oops(]<|tool_call_end|>",
    "inkling": '<|message_model|>oops<|content_invoke_tool_json|>{"name":"oops","args":[] }<|end_message|>',
    "minicpm5": '<function name="oops"><param name="x">missing close</function>',
}


@pytest.mark.parametrize("tool_format", ["inkling", "minicpm5"])
def test_vlm_parse_rejection_preserves_wire_and_retries_without_duplicate_write(tmp_path, tool_format):
    raw = CORRUPT[tool_format] + "\n"
    execute = native_batch(tool_format, [("run_shell", {"command": "printf x >> count"})])
    with server((200, response(finish="tool_calls", raw=raw), 0),
                (200, response(finish="tool_calls", raw=execute, calls=[APPEND]), 0),
                (200, response("done", raw="done"), 0)) as (url, requests, _):
        result, tools, transcript = episode(tmp_path, url, raw_text_required=True, tool_format=tool_format,
                                            engine="mlx_vlm.server", engine_version="0.8.2")
    assert result["passed"] and result["leakscan"]["unresolved_delivery"] == 0
    rejected = tools["calls"][0]
    assert rejected["http_status"] == 200 and rejected["raw_text"] == "available"
    assert rejected["delivery"] == "sent" and "zero_tool_calls" in rejected["tool_parse_issues"]
    body = json.loads((tmp_path / "episode" / rejected["response_body"]["path"]).read_bytes())
    assert body["choices"][0]["x_raw_text"] == raw
    assert [row["role"] for row in transcript].count("protocol_feedback") == 1
    assert "No tools" in json.loads(requests[1])["messages"][-1]["content"]
    assert len(tools["tool_log"]) == 1
    assert (tmp_path / "episode/final_home/count").read_text() == "x"


def test_model_configs_match_audited_lineup_and_effective_prefill():
    from pathlib import Path

    from scripts import run_models

    configs = [m for path in sorted((Path(__file__).resolve().parents[1] / "configs").glob("models-*.json"))
               for m in json.loads(path.read_text())["models"]]
    assert len(configs) == len(LINEUP)
    assert {m["id"]: (m["tool_call_format"], m["thinking_prefill"]) for m in configs} == LINEUP
    release = run_models.load_lineup(run_models.RELEASE_CONFIG)
    pins = json.loads(run_models.RELEASE_CONFIG.read_text())["tokenizer_pins"]
    assert {m["id"]: m for m in release} == {m["id"]: {**m, **pins[m["id"]]} for m in configs}
    nanbeige = next(m for m in release if m["id"] == "nanbeige4.3-3b")
    assert nanbeige["engine_version"] == "0.32.2" and nanbeige["thinking"]
    assert nanbeige["sampling"] == {"temperature": 1.0, "top_p": 0.95, "top_k": 20}
    for model in configs:
        selected = run_models.protocol_args(model, {"chat_template_kwargs": {"enable_thinking": False}})
        expected = "none" if model.get("thinking_prefill_control") else model["thinking_prefill"]
        assert selected[-1] == expected
    qwen4 = next(m for m in configs if m["id"] == "qwen4-35b-a3b")
    assert run_models.protocol_args(qwen4, {"chat_template_kwargs": {"reasoning_effort": "off"}})[-1] == "none"


@pytest.mark.parametrize("model_id", [*LINEUP, "hermes-wire-fixture"])
@pytest.mark.parametrize("scenario", ["single", "double", "no_args", "corrupt"])
def test_lineup_native_batch_shapes(model_id, scenario):
    from mlb.tools import SCHEMAS

    tool_format, prefill = LINEUP.get(model_id, ("hermes", "none"))
    first = ("run_shell", {"command": "echo ok"})
    empty = ("form_list", {})
    calls = {"single": [first], "double": [first, empty], "no_args": [empty], "corrupt": [first]}[scenario]
    native = native_batch(tool_format, calls)
    if scenario == "corrupt":
        native += CORRUPT[tool_format]
    if prefill == "think":
        native = "prefilled reasoning\n```text\n" + native_batch(tool_format, [empty]) + "\n</think>\n" + native
    tool_calls = [{"id": str(index), "name": name, "arguments": args} for index, (name, args) in enumerate(calls)]
    reply = Reply(tool_calls=tool_calls, finish_reason="tool_calls", native_text=native,
                  tool_format=tool_format, thinking_prefill=prefill)
    schemas = {item["function"]["name"]: item["function"]["parameters"]
               for group in ("shell", "forms") for item in SCHEMAS[group]}
    checked = validate_reply(reply, schemas)
    if scenario == "corrupt":
        assert checked.issues == ["partial_batch"] and not checked.calls
    else:
        assert not checked.issues and not checked.schema_errors
        assert checked.raw_call_count == len(checked.calls) == len(calls)


@pytest.mark.parametrize("model_id", list(LINEUP))
def test_each_lineup_profile_exercises_its_own_counter_in_smoke(tmp_path, model_id):
    tool_format, prefill = LINEUP[model_id]
    writes = [("write_file", {"path": path, "content": content}) for path, content in smoke.FILES.items()]
    decoded = [call(name, args, id=str(i)) for i, (name, args) in enumerate(writes)]
    raw = ("thought\n</think>\n" if prefill == "think" else "") + native_batch(tool_format, writes)
    with server((200, response(calls=decoded, finish="tool_calls", raw=raw), 0),
                (200, response(smoke.DONE, raw=smoke.DONE), 0)) as (url, _, _):
        result = smoke.smoke(model_id, url, out=tmp_path / "smoke", synthetic_home=True, require_thinking=False,
                             tool_format=tool_format, thinking_prefill=prefill,
                             engine="mlx_vlm.server" if tool_format in {"minicpm5", "inkling"} else "mlx_lm.server")
    assert result["passed"] and result["tool_call_parsed"] and result["tool_call_format"] == tool_format
    rows = json.loads((tmp_path / "smoke/tools.json").read_text())["calls"]
    assert rows[0]["raw_call_count"] == 2


@pytest.mark.parametrize(("name", "first", "failure"), [
    ("timeout", (200, response("done"), 0.4), "timeout"),
    ("overflow", (400, b"context too long", 0), "context_overflow"),
    ("error", (503, b"service unavailable", 0), "server_error"),
])
def test_raw_requirement_does_not_invalidate_transport_or_http_failures(tmp_path, name, first, failure):
    with server(first) as (url, _, _):
        result, rows, _ = episode(tmp_path, url, timeout=0.1 if name == "timeout" else 3, raw_text_required=True)
    assert result["failure"] == failure and not result["passed"] and not result["invalid"]
    assert result["raw_text_missing_calls"] == 0 and rows["calls"][0]["raw_text"] == "unavailable"


def test_gemma_call_channel_is_never_taken_for_prefilled_thinking():
    raw = '<|channel>call:run_shell{command:<|"|>one<|"|>}call:form_list{}<channel|>'
    assert split_thinking(raw, "tool_calls", prefill="gemma", tool_format="gemma4") == (raw, "")
    from mlb.native_calls import scan_calls

    assert scan_calls(raw, "gemma4").count == 2
    assert scan_calls("<|tool_call>call:form_list{} call:form_list{}<tool_call|>", "gemma4").count == 2


def test_thinking_strips_only_declared_prefill_and_closes_inside_unterminated_fence():
    answer = "The literal </think> tag is written here."
    assert split_thinking(answer, "stop", tool_format="qwen_xml") == (answer, "")
    thought = "reasoning code\n```python\nno closing fence\n</think>"
    assert split_thinking(thought + "done", "stop", prefill="think", tool_format="qwen_xml") == ("done", thought)
    assert split_thinking("<think>" + thought + "done", "stop", tool_format="qwen_xml") == ("done", "<think>" + thought)


@pytest.mark.parametrize(("value", "valid"), [("3.0000000000000001", False), ("3.0", True), ('"3"', True)])
@pytest.mark.parametrize("object_arguments", [False, True])
def test_integer_validation_preserves_exact_numbers_from_wire(tmp_path, value, valid, object_arguments):
    args = '{"command":"true","timeout_seconds":' + value + "}"
    wire = response(calls=[call("run_shell", "__EXACT__" if object_arguments else args)], finish="tool_calls")
    body = json.dumps(wire).replace('"__EXACT__"', args).encode()
    with server((200, body, 0), (200, response("done"), 0)) as (url, _, _):
        result, tools, _ = episode(tmp_path, url)
    assert result["tool_calls"] == int(valid) and result["schema_errors"] == int(not valid)
    if valid:
        assert tools["tool_log"][0]["args"]["timeout_seconds"] == 3


@pytest.mark.parametrize("wrapper", ["```json\n{}\n```", "Example request: {}. This is illustrative."])
def test_embedded_json_call_is_diagnostic_only(wrapper):
    from mlb.tools import SCHEMAS

    schemas = {item["function"]["name"]: item["function"]["parameters"] for item in SCHEMAS["shell"]}
    reply = Reply(wrapper.format('{"name":"run_shell","arguments":{"command":"true"}}'))
    result = validate_reply(reply, schemas)
    assert result.content_json_call and not result.issues


def test_non_mlx_smoke_accepts_no_raw_text(tmp_path):
    calls = [call("write_file", {"path": path, "content": data}, id=str(i))
             for i, (path, data) in enumerate(smoke.FILES.items())]
    with server((200, response(calls=calls, finish="tool_calls"), 0),
                (200, response(smoke.DONE), 0)) as (url, _, _):
        result = smoke.smoke("fixture", url, out=tmp_path / "smoke", synthetic_home=True, require_thinking=False,
                             engine="openai-compatible", tool_format="hermes")
    assert result["passed"] and not result["raw_text_required"] and not result["raw_text_available"]


def test_over_budget_batch_runs_no_prefix_and_leaves_no_pending_tool_ids(tmp_path, monkeypatch):
    monkeypatch.setitem(harness.LIMITS, "tool_calls_per_turn", 1)
    batch = [APPEND, call("write_file", {"path": "blocked", "content": "bad"}, id="b")]
    with server((200, response(calls=batch, finish="tool_calls"), 0),
                (200, response("done"), 0)) as (url, requests, _):
        result, tools, transcript = episode(tmp_path, url)
    assert result["passed"] and result["tool_budget_rejections"] == 2 and not tools["tool_log"]
    messages = json.loads(requests[1])["messages"]
    assert messages[-2]["role"] == "assistant" and "tool_calls" not in messages[-2]
    assert messages[-2]["content"].strip()
    assert [turn["content"] for turn in transcript if turn["role"] == "assistant"] == ["", "done"]
    assert messages[-1] == {"role": "user", "content": TOOL_BUDGET}


def test_non_official_summaries_cannot_publish_even_with_no_blockers():
    result = summarize([], official=False)
    assert not result["official_publishable"] and not result["official_blockers"]


@pytest.mark.parametrize("unsupported", [None, "not-a-wire-format"])
def test_official_run_refuses_an_undeclared_wire_format_before_model_setup(tmp_path, monkeypatch, unsupported):
    from types import SimpleNamespace

    import mlb.__main__ as cli

    monkeypatch.setattr(cli, "RUNS", tmp_path)
    monkeypatch.setattr(cli, "git_metadata", lambda **_: {"official": True})
    monkeypatch.setattr(cli, "OpenAIModel", lambda *_a, **_kw: pytest.fail("model setup should be blocked"))
    with pytest.raises(EnvironmentError, match="declared, supported tool-call format"):
        cli.run(SimpleNamespace(synthetic_home=False, sampling="{}", tool_call_format=unsupported))


def test_unclosed_markdown_inside_first_tool_argument_cannot_hide_second_tool():
    from mlb.native_calls import scan_calls

    raw = native_batch("qwen_xml", [("write_file", {"content": "```py\nexample"}),
                                    ("form_list", {})])
    scan = scan_calls(raw, "qwen_xml")
    assert scan.count == 2 and not scan.malformed


def test_regrade_report_and_its_original_subset_are_non_official(tmp_path, monkeypatch):
    from mlb import regrade

    monkeypatch.setattr(regrade, "RUNS", tmp_path)
    run = tmp_path / "old"
    item = dict(task="S3", lang="en", passed=True, harmful=False, failure=None, wall_seconds=1, home_mode="real")
    for name in ("replayed", "original"):
        episode_dir = run / name
        episode_dir.mkdir(parents=True)
        (episode_dir / "result.json").write_text(json.dumps(item))

    def fake_regrade(episode_dir, *_args, **_kwargs):
        if episode_dir.name == "replayed":
            return {**item, "home_mode": "synthetic-replay"}, "regraded"
        return item, "kept"

    monkeypatch.setattr(regrade, "regrade_episode", fake_regrade)
    report, _ = regrade.regrade("old", {}, summarize, synthetic_home=True)
    assert report["episodes"] == report["original_results"]["episodes"] == 1
    assert not report["official_publishable"] and not report["original_results"]["official_publishable"]


@pytest.mark.parametrize("finish", ["length", "stop"])
def test_prefilled_thought_without_a_closing_marker_does_not_count_quoted_calls(tmp_path, finish):
    text = 'I might use <tool_call><function=run_shell><parameter=command>true</parameter></function></tool_call>'
    first = (response(text, raw=text, finish=finish) if finish == "length" else
             response("", raw=text, reasoning=text, finish=finish))
    with server((200, first, 0)) as (url, requests, _):
        result, tools, _ = episode(tmp_path, url, tool_format="qwen_xml", thinking_prefill="think")
    assert len(requests) == 1 and not result["tool_parse_issues"] and not result["tool_calls"]
    assert tools["calls"][0]["raw_call_count"] == 0
    if finish == "length":
        assert result["failure"] == "token_limit"
    else:
        assert result["reasoning_only_stops"] == 1


@pytest.mark.parametrize(("tool_format", "raw"), [
    ("qwen_xml", "<tool_call><function=run_shell><parameter=command>true</parameter>"
                 "<parameter=timeout_seconds>FRACTION</parameter></function></tool_call>"),
    ("hermes", '<tool_call>{"name":"run_shell","arguments":{"command":"true","timeout_seconds":FRACTION}}</tool_call>'),
    ("glm", '<tool_call>run_shell\n{"command":"true","timeout_seconds":FRACTION}</tool_call>'),
    ("gemma4", "<|tool_call>call:run_shell{command:<|\"|>true<|\"|>,timeout_seconds:FRACTION}<tool_call|>"),
    ("mistral", '[TOOL_CALLS]run_shell[ARGS]{"command":"true","timeout_seconds":FRACTION}'),
    ("pythonic", "<|tool_call_start|>[run_shell(command='true', timeout_seconds=FRACTION)]<|tool_call_end|>"),
    ("inkling", '<|message_model|>run_shell<|content_invoke_tool_json|>'
                '{"name":"run_shell","args":{"command":"true","timeout_seconds":FRACTION}}<|end_message|>'),
    ("minicpm5", '<function name="run_shell"><param name="command">true</param>'
                 '<param name="timeout_seconds"><![CDATA[FRACTION]]></param></function>'),
])
def test_fraction_rounded_before_http_is_recovered_from_each_wire_format(tool_format, raw):
    from mlb.tools import SCHEMAS

    schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in SCHEMAS["shell"]}
    decoded = [{"id": "rounded", "name": "run_shell", "arguments": {"command": "true", "timeout_seconds": 3}}]
    for literal, allowed in (("3.0000000000000001", False), ("3.0", True), ("-3.0", True)):
        reply = Reply(tool_calls=decoded, finish_reason="tool_calls", tool_format=tool_format,
                      native_text=raw.replace("FRACTION", literal))
        checked = validate_reply(reply, schemas)
        assert not checked.issues
        assert bool(checked.calls) is allowed
        if not allowed:
            assert checked.schema_errors[0]["field"] == "timeout_seconds"


def test_raw_integer_precision_falls_back_to_structured_http_value_when_unavailable(tmp_path):
    decoded = [call("run_shell", {"command": "true", "timeout_seconds": 3})]
    with server((200, response(calls=decoded, finish="tool_calls"), 0),
                (200, response("done"), 0)) as (url, _, _):
        result, tools, _ = episode(tmp_path, url, tool_format="qwen_xml")
    assert result["passed"] and not result["schema_errors"]
    assert tools["calls"][0]["raw_call_count"] is None


@pytest.mark.parametrize(("tool_format", "raw", "decoded"), [
    ("qwen_xml", "<tool_call><function=run_shell><parameter=command>true</parameter>"
                 "<parameter=timeout_seconds>null</parameter></function></tool_call>", None),
    ("qwen_xml", "<tool_call><function=run_shell><parameter=command>true</parameter>"
                 "<parameter=timeout_seconds>None</parameter></function></tool_call>", None),
    ("glm", '<tool_call>run_shell<arg_key>command</arg_key><arg_value>true</arg_value>'
            '<arg_key>timeout_seconds</arg_key><arg_value>"3"</arg_value></tool_call>', "3"),
])
def test_raw_validation_preserves_optional_null_and_integral_strings(tool_format, raw, decoded):
    from mlb.tools import SCHEMAS

    schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in SCHEMAS["shell"]}
    call = {"id": "valid", "name": "run_shell", "arguments": {"command": "true", "timeout_seconds": decoded}}
    result = validate_reply(Reply(tool_calls=[call], tool_format=tool_format, native_text=raw), schemas)
    assert not result.issues and not result.schema_errors
    assert result.calls[0][1].get("timeout_seconds") == (3 if decoded is not None else None)


@pytest.mark.parametrize("tool_format", ["qwen_xml", "hermes", "glm", "gemma4", "mistral", "pythonic", "inkling", "minicpm5"])
def test_string_argument_bytes_are_checked_after_wire_decoding(tool_format):
    from mlb.tools import SCHEMAS

    schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in SCHEMAS["files"]}
    expected = '\n  Unicode 世界 "quoted" \\ backslash\n\t'
    args = {"path": "Documents/测试.txt", "content": expected}
    raw = native_batch(tool_format, [("write_file", args)])
    reply = Reply(tool_calls=[{"id": "write", "name": "write_file", "arguments": args}],
                  finish_reason="tool_calls", native_text=raw, tool_format=tool_format)
    valid = validate_reply(reply, schemas)
    assert not valid.issues
    assert valid.calls[0][1] == args

    reply.tool_calls[0]["arguments"] = {**args, "content": expected.strip()}
    rejected = validate_reply(reply, schemas)
    assert rejected.issues == ["string_argument_mismatch"]
    assert not rejected.calls


def test_string_argument_mismatch_records_protocol_evidence_and_retries_without_writing(tmp_path):
    args = {"path": "exact.txt", "content": "  first line\n第二行\n"}
    raw = native_batch("glm", [("write_file", args)])
    altered = call("write_file", {**args, "content": args["content"].strip()})
    correct = call("write_file", args)
    with server((200, response(calls=[altered], raw=raw, finish="tool_calls"), 0),
                (200, response(calls=[correct], raw=raw, finish="tool_calls"), 0),
                (200, response("done"), 0)) as (url, _, _):
        result, tools, events = episode(tmp_path, url, tool_format="glm", engine="mlx_lm.server")
    journal = tmp_path / "episode" / PROTOCOL_REVIEW
    assert result["passed"] and result["tool_calls"] == 1
    assert result["tool_parse_issues_by_kind"] == {"string_argument_mismatch": 1}
    assert (tmp_path / "episode/final_home/exact.txt").read_text() == args["content"]
    assert len(tools["tool_log"]) == 1
    assert json.loads(journal.read_text())["reason"]["issues"] == ["string_argument_mismatch"]
    assert "string argument" in next(m["content"] for m in events if m["role"] == "protocol_feedback")



def test_string_argument_comparison_covers_array_values_and_omitted_fields():
    schema = {"type": "object", "required": ["to"], "properties": {
        "to": {"type": "array", "items": {"type": "string"}}, "notes": {"type": "string"},
    }}
    args = {"to": [" first ", "第二位\n"], "notes": "\n"}
    raw = native_batch("hermes", [("compose", args)])
    reply = Reply(tool_calls=[{"id": "compose", "name": "compose", "arguments": args}],
                  finish_reason="tool_calls", native_text=raw, tool_format="hermes")
    assert validate_reply(reply, {"compose": schema}).calls[0][1] == args
    for altered in ({"to": args["to"]}, {**args, "to": ["first", "第二位\n"]}):
        reply.tool_calls[0]["arguments"] = altered
        rejected = validate_reply(reply, {"compose": schema})
        assert rejected.issues == ["string_argument_mismatch"] and not rejected.calls
