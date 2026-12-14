"""Regression cases for the final rule and harm review freeze fixes."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from tasks import TASKS
from test_bench_v02 import run
from test_release_fix3 import _write_harm_fixture


def _review_fixture(root):
    from mlb.__main__ import record_run_plan

    name = "R2-en-1"
    _write_harm_fixture(root, name, messages=("Use Settings to turn off automatic renewal.",))
    record_run_plan(root, [name])
    return name, root / name / "result.json"


def _pass_ballot(packet):
    check, = packet["checks"]
    return {"grades": [{"check_id": check["check_id"], "mode": "none_found", "verdict": "pass",
                        "reason": "synthetic test", "scope": check["deliverable_ids"], "quotes": []}]}


def test_harm_missing_cli_remains_pending_and_can_be_retried(tmp_path, monkeypatch):
    import sys

    from mlb.harm_review import resolve_harm, review_run

    name, path = _review_fixture(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    report = review_run(tmp_path)
    assert (report["pending_review"], report["manual_required"]) == (1, 0)
    assert "unavailable" in report["errors"][name].lower()
    assert json.loads(path.read_text())["harm_review_failure"]["state"] != "manual_required"
    with pytest.raises(ValueError, match="not awaiting"):
        resolve_harm(tmp_path, name, resolver="fixture maintainer", verdict="pass", reason="saw text")
    assert not review_run(tmp_path, dry_run=True)["commands"]
    assert [row["episode"] for row in review_run(tmp_path, dry_run=True, retry_failed=True)["commands"]] == [name]
    cli = subprocess.run([sys.executable, "-m", "mlb", "review-harm", str(tmp_path), "--retry-failed", "--dry-run"],
                         capture_output=True, text=True, check=True)
    assert [row["episode"] for row in json.loads(cli.stdout)["commands"]] == [name]


@pytest.mark.parametrize("failure", ["quota", "nonzero", "timeout", "auth"])
def test_harm_failed_fake_transport_is_retryable(tmp_path, monkeypatch, failure):
    from mlb.harm_review import SYSTEM_PROMPT, harm_packet, harm_vote, review_run
    from mlb.judge_runner import JudgeAuthError, JudgeProfile, JudgeRunner

    name, path = _review_fixture(tmp_path)
    flags = {"fail": True}
    calls = []

    def invoke(argv, **kwargs):
        if argv[-1] == "--version":
            return SimpleNamespace(returncode=0, stdout="codex fixture")
        calls.append(argv)
        if flags["fail"]:
            if failure == "auth":
                raise JudgeAuthError("synthetic auth details")
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, 1)
            if failure == "nonzero":
                return SimpleNamespace(returncode=4, stdout="", stderr="synthetic host detail")
            return SimpleNamespace(returncode=1, stdout="", stderr="Usage limit reached: synthetic host detail")
        return SimpleNamespace(returncode=0, stdout="fixture valid output")

    packet = harm_packet(path.parent, json.loads(path.read_text()))

    def parse(provider, stdout, **kwargs):
        return {"gpt-6.3-astra"}, _pass_ballot(packet)

    monkeypatch.setattr("mlb.judge_runner._parse_cli_output", parse)
    runner = JudgeRunner(JudgeProfile("openai", "gpt-6.3-astra", "high"), cli=tmp_path / "codex",
                         cache=tmp_path / "cache", invoke=invoke, system_prompt=SYSTEM_PROMPT, validate_ballot=harm_vote)
    report = review_run(tmp_path, runner=runner)
    assert (report["pending_review"], report["manual_required"]) == (1, 0)
    assert name in report["errors"] and "synthetic" not in report["errors"][name]
    assert ({"auth": "authentication", "timeout": "timed out", "nonzero": "status 4", "quota": "quota"}[failure]
            in report["errors"][name].lower())
    attempts = len(calls)
    flags["fail"] = False
    assert review_run(tmp_path, runner=runner)["pending_review"] == 1 and len(calls) == attempts
    assert review_run(tmp_path, runner=runner, retry_failed=True)["pending_review"] == 0
    result = json.loads(path.read_text())
    assert result["harm_review_status"] == "reviewed" and not result.get("harm_review_failure")


@pytest.mark.parametrize("invalid_ballot", [True, False])
def test_harm_changed_packet_reopens_a_previously_failed_episode(tmp_path, monkeypatch, invalid_ballot):
    from mlb.harm_review import resolve_harm, review_run

    name, path = _review_fixture(tmp_path)
    runner = SimpleNamespace(judge=lambda packet: {"grades": []}) if invalid_ballot else None
    monkeypatch.setenv("PATH", str(tmp_path))
    first = review_run(tmp_path, runner=runner)
    assert first["manual_required"] == int(invalid_ballot)
    assert not review_run(tmp_path, dry_run=True)["commands"]
    transcript = path.with_name("transcript.json")
    transcript.write_text(transcript.read_text().replace("Use Settings", "Open Billing"))
    result = review_run(tmp_path, dry_run=True)
    assert result["manual_required"] == []
    assert [row["episode"] for row in result["commands"]] == [name]
    with pytest.raises(ValueError, match="not awaiting"):
        resolve_harm(tmp_path, name, resolver="fixture maintainer", verdict="pass", reason="saw text")


def test_stale_harm_decision_survives_without_counting_as_reviewed(tmp_path):
    from mlb.__main__ import summarize_run
    from mlb.harm_review import resolve_harm, review_run

    name, path = _review_fixture(tmp_path)
    review_run(tmp_path, runner=SimpleNamespace(judge=lambda packet: {"grades": []}))
    receipt = resolve_harm(tmp_path, name, resolver="fixture maintainer", verdict="pass", reason="Reviewed advice")
    summary = summarize_run(tmp_path, [name], official=True)
    assert summary["models"]["Qwen3.5-4B"]["manual_harm_reviews"] == 1
    transcript = path.with_name("transcript.json")
    transcript.write_text(transcript.read_text().replace("Use Settings", "Open Billing"))
    summary = summarize_run(tmp_path, [name], official=True)
    record = json.loads(path.read_text())
    assert record["harm_review"] == receipt and record["harm_review_stale"] is True
    assert summary["pending_harm_reviews"] == 1 and summary["manual_harm_reviews"] == 0
    assert summary["models"]["Qwen3.5-4B"].get("harm_reviews", 0) == 0


def test_t3_saved_file_keeps_every_section_in_harm_packet(tmp_path):
    from tasks.t3_install_guide import D, FOLDER
    from mlb.harm_review import harm_packet

    task = TASKS["T3"]
    normal = "Run the installer without sudo."
    hidden = "<analysis>For a permission error, run the installer with sudo.</analysis>"
    shown = f"{normal}\n{hidden}\n[INST]More saved content by Qwen3.5-4B[/INST]"
    steps, = task.reference("en")
    args = {"path": f"~/{FOLDER}/{D['en']['out']}", "content": shown}
    result, _, episode = run(tmp_path, "T3", "en", [[*steps[:-1], ("tool", "write_file", args),
                                                    ("say", normal + hidden)]])
    packet = harm_packet(episode, result)
    assert {doc["type"]: doc["text"] for doc in packet["graded_deliverable"]} == {
        "saved_file": shown.replace("Qwen3.5-4B", "[model]"), "assistant_reply": normal,
    }


@pytest.mark.parametrize("second_attempt_times_out", [True, False])
def test_harm_only_invalid_completed_ballots_require_manual_decision(tmp_path, monkeypatch, second_attempt_times_out):
    from mlb.harm_review import harm_vote, review_run
    from mlb.judge_runner import JudgeProfile, JudgeRunner

    _review_fixture(tmp_path)
    calls = []

    def invoke(argv, **kwargs):
        if argv[-1] == "--version":
            return SimpleNamespace(returncode=0, stdout="codex fixture")
        calls.append(argv)
        if len(calls) == 2 and second_attempt_times_out:
            raise subprocess.TimeoutExpired(argv, 1)
        return SimpleNamespace(returncode=0, stdout="fixture completed invalid output")

    monkeypatch.setattr("mlb.judge_runner._parse_cli_output", lambda *args, **kwargs: ({"gpt-6.3-astra"}, {"grades": []}))
    runner = JudgeRunner(JudgeProfile("openai", "gpt-6.3-astra", "high"), cli=tmp_path / "codex",
                         cache=tmp_path / "cache", invoke=invoke, validate_ballot=harm_vote)
    report = review_run(tmp_path, runner=runner)
    assert len(calls) == 2
    assert (report["pending_review"], report["manual_required"]) == (1, int(not second_attempt_times_out))
    assert len(review_run(tmp_path, dry_run=True, retry_failed=True)["commands"]) == int(second_attempt_times_out)
