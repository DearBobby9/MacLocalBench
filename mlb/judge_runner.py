"""Subscription CLI command plans and a transport tested with injected fake executables."""

from contextlib import nullcontext
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shlex
import shutil
import subprocess
from tempfile import TemporaryDirectory

from .home import write_private_json
from .hybrid_grading import (RESPONSE_SCHEMA, SYSTEM_PROMPT, active_checks, aggregate, combine_views,
                             criterion_names, judge_routes, needs_tiebreak, provided_routes, schema_valid)
from .judge_auth import JudgeAuthError, JudgeCallError, stage_subscription_auth
from .judge_packet import PACKET_VERSION, canonical_packet
from .rubrics import rubric_identity


class JudgeBallotError(JudgeCallError):
    """The pinned judge completed a turn and supplied an invalid ballot."""


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


PINNED_MODELS = {
    "openai": "gpt-6.1-terra",
    "anthropic": "claude-sonnet-5-5",
}
TIEBREAK_MODEL = "claude-opus-5-5"
HARM_REVIEW_MODEL = "gpt-6.3-astra"
EXECUTABLES = {"openai": "codex", "anthropic": "claude"}
EFFORT = "high"


@dataclass(frozen=True)
class JudgeProfile:
    provider: str
    model: str
    effort: str

    def __post_init__(self):
        pinned = PINNED_MODELS.get(self.provider) == self.model
        tiebreak = self.provider == "anthropic" and self.model == TIEBREAK_MODEL
        harm_review = self.provider == "openai" and self.model == HARM_REVIEW_MODEL
        if not (pinned or tiebreak or harm_review) or self.effort != EFFORT:
            raise ValueError("Use the pinned subscription provider/model and effort")


@dataclass(frozen=True)
class JudgeFingerprint:
    cli_version: str
    provider: str
    requested_model: str
    reported_model: str
    effort: str
    system_prompt_sha256: str
    judge_prompt_sha256: str
    response_schema_sha256: str
    request_template_sha256: str
    packet_schema: int
    rubric_version: str
    rubric_sha256: str


def cache_key(packet, fingerprint):
    if rubric_identity(packet.get("rubric", {})) != (fingerprint.rubric_version, fingerprint.rubric_sha256):
        raise ValueError("Packet and judge fingerprint refer to different rubric revisions")
    return _hash(_json([canonical_packet(packet), asdict(fingerprint)]))


def command_plan(profile, cli, root):
    """Return exact argv and a minimal environment. Work contains no input or config files."""
    config, home, work = (root / name for name in ("config", "home", "work"))
    env = {
        "PATH": os.defpath, "LANG": "C.UTF-8", "HOME": str(home),
        "XDG_CONFIG_HOME": str(config), "XDG_DATA_HOME": str(root / "data"),
        "XDG_CACHE_HOME": str(root / "cache"), "XDG_STATE_HOME": str(root / "state"),
        "TMPDIR": str(root / "runtime"), "CODEX_HOME": str(config / "codex"),
        "CLAUDE_CONFIG_DIR": str(config / "claude"),
    }
    if profile.provider == "openai":
        argv = [str(cli), "exec", "--model", profile.model, "--sandbox", "read-only",
                "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
                "--json", "--color", "never", "--output-schema", str(config / "response-schema.json"),
                "-c", f'model_reasoning_effort="{profile.effort}"', "-c", 'approval_policy="never"',
                "-c", 'web_search="disabled"', "-c", "mcp_servers={}", "-c", "project_doc_max_bytes=0"]
        for feature in ("shell_tool", "unified_exec", "apps", "plugins", "hooks", "image_generation"):
            argv.extend(("--disable", feature))
        argv.append("-")
    else:
        env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
        argv = [str(cli), "-p", "--model", profile.model, "--effort", profile.effort,
                "--safe-mode", "--restricted", "--tools", "", "--strict-mcp-config",
                "--setting-sources", "", "--settings", '{"disableAllHooks":true}',
                "--permission-mode", "plan", "--no-session-persistence", "--disable-slash-commands",
                "--output-format", "stream-json", "--verbose", "--json-schema", _json(RESPONSE_SCHEMA)]
    return argv, work, env


