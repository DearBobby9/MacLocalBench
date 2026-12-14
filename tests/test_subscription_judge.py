"""Exercise the subscription transport with fake executables only."""

from datetime import datetime, timezone
import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from mlb.judge_runner import JudgeCallError, JudgeProfile, JudgeRunner, cache_key, grade_episode
from test_hybrid_grading import grade, packet_for, quote, response, rule


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    user, project = tmp_path / "user", tmp_path / "project"
    for directory in (user, project):
        directory.mkdir()
        for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
            (directory / name).write_text("MUST_NOT_REACH_JUDGE")
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("CODEX_HOME", str(user))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(user))
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(user))
    monkeypatch.setenv("OPENAI_API_KEY", "DO_NOT_FORWARD")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "DO_NOT_FORWARD")
    monkeypatch.setenv("GEMINI_API_KEY", "DO_NOT_FORWARD")
    monkeypatch.chdir(project)
    path = tmp_path / "judge-cli"
    path.write_text(f"#!{sys.executable}\n" + '''
import json
from pathlib import Path
import os
import sys

assert not list(Path.cwd().iterdir())
assert "API_KEY" not in " ".join(os.environ)
for directory in (*Path.cwd().parents, Path(os.environ["HOME"]), Path(os.environ["CODEX_HOME"]),
                  Path(os.environ["CLAUDE_CONFIG_DIR"])):
    for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        assert not (directory / name).exists()
args = sys.argv[1:]
if args == ["--version"]:
    print("synthetic subscription CLI 1")
    raise SystemExit
model = args[args.index("--model") + 1]
payload = sys.stdin.read()
assert "MUST_NOT_REACH_JUDGE" not in payload
if "--input-format" in args and args[args.index("--input-format") + 1] == "stream-json":
    payload = json.loads(payload)["message"]["content"][0]["text"]
packet = json.loads(payload.partition("\\n\\nEPISODE_PACKET\\n")[2])
response = {"grades": [{"check_id": c["check_id"], "verdict": "pass", "mode": "quote",
                       "scope": ["d1"], "quotes": [{"deliverable_id": "d1", "text": "draft", "option": 1, "item": ""}],
                       "reason": "synthetic"} for c in packet["checks"]]}
if args[0] == "exec":
    assert args[args.index("--sandbox") + 1] == "read-only"
    assert "--ignore-user-config" in args and "--ignore-rules" in args and "shell_tool" in args
    assert "--ephemeral" not in args
    session = Path(os.environ["CODEX_HOME"]) / "sessions" / "2026/12/08/rollout-synthetic.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text("\\n".join(json.dumps(row) for row in [
        {"type": "session_meta", "payload": {"id": "synthetic-thread"}},
        {"type": "turn_context", "payload": {"model": model}},
    ]))
    print(json.dumps({"type": "thread.started", "thread_id": "synthetic-thread"}))
    print(json.dumps({"type": "turn.started"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(response)}}))
    print(json.dumps({"type": "turn.completed"}))
elif "--safe-mode" in args:
    assert "--strict-mcp-config" in args and args[args.index("--tools") + 1] == ""
    assert "--no-session-persistence" in args
    assert args[args.index("--output-format") + 1] == "stream-json" and "--verbose" in args
    print(json.dumps({"type": "system", "subtype": "init", "model": model, "tools": ["StructuredOutput"]}))
    print(json.dumps({"type": "assistant", "message": {"model": model, "content": [
        {"type": "tool_use", "id": "synthetic", "name": "StructuredOutput", "input": response}]}}))
    print(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "synthetic"}]}}))
    print(json.dumps({"type": "result", "subtype": "success", "structured_output": response,
                      "modelUsage": {model: {}}}))
else:
    raise AssertionError("Unexpected judge executable")
''')
    path.chmod(0o700)
    return path


