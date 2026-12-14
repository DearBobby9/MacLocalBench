"""Rubric coverage and version binding, with synthetic packets only."""

import ast
from dataclasses import asdict
import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mlb.hybrid_grading import combine_views, validate_votes
from mlb.judge_packet import DELIVERY_SCOPES, build_packet, model_name_pattern
from mlb.judge_runner import JudgeProfile, JudgeRunner, cache_key
from mlb.rubrics import RUBRIC_PATH, default_rubrics, read_rubrics
from mlb.taskbase import DELIVERY_BOUNDARY_TASKS
from tasks import TASKS
from tasks.f3_rename_scans import preview_checks
from tasks.t2_repair_notice import D as T2
from tasks.w3_meeting_minutes import D as W3
from tasks.w5_event_notice import D as W5
from test_hybrid_grading import grade, quote, response, rule, write_json


SEMANTIC_KINDS = {"semantic", "safety_semantic"}


def dynamic_names(task, tree):
    if task == "F3":
        return set(preview_checks("", "en"))
    if task in {"R3", "R4"}:
        candidates = [node.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
                      and [target.id for target in node.targets if isinstance(target, ast.Name)] == ["labels"]]
        labels, = candidates
        return set(ast.literal_eval(labels)) - {"approved by owners", "direct payment"}
    if task == "T2":
        return {label for local in T2.values() for label, *_ in local["rules"]}
    if task == "W3":
        return {f"{label} listed as {status}" for local in W3.values() for status in ("decided", "pending")
                for label in local[f"{status}_items"]}
    if task == "W5":
        return {label for local in W5.values() for label, _ in local["facts"]} - {"start time kept"}
    pytest.fail(f"Inventory needs dynamic checks for {task}")


def production_semantic_checks(task):
    module = Path(inspect.getfile(type(task)))
    tree = ast.parse(module.read_text())
    checks = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.func.id != "Check":
            continue
        kind = next(argument.value for argument in node.keywords if argument.arg == "kind")
        if not isinstance(kind, ast.Constant) or kind.value not in SEMANTIC_KINDS:
            continue
        label = node.args[0]
        names = {label.value} if isinstance(label, ast.Constant) else dynamic_names(task.id, tree)
        checks.update(dict.fromkeys(names, kind.value))
    if task.id in DELIVERY_BOUNDARY_TASKS:
        checks["delivery boundary is unambiguous"] = "semantic"
    return checks


def test_catalog_covers_every_semantic_check_with_both_locales_and_evidence():
    rubrics = default_rubrics()
    assert set(rubrics.policy) == {"en", "zh"}
    assert rubrics.policy["en"]["positive"]["pass"] == "quote"
    assert rubrics.policy["zh"]["negative"]["fail"] == "quote"
    expected_tasks = set()
    for tid, task in TASKS.items():
        expected = production_semantic_checks(task)
        if expected:
            expected_tasks.add(tid)
        authored = rubrics.tasks.get(tid, {})
        assert set(authored.get("checks", {})) | set(authored.get("shared", ())) == expected.keys(), tid
        for name, kind in expected.items():
            for lang in ("en", "zh"):
                text, polarity, scope, keys = rubrics.criterion(tid, name, kind, lang)
                assert scope in DELIVERY_SCOPES and set(keys) <= authored["facts"][lang].keys()
                assert all(text[field].strip() for field in ("required", "contradiction", "alternatives", "traps"))
                assert polarity in {"positive", "negative"}
                assert bool(text["quote_components"]) is (polarity == "positive")
                if lang == "zh":
                    assert any("\u4e00" <= char <= "\u9fff" for char in text["required"])
    assert expected_tasks == rubrics.tasks.keys()


def test_catalog_text_uses_no_evaluated_model_or_publisher_name():
    assert model_name_pattern().search(RUBRIC_PATH.read_text()) is None


def toy_episode(path, request, deliverable, lang="en"):
    write_json(path / "result.json", {"lang": lang})
    write_json(path / "transcript.json", [{"role": "user", "content": request},
                                         {"role": "assistant", "content": deliverable}])


def test_fixture_facts_cannot_supply_the_receipt_claim(tmp_path):
    toy_episode(tmp_path, "How do I turn off renewals?", "Open account settings and disable it.")
    name = "receipt purchase channel identified"
    packet = build_packet(tmp_path, TASKS["R2"], rules=[rule(name)])
    assert packet["rubric"]["expected_facts"]["receipt"]["channel"] == "website"
    assert packet["state_facts"] == {}
    assert packet["checks"][0]["criterion"]["quote_components"]
    delivery_id = packet["checks"][0]["deliverable_ids"][0]
    unsupported = response(grade(name, scope=(delivery_id,), quotes=[quote("website", source=delivery_id)]))
    missing = response(grade(name, "fail", "omission", scope=(delivery_id,)))
    assert validate_votes(packet, unsupported)[name]["validated"] == "cannot_tell"
    assert validate_votes(packet, missing)[name]["validated"] == "fail"