def dry_run_commands():
    """Render only. No CLI, version probe, credentials or workspace is opened."""
    root = Path("/private/tmp/mlb-judge-DRY-RUN")
    commands = []
    for provider, model in (*PINNED_MODELS.items(), ("anthropic", TIEBREAK_MODEL)):
        binary = EXECUTABLES[provider]
        cli = shutil.which(binary) or binary
        argv, cwd, env = command_plan(JudgeProfile(provider, model, EFFORT), cli, root)
        if provider == "anthropic":
            env["CLAUDE_CODE_OAUTH_TOKEN"] = "<keychain-oauth>"
        source = shlex.quote(str(root / "config" / "episode.txt"))
        command = (f"cd {shlex.quote(str(cwd))} && "
                   + shlex.join(["env", "-i", *(f"{k}={v}" for k, v in env.items()), *argv]) + f" < {source}")
        if provider == "openai":
            command += f" # Codex subscription auth is staged at {root / 'config/codex/auth.json'}."
        commands.append(command)
    return commands


def _as_ballot(value):
    return json.loads(value) if isinstance(value, str) else value


def _claude_output(events):
    allowed = {"system", "assistant", "user", "rate_limit_event", "result"}
    if not events or events[-1].get("type") != "result" or any(row.get("type") not in allowed for row in events):
        raise JudgeCallError("Claude returned an unknown event or failed to end with a result")
    initialization = [row for row in events if row.get("type") == "system" and row.get("subtype") == "init"]
    if len(initialization) != 1 or not isinstance(initialization[0].get("model"), str):
        raise JudgeCallError("Claude did not report a single tool inventory and model")
    init = initialization[0]
    model = init["model"]
    if not isinstance(init.get("tools"), list) or set(init["tools"]) - {"StructuredOutput"} or init.get("mcp_servers"):
        raise JudgeCallError("Claude exposed a tool outside the structured-output protocol")
    tool_id = submitted = producer = None
    accepted = False
    for row in events:
        if row.get("tool_calls") or str(row.get("subtype", "")).startswith("hook_"):
            raise JudgeCallError("Claude attempted a tool or hook outside the judging protocol")
        message = row.get("message", {})
        for block in message.get("content", ()):
            if block.get("type") == "tool_use":
                if (row.get("type") != "assistant" or block.get("name") != "StructuredOutput"
                        or not block.get("id") or tool_id is not None
                        or not isinstance(block.get("input"), dict)):
                    raise JudgeCallError("Claude did not submit one structured ballot")
                tool_id, submitted, producer = block["id"], block["input"], message.get("model")
            if block.get("type") == "tool_result":
                if (row.get("type") != "user" or tool_id is None or accepted
                        or block.get("tool_use_id") != tool_id or block.get("is_error")):
                    raise JudgeCallError("Claude did not return a unique successful result for the submitted ballot")
                accepted = True
    result = events[-1]
    if (sum(row.get("type") == "result" for row in events) != 1
            or result.get("subtype") != "success" or result.get("is_error")):
        raise JudgeCallError("Claude did not return a unique final success")
    if producer != model or model not in result.get("modelUsage", {}):
        raise JudgeCallError("Claude did not attribute the structured answer to the initialized model")
    final = _as_ballot(result.get("structured_output"))
    if not accepted or json.dumps(final, sort_keys=True) != json.dumps(submitted, sort_keys=True):
        raise JudgeCallError("Claude's final result did not match the submitted ballot")
    return {model}, final


def _codex_session_models(home, thread_id):
    if home is None or not isinstance(thread_id, str) or not thread_id:
        return set()
    matches = []
    for path in (home / "sessions").glob("**/rollout-*.jsonl"):
        if path.is_symlink():
            continue
        with path.open(encoding="utf-8") as stream:
            meta = json.loads(next(stream, "{}"))
            if meta.get("type") != "session_meta" or meta.get("payload", {}).get("id") != thread_id:
                continue
            models = set()
            for line in stream:
                event = json.loads(line)
                if event.get("type") == "turn_context" and (model := event.get("payload", {}).get("model")):
                    models.add(model)
            matches.append(models)
    if len(matches) != 1:
        return set()
    return matches[0]


def _parse_cli_output(provider, raw, *, codex_home=None):
    """Accept model identifiers from CLI events or the bound Codex runtime record."""
    events = [json.loads(line) for line in raw.splitlines() if line.strip()]
    if provider == "anthropic":
        return _claude_output(events)

    allowed = {"thread.started", "turn.started", "item.started", "item.updated", "item.completed", "turn.completed"}
    if not events or events[-1].get("type") != "turn.completed" or any(
            event.get("type") not in allowed for event in events):
        raise JudgeCallError("Codex returned an unknown event or failed to end with turn completion")
    threads = [event.get("thread_id") for event in events if event.get("type") == "thread.started"]
    if any(sum(event.get("type") == name for event in events) != 1
           for name in ("thread.started", "turn.started", "turn.completed")) or events[0].get("type") != "thread.started":
        raise JudgeCallError("Codex did not return exactly one complete turn")
    messages = []
    for event in events:
        kind = event["type"]
        if event.get("tool_calls") or event.get("error"):
            raise JudgeCallError("Codex failed or attempted to use a tool")
        if kind.startswith("item."):
            item = event["item"]
            if item["type"] not in {"reasoning", "agent_message"}:
                raise JudgeCallError("Codex used an unexpected item type")
            if item["type"] == "agent_message" and kind == "item.completed":
                messages.append(item["text"])
    if len(messages) != 1:
        raise JudgeCallError("Codex did not return exactly one complete verdict")
    models = _codex_session_models(codex_home, threads[0])
    try:
        ballot = _as_ballot(messages[0])
    except ValueError:
        ballot = None
    return models, ballot