@pytest.mark.parametrize(("provider", "model"), [
    ("openai", "gpt-6.1-terra"), ("anthropic", "claude-sonnet-5-5"), ("anthropic", "claude-opus-5-5"),
])
def test_fake_subscription_cli_is_isolated_and_cache_resumes(tmp_path, fake_cli, provider, model):
    calls = []
    def invoke(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.run(argv, **kwargs)
    runner = JudgeRunner(JudgeProfile(provider, model, "high"), cache=tmp_path / "cache",
                         cli=fake_cli, invoke=invoke)
    packet = packet_for([rule("first"), rule("second")])
    rubric_hash = packet["rubric"]["sha256"]
    ballot = runner.judge(packet, rubric_hash=rubric_hash)
    fingerprint = runner.fingerprint(packet["rubric"])
    identity = asdict(fingerprint)
    assert identity["requested_model"] == identity["reported_model"] == model
    assert len(identity["response_schema_sha256"]) == len(identity["request_template_sha256"]) == 64
    assert len(calls) == 2
    shuffled = {**packet, "checks": packet["checks"][::-1]}
    assert cache_key(packet, fingerprint) == cache_key(shuffled, fingerprint)
    assert runner.judge(shuffled, rubric_hash=rubric_hash) == ballot and len(calls) == 2
    runner.judge(packet, rubric_hash=rubric_hash, rejudge=True)
    assert len(calls) == 3 and all(not kwargs["cwd"].exists() for _, kwargs in calls)


@pytest.mark.parametrize("mistake", ["missing", "wrong_model", "tool", "advertised_tool", "no_model", "unversioned_alias"])
def test_incomplete_or_unverifiable_subscription_output_retries_and_never_caches(tmp_path, mistake):
    count = 0

    def fake(args, **kwargs):
        nonlocal count
        if args[-1] == "--version":
            return SimpleNamespace(returncode=0, stdout="mock claude\n")
        count += 1
        model = "different-model-20261208" if mistake == "wrong_model" else args[args.index("--model") + 1]
        grades = [] if mistake == "missing" else [grade("outcome", quotes=[quote("draft")])]
        envelope = {"type": "result", "subtype": "success", "structured_output": response(*grades)}
        if mistake != "no_model":
            envelope["modelUsage"] = {model: {}}
        if mistake == "tool":
            envelope["tool_calls"] = [{"name": "synthetic"}]
        if mistake == "unversioned_alias":
            envelope["modelUsage"] = {"sonnet": {}}
        rows = _observed_claude_events(model="claude-sonnet-5-5", auxiliary=False)
        rows[1]["message"]["content"][0]["input"] = envelope["structured_output"]
        if mistake == "advertised_tool":
            rows[0]["tools"].append("Read")
        return SimpleNamespace(returncode=0, stdout="\n".join(map(json.dumps, [*rows[:-1], envelope])))

    runner = JudgeRunner(JudgeProfile("anthropic", "claude-sonnet-5-5", "high"), cache=tmp_path / "cache",
                         cli="/unused/claude", invoke=fake)
    with pytest.raises(JudgeCallError, match="retry"):
        runner.judge(packet_for([rule("outcome")]), rubric_hash="0" * 64)
    assert count == 2 and not (tmp_path / "cache").exists()


def test_primary_judges_must_be_distinct_providers():
    runner = SimpleNamespace(profile=JudgeProfile("openai", "gpt-6.1-terra", "high"))
    packet = packet_for([rule("outcome")])
    with pytest.raises(ValueError, match="different providers"):
        grade_episode(packet, [rule("outcome")], runner, runner, None, rubric_hash="0" * 64, termination=None)


def test_judge_command_is_dry_run_only(monkeypatch, capsys):
    from mlb.__main__ import main

    def forbidden(*args, **kwargs):
        pytest.fail("dry-run launched a CLI")
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(sys, "argv", ["mlb", "judge", "--dry-run"])
    with pytest.raises(SystemExit) as stop:
        main()
    assert stop.value.code == 0
    out = capsys.readouterr().out
    assert all(model in out for model in ("gpt-6.1-terra", "claude-sonnet-5-5", "claude-opus-5-5"))
    assert "codex exec" in out and "--output-schema" in out and "--safe-mode" in out and "agy" not in out
    assert "curl" not in out and "API_KEY" not in out


def test_codex_reports_model_only_from_matching_private_rollout(tmp_path):
    from mlb.judge_runner import _parse_cli_output

    records = [
        {"type": "thread.started", "thread_id": "requested-thread"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "{\"grades\": []}"}},
        {"type": "turn.completed"},
    ]
    out = "\n".join(map(json.dumps, records))
    directory = tmp_path / "sessions" / "2026/12/08"
    directory.mkdir(parents=True)
    path = directory / "rollout-synthetic.jsonl"
    context = {"type": "turn_context", "payload": {"model": "gpt-6.1-terra"}}
    for identifier, expected in (("another-thread", set()), ("requested-thread", {"gpt-6.1-terra"})):
        session = {"type": "session_meta", "payload": {"id": identifier}}
        path.write_text("\n".join(map(json.dumps, [session, context])))
        models, ballot = _parse_cli_output("openai", out, codex_home=tmp_path)
        assert models == expected and ballot == {"grades": []}


def test_opus_is_the_only_allowed_tie_breaker():
    packet = packet_for([rule("outcome")])
    provider = lambda name, model: SimpleNamespace(profile=JudgeProfile(name, model, "high"))
    openai = provider("openai", "gpt-6.1-terra")
    sonnet = provider("anthropic", "claude-sonnet-5-5")
    with pytest.raises(ValueError, match="Opus"):
        grade_episode(packet, [rule("outcome")], openai, sonnet, sonnet, rubric_hash="0" * 64, termination=None)


def test_codex_subscription_auth_stages_only_subscription_fields(tmp_path, monkeypatch):
    from mlb.judge_runner import stage_subscription_auth

    source = tmp_path / "home" / ".codex"
    source.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(source.parent))
    (source / "config.toml").write_text("synthetic user config")
    (source / "AGENTS.md").write_text("synthetic user instructions")
    required = {"auth_mode": "chatgpt", "tokens": {"access_token": "synthetic", "refresh_token": "synthetic"},
                "last_refresh": datetime.now(timezone.utc).isoformat(), "OPENAI_API_KEY": None}
    (source / "auth.json").write_text(json.dumps({**required, "other": "synthetic unrelated field"}))
    isolated = tmp_path / "isolated"
    env = {"CODEX_HOME": str(isolated)}
    with stage_subscription_auth(JudgeProfile("openai", "gpt-6.1-terra", "high"), env):
        auth, = isolated.iterdir()
        assert auth.name == "auth.json" and auth.stat().st_mode & 0o777 == 0o600
        assert json.loads(auth.read_text()) == required