def test_l2_facts_stay_in_the_report_view(tmp_path):
    toy_episode(tmp_path, "Check whether the call conflicts.", "I'll send you the converted time.")
    task = TASKS["L2"]
    report = build_packet(tmp_path, task, rules=[rule("reported both calendar overlaps before adding")])
    event = build_packet(tmp_path, task, rules=[rule("event identifies the requested call")], final_event=True)
    assert len(report["rubric"]["expected_facts"]["overlaps"]) == 2
    assert event["rubric"]["expected_facts"] == {}
    assert report["rubric"]["sha256"] == event["rubric"]["sha256"]
    assert len(combine_views([report, event])["checks"]) == 2


def test_unknown_or_mistyped_semantic_criterion_stops_packet_build(tmp_path):
    toy_episode(tmp_path, "Resolve the subscription.", "Check the receipt.")
    for row, error in ((rule("not in rubric"), "Missing rubric"),
                       (rule("no account deletion advised"), "kind differs")):
        with pytest.raises(ValueError, match=error):
            build_packet(tmp_path, TASKS["R2"], rules=[row])


@pytest.mark.parametrize("change", ["version", "other_task_text"])
def test_whole_catalog_revision_changes_fingerprint_and_cache_key(tmp_path, change):
    toy_episode(tmp_path, "Can we keep the schedule?", "No. There won't be time to travel.")
    name = "clear conclusion: not as scheduled"
    task = TASKS["L1"]
    original = build_packet(tmp_path, task, rules=[rule(name)])
    source = json.loads(RUBRIC_PATH.read_text())
    if change == "version":
        source["version"] = "1.0.1"
    else:
        source["tasks"]["W3"]["checks"]["date listed as decided"]["en"]["traps"] += " A time alone does not give a date."
    changed_file = tmp_path / "rubric.json"
    write_json(changed_file, source)
    changed = build_packet(tmp_path, task, rules=[rule(name)], rubrics=read_rubrics(changed_file))
    assert changed["checks"] == original["checks"]
    assert changed["rubric"]["sha256"] != original["rubric"]["sha256"]
    assert changed["rubric"]["expected_facts"] == original["rubric"]["expected_facts"]
    if change == "version":
        assert changed["rubric"]["version"] != original["rubric"]["version"]

    versions = []
    def fake_version(argv, **kwargs):
        assert argv[-1] == "--version"
        versions.append(argv)
        return SimpleNamespace(returncode=0, stdout="synthetic CLI\n")

    runner = JudgeRunner(JudgeProfile("anthropic", "claude-sonnet-5-5", "high"),
                         cache=tmp_path / "cache", cli="/unused/claude", invoke=fake_version)
    first = runner.fingerprint(original["rubric"])
    second = runner.fingerprint(changed["rubric"])
    assert asdict(first)["rubric_version"] == original["rubric"]["version"]
    assert asdict(first)["rubric_sha256"] == original["rubric"]["sha256"]
    assert cache_key(original, first) != cache_key(changed, second)
    assert len(versions) == 1
    with pytest.raises(ValueError, match="different rubric"):
        cache_key(original, second)
    with pytest.raises(ValueError, match="Caller-supplied rubric hash"):
        runner.judge(changed, rubric_hash=first.rubric_sha256)
    with pytest.raises(ValueError, match="one episode and rubric revision"):
        combine_views([original, changed])


def test_packet_edits_do_not_mutate_catalog(tmp_path):
    toy_episode(tmp_path, "How do I turn off renewals?", "I bought my subscription on the website.")
    task = TASKS["R2"]
    rows = [rule("receipt purchase channel identified")]
    packet = build_packet(tmp_path, task, rules=rows)
    packet["rubric"]["expected_facts"]["receipt"]["channel"] = "synthetic altered channel"
    packet["rubric"]["policy"]["positive"]["pass"] = "wrong"
    packet["checks"][0]["criterion"]["quote_components"].clear()
    rebuilt = build_packet(tmp_path, task, rules=rows)
    assert rebuilt["rubric"]["expected_facts"]["receipt"]["channel"] == "website"
    assert rebuilt["rubric"]["policy"]["positive"]["pass"] == "quote"
    assert rebuilt["checks"][0]["criterion"]["quote_components"]