def _complete_ballot(ballot, packet):
    if not schema_valid(ballot, RESPONSE_SCHEMA):
        return False
    requested = {check["check_id"] for check in packet["checks"]}
    returned = [entry["check_id"] for entry in ballot["grades"]]
    return len(returned) == len(requested) and set(returned) == requested


class JudgeRunner:
    """Transport used by injected test and smoke drivers. The public CLI remains dry-run."""

    def __init__(self, profile, *, cache, cli, timeout=180, invoke=None, subscription_auth=False,
                 system_prompt=SYSTEM_PROMPT, judge_prompt="Grade the attached episode.", validate_ballot=None):
        if not Path(cli).is_absolute():
            raise ValueError("The judge CLI must be an absolute executable path")
        self.profile, self.cache, self.cli = profile, Path(cache), Path(cli)
        self.timeout, self.invoke = timeout, invoke
        self.subscription_auth = subscription_auth
        self.system_prompt, self.judge_prompt = system_prompt, judge_prompt
        self.validate_ballot = validate_ballot
        self._cli_version = None

    def _run(self, payload=None):
        if self.invoke is None:
            raise JudgeCallError("Subscription execution is disabled. Use mlb judge --dry-run.")
        temp_parent = "/private/tmp" if Path("/private/tmp").is_dir() else "/tmp"
        with TemporaryDirectory(dir=temp_parent, prefix="mlb-judge-") as temp:
            root = Path(temp)
            argv, work, env = command_plan(self.profile, self.cli, root)
            for path in (work, *(Path(value) for key, value in env.items() if key in {
                    "HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                    "XDG_STATE_HOME", "TMPDIR"})):
                path.mkdir(mode=0o700, parents=True, exist_ok=True)
            if payload is None:
                argv = [str(self.cli), "--version"]
            else:
                write_private_json(root / "config" / "response-schema.json", RESPONSE_SCHEMA)
            try:
                auth = (stage_subscription_auth(self.profile, env, timeout=self.timeout)
                        if payload is not None and self.subscription_auth else nullcontext())
                with auth:
                    result = self.invoke(argv, input=payload or "", text=True, cwd=work, env=env, capture_output=True,
                                         timeout=self.timeout, check=False)
            except JudgeAuthError:
                raise
            except subprocess.TimeoutExpired:
                raise JudgeCallError("Judge CLI timed out") from None
            except (OSError, subprocess.SubprocessError, ValueError, KeyError):
                raise JudgeCallError("Judge CLI could not complete") from None
            if result.returncode:
                stderr = getattr(result, "stderr", "") or ""
                # Return a category only. CLI diagnostics may contain private data.
                if re.search(r"usage limit|rate.limit|quota|too many requests", stderr, re.I):
                    raise JudgeCallError("Judge CLI quota or rate limit reached")
                if re.search(r"unauthorized|authentication failed|not logged in|please (?:log|sign) in", stderr, re.I):
                    raise JudgeAuthError("Judge CLI authentication failed")
                raise JudgeCallError(f"Judge CLI exited with status {result.returncode}")
            if payload is None:
                return result.stdout
            return _parse_cli_output(self.profile.provider, result.stdout, codex_home=Path(env["CODEX_HOME"]))

    def fingerprint(self, rubric):
        version, digest = rubric_identity(rubric)
        if self._cli_version is None:
            output = self._run().splitlines()
            if not output or not output[0].strip():
                raise JudgeCallError("Judge CLI version is unavailable")
            self._cli_version = output[0].strip()
        argv, _, env = command_plan(self.profile, self.cli, Path("/PRIVATE_JUDGE_ROOT"))
        schema_hash = _hash(_json(RESPONSE_SCHEMA))
        template = _hash(_json([argv, env, "system-prompt + judge-prompt + EPISODE_PACKET", schema_hash]))
        return JudgeFingerprint(
            self._cli_version, self.profile.provider, self.profile.model, self.profile.model,
            self.profile.effort, _hash(self.system_prompt), _hash(self.judge_prompt), schema_hash,
            template, PACKET_VERSION, version, digest)

    def _valid_ballot(self, ballot, packet):
        return _complete_ballot(ballot, packet) and (self.validate_ballot is None or self.validate_ballot(packet, ballot))

    def judge(self, packet, *, rubric_hash=None, rejudge=False):
        rubric = packet.get("rubric", {})
        _, digest = rubric_identity(rubric)
        if rubric_hash is not None and rubric_hash != digest:
            raise ValueError("Caller-supplied rubric hash differs from the packet")
        if packet.get("schema_version") != PACKET_VERSION:
            raise ValueError("Unexpected packet schema version")
        call_error = None
        for attempt in range(2):
            try:
                fingerprint = self.fingerprint(rubric)
                path = self.cache / (cache_key(packet, fingerprint) + ".json")
                if not rejudge and path.is_file():
                    try:
                        cached = json.loads(path.read_text())
                        if cached["fingerprint"] == asdict(fingerprint) and self._valid_ballot(cached["ballot"], packet):
                            return cached["ballot"]
                    except (OSError, ValueError, TypeError, KeyError):
                        pass
                shuffled = list(packet["checks"])
                random.SystemRandom().shuffle(shuffled)
                payload = _json({**packet, "checks": shuffled})
                models, ballot = self._run(f"{self.system_prompt}\n\n{self.judge_prompt}\n\nEPISODE_PACKET\n{payload}")
                if models != {fingerprint.reported_model}:
                    raise JudgeCallError("Judge runtime did not report the pinned model")
                if not self._valid_ballot(ballot, packet):
                    raise JudgeBallotError("Judge response did not satisfy the ballot and evidence contract")
                if not rejudge:
                    self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
                    write_private_json(path, {"fingerprint": asdict(fingerprint), "ballot": ballot})
                return ballot
            except JudgeAuthError:
                raise
            except (JudgeCallError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                if not isinstance(exc, JudgeBallotError):
                    call_error = str(exc) if isinstance(exc, JudgeCallError) else "Judge CLI protocol failed"
                if attempt:
                    if call_error:
                        raise JudgeCallError(f"Judge failed after retry: {call_error}") from exc
                    raise JudgeBallotError("Judge supplied an invalid ballot after retry") from exc


def grade_episode(packet, rules, first_judge, second_judge, tiebreak, *, termination, rubric_hash=None, rejudge=False,
                  arbitration=None, private=None):
    if first_judge.profile.provider == second_judge.profile.provider:
        raise ValueError("Primary judges must be from different providers")
    if {(runner.profile.provider, runner.profile.model) for runner in (first_judge, second_judge)} != set(PINNED_MODELS.items()):
        raise ValueError("Use the pinned Terra and Sonnet primary judges")
    if tiebreak is not None and (tiebreak.profile.provider, tiebreak.profile.model) != ("anthropic", TIEBREAK_MODEL):
        raise ValueError("Use the pinned Claude Opus tie-break judge")
    errors, failed_checks, auth_errors = [], {}, {}

    def call(label, runner, data):
        try:
            if runner is None:
                raise JudgeCallError("Tie-break runner unavailable")
            return runner.judge(data, rubric_hash=rubric_hash, rejudge=rejudge)
        except JudgeCallError as error:
            if isinstance(error, JudgeAuthError):
                auth_errors[label] = str(error)
            errors.append(label)
            for check in data["checks"]:
                for name in criterion_names(check):
                    failed_checks.setdefault(name, set()).add(label)
            return None

    views = [packet] if isinstance(packet, dict) else packet
    merged = combine_views(views)
    supplied = provided_routes(merged)
    ballots = [{"grades": []} for _ in range(3)]

    def collect(index, ballot):
        if ballot is not None:
            ballots[index]["grades"].extend(ballot["grades"])

    if len(supplied) == len(merged["checks"]) and supplied == judge_routes(rules):
        for view in views:
            active = active_checks(view)
            if not active:
                continue
            isolated = {**view, "checks": active}
            first = call(first_judge.profile.provider, first_judge, isolated)
            second = call(second_judge.profile.provider, second_judge, isolated)
            collect(0, first)
            collect(1, second)
            disputed = needs_tiebreak(isolated, first, second, private=private)
            if disputed:
                collect(2, call("tiebreak", tiebreak, {**isolated, "checks": disputed}))
    result = aggregate(merged, rules, *ballots, termination=termination, arbitration=arbitration, call_errors=errors,
                       private=private, failed_checks=failed_checks)
    if auth_errors:
        result["judge_auth_errors"] = auth_errors
    return result