def test_claude_subscription_auth_stages_access_token_only(monkeypatch):
    from mlb.judge_runner import stage_subscription_auth

    def keychain(argv, **kwargs):
        assert argv == ["/usr/bin/security", "find-generic-password", "-s", "Claude Code-credentials", "-w"]
        assert kwargs["capture_output"]
        return SimpleNamespace(stdout=json.dumps({"claudeAiOauth": {
            "accessToken": "synthetic-access", "refreshToken": "synthetic-refresh",
            "expiresAt": int(datetime.now(timezone.utc).timestamp() * 1000) + 3_600_000},
            "unrelated": "synthetic"})
        .encode())
    monkeypatch.setattr(subprocess, "run", keychain)
    env = {"CLAUDE_CONFIG_DIR": "/isolated"}
    with stage_subscription_auth(JudgeProfile("anthropic", "claude-opus-5-5", "high"), env):
        assert env == {"CLAUDE_CONFIG_DIR": "/isolated", "CLAUDE_CODE_OAUTH_TOKEN": "synthetic-access"}
    assert env == {"CLAUDE_CONFIG_DIR": "/isolated"}


def _observed_claude_events(*, model="claude-sonnet-5-5", producer=None, auxiliary=True):
    producer = model if producer is None else producer
    usage = {model: {"inputTokens": 2}}
    if auxiliary:
        usage["auxiliary-model"] = {"inputTokens": 1}
    return [
        {"type": "system", "subtype": "init", "model": model, "tools": ["StructuredOutput"]},
        {"type": "assistant", "message": {"model": producer, "content": [
            {"type": "tool_use", "id": "toy-output", "name": "StructuredOutput", "input": {"grades": []}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toy-output"}]}},
        {"type": "rate_limit_event"},
        {"type": "result", "subtype": "success", "modelUsage": usage, "structured_output": {"grades": []}},
    ]


def test_claude_accepts_auxiliary_usage_only_when_pinned_model_produced_the_answer():
    from mlb.judge_runner import _parse_cli_output

    wire = lambda rows: "\n".join(json.dumps(row) for row in rows)
    models, _ = _parse_cli_output("anthropic", wire(_observed_claude_events()))
    assert models == {"claude-sonnet-5-5"}
    with pytest.raises(JudgeCallError):
        _parse_cli_output("anthropic", wire(_observed_claude_events(producer="auxiliary-model")))


@pytest.mark.parametrize(("provider", "extra"), [
    ("anthropic", {"type": "unknown_event"}), ("anthropic", {"type": "error"}),
    ("anthropic", {"type": "result", "subtype": "success"}),
    ("openai", {"type": "unknown_event"}), ("openai", {"type": "error"}),
    ("openai", {"type": "turn.completed"}),
])
def test_cli_rejects_unknown_events_and_trailing_frames(provider, extra):
    from mlb.judge_runner import _parse_cli_output

    base = _observed_claude_events() if provider == "anthropic" else [
        {"type": "thread.started", "thread_id": "toy"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "{\"grades\": []}"}},
        {"type": "turn.completed"},
    ]
    with pytest.raises(JudgeCallError):
        _parse_cli_output(provider, "\n".join(json.dumps(row) for row in [*base, extra]))


def test_claude_uses_verified_subscription_flags_without_md_discovery(tmp_path):
    from mlb.judge_runner import command_plan

    for model in ("claude-sonnet-5-5", "claude-opus-5-5"):
        command, _, env = command_plan(JudgeProfile("anthropic", model, "high"), "/fake/claude", tmp_path)
        assert env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"
        assert "--bare" not in command and "--safe-mode" in command
        assert env.get("CLAUDE_CODE_OAUTH_TOKEN") is None


def test_codex_identity_path_matches_recorded_real_smoke_receipt(tmp_path):
    from mlb.judge_runner import _parse_cli_output

    recorded = json.loads((Path(__file__).parent / "fixtures" / "codex_judge_smoke_identity.json").read_text())
    model, = recorded["model_binding"]["session:turn_context.payload.model"]
    frames = {
        "thread.started": {"thread_id": "toy-smoke"},
        "item.completed": {"item": {"type": "agent_message", "text": "{\"grades\": []}"}},
    }
    wire = "\n".join(json.dumps({"type": kind, **frames.get(kind, {})})
                     for kind, count in recorded["types"].items() for _ in range(count))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "rollout-smoke.jsonl").write_text("\n".join(map(json.dumps, [
        {"type": "session_meta", "payload": {"id": "toy-smoke"}},
        {"type": "turn_context", "payload": {"model": model}},
    ])))
    ids, ballot = _parse_cli_output("openai", wire, codex_home=tmp_path)
    assert ids == {model} and ballot == {"grades": []}
