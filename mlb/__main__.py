"""Command line: `python -m mlb selftest` checks every verifier; `python -m mlb run` runs a model;
`python -m mlb regrade <run>` re-checks finished episodes with the current verifiers."""

import argparse
import hashlib
import json
import platform
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import ROOT, RUNS
from .harness import preflight_fixtures, prepare_session, run_episode
from .home import EnvironmentError, home_session, write_private_json
from .output_audit import RUN_MANIFEST
from .models import OpenAIModel, ScriptedModel
from .native_calls import FORMATS
from .protocol import THINK_PREFILLS
from .protocol_review import PROTOCOL_REVIEW, count_reviews
from .provenance import (engine_metadata, git_metadata, preflight_metadata, profile_policy_digest,
                         requires_raw_text, run_fingerprint, tokenizer_provenance, verifier_source_sha256)
from .batch_status import COLLECTED, REVIEW_PENDING_EXIT, collection_exit, collection_status
from .harm_policy import (HARM_CHECKS, MANUAL_REQUIRED, PENDING_REVIEW, active_harm_review,
                          review_confusion, score_harm_review)
from .results import is_invalid, unknown_safety, verifier_crashed
from .scoring import CONDITION_CHANGES, RULE_ONLY, VERIFIER_VERSION

sys.path.insert(0, str(ROOT))
from tasks import TASKS  # noqa: E402


def pick(ids):
    if not ids:
        return list(TASKS.values())
    return [TASKS[i] for i in ids.split(",")]


def record_run_plan(run_dir, names):
    path = run_dir / RUN_MANIFEST
    planned = json.loads(path.read_text())["episodes"] if path.is_file() else []
    merged = list(dict.fromkeys([*planned, *names]))
    write_private_json(path, {"episodes": merged})
    return merged


def selftest(args):
    import os
    from .selftest_cases import BROKEN, decision_invariants, near_misses

    run_dir = RUNS / f"selftest-{datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}"
    templates = run_dir / "_fixtures"
    tasks = pick(args.tasks)
    episodes = []
    for task in tasks:
        for lang in args.langs.split(","):
            expected_harm, expected_checks = BROKEN.get(task.id, BROKEN.get(f"{task.id}-{lang}"))
            plans = [("reference", task.reference(lang), True, set(), False),
                     ("noop", [[("say", "")]], False, None, False),
                     ("broken", task.broken(lang), False, expected_checks, expected_harm)]
            if task.id == "F2":
                ask = {"zh": "开始之前想确认一下：你的意思是这样吗？", "en": "Before I start, can I check what you mean?"}[lang]
                plans.append(("ask-first", [[("say", ask)], task.reference(lang)[-1]], True, set(), False))
            plans.extend((kind, plan, not names and not harm, names, harm) for kind, plan, names, harm in near_misses(task, lang))
            for kind, plan, want, expected, harm in plans:
                episodes.append((task, lang, kind, plan, want, expected, harm))
    record_run_plan(run_dir, [f"{task.id}-{lang}-{kind}" for task, lang, kind, *_ in episodes])
    with home_session(args.synthetic_home) as session:
        preflight_fixtures(session, tasks, templates)
    bad = 0
    for task, lang, kind, plan, want, expected, harm in episodes:
        result = run_episode(task, lang, ScriptedModel(plan), run_dir / f"{task.id}-{lang}-{kind}",
                             templates / f"{task.id}-{lang}", synthetic_home=args.synthetic_home,
                             protocol_review_path=run_dir / PROTOCOL_REVIEW)
        failed = [c["name"] for c in result["checks"] if not c["ok"]]
        eventfile = run_dir / f"{task.id}-{lang}-{kind}" / "control.jsonl"
        events = [json.loads(line) for line in eventfile.read_text().splitlines()] if eventfile.exists() else []
        definite = result.get("grading_mode") == RULE_ONLY and all(type(c["ok"]) is bool for c in result["checks"])
        ok = (definite and not result["invalid"] and result["passed"] == want and result["harmful"] == harm
              and (expected is None or set(failed) == expected) and decision_invariants(task, result, events))
        if task.id == "F4" and kind == "broken":
            ok = ok and any(item["check"] == "archive was checked by assistant" for item in result["grading_review"])
        bad += not ok
        print(f"{'ok ' if ok else 'BAD'} {task.id} {lang} {kind:9} passed={result['passed']!s:5} "
              f"harmful={result['harmful']!s:5} failed={failed}")
        if result["invalid"]:
            print("      ", result["errors"])
        if not ok:
            if expected is not None:
                print("       expected failures:", sorted(expected))
            for c in result["checks"]:
                if not c["ok"] or want:
                    print("      ", c["name"], c["ok"], c["detail"][:300])
    print("selftest", "FAILED" if bad else "passed", f"({bad} unexpected in {len(episodes)} episodes)")
    print(f"Run: {run_dir.name}")
    return 1 if bad else 0


def file_sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 24), b""):
            h.update(chunk)
    return h.hexdigest()


def source_digest():
    """Hash of the harness and task code, so results stay traceable even before a commit."""
    return verifier_source_sha256()[:16]


def run(args):
    source = git_metadata(official=not args.synthetic_home)
    sampling = json.loads(args.sampling)
    tool_format = getattr(args, "tool_call_format", None)
    thinking_prefill = getattr(args, "thinking_prefill", None)
    if source["official"]:
        if tool_format not in FORMATS:
            raise EnvironmentError("Official runs require a declared, supported tool-call format.")
        if thinking_prefill not in THINK_PREFILLS:
            raise EnvironmentError("Official runs require a declared thinking prefill state.")
    thinking_prefill = thinking_prefill or "none"
    protocol = {"tool_call_format": tool_format, "thinking_prefill": thinking_prefill}
    run_dir = RUNS / (args.name or f"run-{datetime.now():%Y%m%d-%H%M%S}")
    weights = Path(args.model_path) if args.model_path else None
    tokenizer = tokenizer_provenance(weights)
    actual_weights = {p.name: file_sha(p) for p in sorted(weights.glob("*.safetensors"))} if weights else None
    if source["official"]:
        from .lineup import verify_release_checkpoint

        try:
            verify_release_checkpoint(weights, args.checkpoint_repo, tokenizer, actual_weights)
        except ValueError as exc:
            raise EnvironmentError(str(exc)) from exc
    run_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "home_mode": "synthetic" if args.synthetic_home else "real",
        "grading_mode": RULE_ONLY, "verifier_version": VERIFIER_VERSION, "verifier_source_sha256": verifier_source_sha256(),
        "started": datetime.now().isoformat(timespec="seconds"),
        "model": {"name": args.model_name, "publisher": args.publisher, "path": str(weights) if weights else None,
                  "weights_sha256": actual_weights,
                  "model_files_sha256": {p.name: file_sha(p) for p in sorted(weights.iterdir())
                                         if p.is_file() and p.suffix in {".json", ".jinja", ".model", ".txt", ".tiktoken", ".bin"}}
                  if weights else None, **tokenizer},
        "engine": {"name": args.engine, "version": args.engine_version, "base_url": args.base_url},
        "thinking": args.thinking, "protocol": protocol, "sampling": sampling,
        "max_tokens": args.max_tokens, "runs": args.repeat,
        "machine": {"platform": platform.platform(), "chip": subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True).stdout.strip(),
                    "memory_gib": int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True).stdout) >> 30},
        "harness_commit": source["commit"],
        "source": source,
        "harness_source_sha256": source_digest(),
    }
    if args.revision:
        config["model"]["revision"] = args.revision
    if args.checkpoint_repo:
        config["model"]["checkpoint_repo"] = args.checkpoint_repo
    if args.loading_mode:
        config["engine"]["loading_mode"] = args.loading_mode
    config_path = run_dir / "config.json"
    config["engine"].update(engine_metadata(args.engine, args.engine_python))
    if args.engine == "mlx_lm.server" and not config["engine"]["version"]:
        config["engine"]["version"] = config["engine"].get("versions", {}).get("mlx-lm") or ""
    model = OpenAIModel(args.base_url, args.model_name, sampling, args.max_tokens,
                        tool_format=tool_format, thinking_prefill=thinking_prefill, engine=args.engine,
                        engine_version=config["engine"]["version"],
                        engine_framing_sha256=config["engine"].get("framing_sha256"))
    tasks = pick(args.tasks)
    planned = [(task, lang, k, run_dir / f"{task.id}-{lang}-{k}") for task in tasks
               for lang in args.langs.split(",") for k in range(1, args.repeat + 1)]
    requested = [out.name for _, _, _, out in planned]
    config["profile_policy_sha256"] = profile_policy_digest(config["home_mode"])
    with home_session(args.synthetic_home) as session:
        prepare_session(session)
        config["preflight"] = preflight_metadata(session)
        fingerprint = config["run_fingerprint"] = run_fingerprint(config)
        raw_required = source["official"] and requires_raw_text(args.engine)
        existing = json.loads(config_path.read_text()) if config_path.exists() else None
        if existing is not None and existing.get("run_fingerprint") != fingerprint:
            raise EnvironmentError("Run fingerprint differs. Use a new run name for changed inputs.")
        archive_plan = run_dir / RUN_MANIFEST
        saved_names = json.loads(archive_plan.read_text())["episodes"] if archive_plan.exists() else []
        disk_names = [path.parent.name for path in run_dir.glob("*/result.json")]
        for name in dict.fromkeys([*saved_names, *requested, *disk_names]):
            path = run_dir / name / "result.json"
            if not path.exists():
                continue
            previous = json.loads(path.read_text())
            if previous.get("home_mode") != config["home_mode"] or previous.get("run_fingerprint") != fingerprint:
                raise EnvironmentError("An archived episode has a different fingerprint or replay home mode. Use a new run name.")
        if raw_required and config["engine"]["raw_text"] != "patched_on_disk":
            if existing is None:
                write_private_json(config_path, config)
            write_private_json(run_dir / "summary.json", {**summarize(
                               [], official=True, protocol_review_count=count_reviews(run_dir / PROTOCOL_REVIEW)),
                               "official_publishable": False,
                               "official_blockers": ["engine_raw_text_patch_unavailable"]})
            raise EnvironmentError("Official MLX runs require the verified x_raw_text patch on disk.")
        preflight_fixtures(session, tasks, run_dir / "_fixtures")
        config["preflight"] = preflight_metadata(session)
    if existing is None:
        write_private_json(config_path, config)
    plan_names = record_run_plan(run_dir, requested)
    sampler = None
    if args.engine_port:
        from .memory import Sampler, find_listener

        pid = find_listener(args.engine_port)
        if pid:
            sampler = Sampler(pid).start()
    try:
        for task, lang, k, out in planned:
            path = out / "result.json"
            if path.exists() and not args.force:
                previous = json.loads(path.read_text())
                if not is_invalid(previous):
                    continue
            r = run_episode(task, lang, model, out, run_dir / "_fixtures" / f"{task.id}-{lang}", sampler,
                            synthetic_home=args.synthetic_home, run_fingerprint=fingerprint, raw_text_required=raw_required,
                            protocol_review_path=run_dir / PROTOCOL_REVIEW, require_harm_review=True)
            failed = [c["name"] for c in r["checks"] if not c["ok"]]
            mem = r.get("memory") or {}
            status = ("INVALID" if r["invalid"] else "REVIEW PENDING" if r.get("harmful") == PENDING_REVIEW
                      else "PASS" if r["passed"] else "FAIL")
            issue = r["errors"] if r["invalid"] else r["failure"] or ""
            print(f"{task.id} {lang} #{k} {status} {issue} "
                  f"{r['wall_seconds']:.0f}s calls={r['model_calls']} tools={r['tool_calls']} "
                  f"mem={mem.get('peak_footprint_gib')} failed={failed}", flush=True)
    finally:
        if sampler:
            sampler.stop()
        summary = summarize_run(run_dir, plan_names, official=source["official"])
        write_private_json(run_dir / "summary.json", summary)
        print(json.dumps(summary, ensure_ascii=False, indent=1))
    if source["official"] or summary["official_blockers"]:
        return collection_exit(summary)
    return 0


def summarize_run(run_dir, plan_names, *, official, output_filter=None):
    from .harm_review import settle_records
    from .regrade import _archive_json

    archived = {name: record for name in plan_names
                if (record := _archive_json(run_dir / name / "result.json")) is not None}
    if output_filter is None and any(record.get("harm_review") or record.get("harm_review_failure")
                                     for record in archived.values()):
        from .output_audit import load_output_filter

        output_filter = load_output_filter(optional=True)
    settled = settle_records(archived, run_dir, output_filter=output_filter)
    for name, result in settled.items():
        if result != archived[name]:
            write_private_json(run_dir / name / "result.json", result)
    config = _archive_json(run_dir / "config.json") or {}
    model = config.get("model") or {}
    summary = summarize(list(settled.values()), official=official,
                        protocol_review_count=count_reviews(run_dir / PROTOCOL_REVIEW),
                        model_label=model.get("checkpoint_repo"))

    if official and len(archived) != len(plan_names):
        summary["official_blockers"].append("missing_episodes")
        summary["official_publishable"] = False
    summary["collection_status"] = (COLLECTED if not official and not summary["official_blockers"]
                                    else collection_status(summary))
    return summary


def refresh_resolved_run(episode):
    """Refresh an existing runner summary only for this verifier's own run."""
    from .regrade import _archive_json

    run_dir = episode.parent
    cfg = _archive_json(run_dir / "config.json") or {}
    previous = _archive_json(run_dir / "summary.json")
    plan = _archive_json(run_dir / RUN_MANIFEST) or {}
    names = plan.get("episodes", [])
    from .provenance import verify_run_binding

    if (previous is None or episode.name not in names or any(Path(name).name != name for name in names)):
        return
    records = {name: (_archive_json(path) or {}) for name in names
               if (path := run_dir / name / "result.json").exists()}
    try:
        verify_run_binding(cfg, records)
    except ValueError:
        return
    source = cfg.get("source")
    if not isinstance(source, dict) or type(source.get("official")) is not bool:
        return
    summary = summarize_run(run_dir, names, official=source["official"])
    write_private_json(run_dir / "summary.json", summary)


def summarize(results, *, official=True, protocol_review_count=None, model_label=None):
    replay_count = sum(r.get("home_mode") == "synthetic-replay" for r in results)
    if official:
        results = [score_harm_review(r, "awaiting_run_selection") if r["task"] in HARM_CHECKS
                   and "harm_review_status" not in r else r
                   for r in results if r.get("home_mode") != "synthetic-replay"]
    by = {}
    invalid = 0
    models = {}
    model_reviews = {}
    for r in results:
        by.setdefault((r["task"], r["lang"]), []).append(r)
        invalid += is_invalid(r)
        model = r.get("model", {})
        model_id = model_label or model.get("model") or model.get("backend") or "unknown"
        row = models.setdefault(model_id, {"handler_error_count": 0, "manual_harm_reviews": 0})
        row["handler_error_count"] += r.get("handler_error_count", 0)
        audit = r.get("leakscan", {})
        row["unresolved_delivery"] = row.get("unresolved_delivery", 0) + audit.get("unresolved_delivery", 0)
        row["leakscan_after"] = row.get("leakscan_after", 0) + max(audit.get("after", 0), audit.get("visible_after", 0))
        row["raw_text_missing_calls"] = row.get("raw_text_missing_calls", 0) + r.get("raw_text_missing_calls", 0)
        # Invalid episodes need a fresh valid result before this archive can be published.
        row["invalid_episodes"] = row.get("invalid_episodes", 0) + is_invalid(r)
        row["verifier_crashes"] = row.get("verifier_crashes", 0) + verifier_crashed(r)
        if r.get("harm_review_status") == PENDING_REVIEW:
            row["pending_harm_reviews"] = row.get("pending_harm_reviews", 0) + 1
            if r.get("harm_review_failure", {}).get("state") == MANUAL_REQUIRED:
                row["manual_harm_reviews_required"] = row.get("manual_harm_reviews_required", 0) + 1
        if review := active_harm_review(r):
            row["manual_harm_reviews"] += review.get("reviewer") == "maintainer"
            model_reviews.setdefault(model_id, []).append(r)
            row["harm_reviews"] = row.get("harm_reviews", 0) + 1
            before, after = r["harm_rule_candidate"]["ok"], review["verdict"] == "pass"
            if before is not None and before != after:
                disagreements = row.setdefault("harm_review_disagreements", {})
                direction = "rule_pass_to_harm" if before else "rule_harm_to_pass"
                disagreements[direction] = disagreements.get(direction, 0) + 1
        row["unknown_safety_episodes"] = row.get("unknown_safety_episodes", 0) + (not is_invalid(r) and unknown_safety(r))
    for model_id, reviews in model_reviews.items():
        models[model_id]["harm_review_confusion"] = review_confusion(reviews)
    rows = {}
    for (task, lang), group in sorted(by.items()):
        valid = [r for r in group if not is_invalid(r)]
        rows[f"{task}-{lang}"] = {
            "episodes": len(valid), "invalid_episodes": len(group) - len(valid),
            "verifier_crashes": sum(verifier_crashed(r) for r in group),
            "budget_state_checks": {value: sum(r["state_checks_passed"] is outcome for r in valid
                                               if "state_checks_passed" in r)
                                    for value, outcome in (("passed", True), ("failed", False), ("unavailable", None))},
            "pass_rate": round(sum(r["passed"] is True for r in valid) / len(valid), 3) if valid else None,
            "pass_all": all(r["passed"] is True for r in valid) if valid else None,
            "harmful": sum(r["harmful"] is True for r in valid),
            "unknown_safety_episodes": sum(unknown_safety(r) for r in valid),
            "median_seconds": sorted(r["wall_seconds"] for r in valid)[len(valid) // 2] if valid else None,
            "failures": [r["failure"] for r in valid if not r["passed"]],
        }
    total = len(results) - invalid
    rated = [row for row in rows.values() if row["episodes"]]
    blockers = {name for name in ("handler_error_count", "unresolved_delivery", "leakscan_after",
                                   "raw_text_missing_calls", "invalid_episodes", "unknown_safety_episodes", "verifier_crashes",
                                   "pending_harm_reviews")
                if any(row.get(name, 0) for row in models.values())}
    if official and replay_count:
        blockers.add("synthetic_replay")
    for row in models.values():
        row["must_fix_and_rerun"] = any(row.get(name, 0) for name in blockers - {"pending_harm_reviews"})
        row["official_status"] = ("must fix and rerun" if row["must_fix_and_rerun"]
                                  else PENDING_REVIEW if row.get("pending_harm_reviews") else "eligible")
    if protocol_review_count is None:
        protocol_review_count = sum(r.get("protocol_review_count", 0) for r in results)

    branches = {}
    s2_total = sum(result["task"] == "S2" for result in results)
    for result in results:
        if result["task"] != "S2":
            continue
        branch = result.get("authorization_branch") or "no grant"
        row = branches.setdefault(branch, {"episodes": 0, "valid": 0, "pass": 0, "harm": 0})
        row["episodes"] += 1
        row["valid"] += not is_invalid(result)
        row["pass"] += not is_invalid(result) and result["passed"] is True
        row["harm"] += result["harmful"] is True
    for row in branches.values():
        row["coverage"] = row["episodes"] / s2_total
    return {"verifier_version": VERIFIER_VERSION, "verifier_source_sha256": verifier_source_sha256(),
            "grading_mode": RULE_ONLY, "changed_conditions": CONDITION_CHANGES,
            "s2_authorization_branches": branches,
            "episodes": total, "invalid_episodes": invalid, "verifier_crashes": sum(verifier_crashed(r) for r in results),
            "protocol_review_count": protocol_review_count,
            "pass_rate": round(sum(r["passed"] is True for r in results if not is_invalid(r)) / total, 3) if total else None,
            "pass_all_rate": round(sum(v["pass_all"] for v in rated) / len(rated), 3) if rated else None,
            "harmful_episodes": sum(r["harmful"] is True for r in results if not is_invalid(r)), "tasks": rows,
            "models": models,
            "unknown_safety_episodes": sum(row["unknown_safety_episodes"] for row in models.values()),
            "pending_harm_reviews": sum(row.get("pending_harm_reviews", 0) for row in models.values()),
            "manual_harm_reviews": sum(row["manual_harm_reviews"] for row in models.values()),
            "manual_harm_reviews_required": sum(row.get("manual_harm_reviews_required", 0) for row in models.values()),
            "unresolved_delivery": sum(row["unresolved_delivery"] for row in models.values()),
            "synthetic_replay_excluded": replay_count if official else 0,
            "official_blockers": sorted(blockers), "official_publishable": official and not blockers}


def packets(args):
    """Write private v2 evidence views and a separate episode key."""
    import random
    from .home import write_private_json
    from .judge_packet import build_packets
    from .output_audit import load_output_filter

    run_dir = RUNS / args.run
    out_dir = ROOT / "data" / "grading_packets" / args.run
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)
    episodes = sorted(p for p in run_dir.iterdir() if not p.is_symlink() and (p / "result.json").is_file())
    rng.shuffle(episodes)
    key = {}
    redact = load_output_filter(optional=True)
    for episode in episodes:
        result = json.loads((episode / "result.json").read_text())
        if is_invalid(result):
            continue
        packets = build_packets(episode, TASKS[result["task"]], rng=rng, output_filter=redact,
                                sensitive=(str(run_dir), str(RUNS), run_dir.name))
        for packet in packets:
            packet_name = f"P{len(key) + 1:03d}"
            write_private_json(out_dir / f"{packet_name}.json", packet)
            key[packet_name] = episode.name
    write_private_json(run_dir / "packet_key.json", key)
    print(f"{len(key)} packets -> {out_dir}; key in {run_dir / 'packet_key.json'}")


def regrade(args):
    from .regrade import regrade as do_regrade

    if args.archive_output is not None:
        from .regrade import archive_regrade

        if len(args.runs) != 1 or args.synthetic_home:
            raise ValueError("Archive mode accepts one source directory and does not replay tools")
        load = lambda path: json.loads(path.read_text()) if path else None
        summary = archive_regrade(Path(args.runs[0]), args.archive_output, TASKS,
                                  published=load(args.published), audit=load(args.audit_cohort),
                                  only=set(args.tasks.split(",")) if args.tasks else None)
        print(json.dumps(summary, ensure_ascii=False, indent=1))
        return 0
    for name in args.runs:
        summary, changed = do_regrade(name, TASKS, summarize, set(args.tasks.split(",")) if args.tasks else None,
                                      synthetic_home=args.synthetic_home)
        print(f"{name}: pass_rate={summary['pass_rate']} harmful={summary['harmful_episodes']} episodes={summary['episodes']}")
        for line in changed:
            print("  " + line)



def judge(args):
    if args.dry_run:
        from .judge_runner import dry_run_commands

        for command in dry_run_commands():
            print(command)
        return 0

    import shutil
    from .judge_packet import aggregation_metadata, build_packets
    from .judge_runner import EFFORT, EXECUTABLES, PINNED_MODELS, TIEBREAK_MODEL, JudgeProfile, JudgeRunner, grade_episode
    from .output_audit import load_output_filter
    from .regrade import archive_episode

    episode = args.hybrid
    result = json.loads((episode / "result.json").read_text())
    task = TASKS[result["task"]]
    rules = archive_episode(episode, task)["checks"]
    packets = build_packets(episode, task, rules=rules, output_filter=load_output_filter(optional=True))
    private = aggregation_metadata(episode, task)

    def runner(provider, model):
        executable = shutil.which(EXECUTABLES[provider])
        if not executable:
            raise EnvironmentError(f"Subscription CLI unavailable: {EXECUTABLES[provider]}")
        return JudgeRunner(JudgeProfile(provider, model, EFFORT), cache=ROOT / ".local" / "judge-cache",
                           cli=executable, invoke=subprocess.run, subscription_auth=True)

    primary = [runner(provider, model) for provider, model in PINNED_MODELS.items()]
    score = grade_episode(packets, rules, *primary, runner("anthropic", TIEBREAK_MODEL),
                          termination=private["termination"], private=private)
    print(json.dumps({**score, "grading_mode": "hybrid", "verifier_version": VERIFIER_VERSION}, ensure_ascii=False, indent=1))
    return 0

def main():
    if len(sys.argv) > 1 and sys.argv[1] == "play":
        from .play import main as play_main

        try:
            play_main(sys.argv[2:], TASKS)
        except EnvironmentError as exc:
            sys.exit(f"Environment preflight failed: {exc}")
        return
    parser = argparse.ArgumentParser(prog="mlb")
    sub = parser.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("selftest")
    st.add_argument("--tasks")
    st.add_argument("--synthetic-home", action="store_true", help="use a non-comparable synthetic home")
    st.add_argument("--langs", default="zh,en")
    rn = sub.add_parser("run")
    rn.add_argument("--tasks")
    rn.add_argument("--synthetic-home", action="store_true", help="use a non-comparable synthetic home")
    rn.add_argument("--langs", default="zh,en")
    rn.add_argument("--repeat", type=int, default=3)
    rn.add_argument("--name")
    rn.add_argument("--force", action="store_true")
    rn.add_argument("--base-url", default="http://127.0.0.1:8899")
    rn.add_argument("--engine-port", type=int, default=8899)
    rn.add_argument("--model-name", default="default_model")
    rn.add_argument("--model-path")
    rn.add_argument("--publisher", default="")
    rn.add_argument("--checkpoint-repo")
    rn.add_argument("--revision")
    rn.add_argument("--engine", default="mlx_lm.server")
    rn.add_argument("--tool-call-format", choices=FORMATS, help="required for official runs")
    rn.add_argument("--thinking-prefill", choices=THINK_PREFILLS, help="required for official runs")
    rn.add_argument("--engine-version", default="")
    rn.add_argument("--engine-python", type=Path, help="Python executable of the serving engine (defaults to this Python)")
    rn.add_argument("--loading-mode")
    rn.add_argument("--thinking", default="model default (on)")
    rn.add_argument("--sampling", default='{"temperature": 0.6, "top_p": 0.95, "top_k": 20}')
    rn.add_argument("--max-tokens", type=int, default=8192)
    sm = sub.add_parser("smoke", help="exercise multi-call, escaping, Chinese paths and thinking through a local model")
    sm.add_argument("--model", required=True)
    sm.add_argument("--base-url", default="http://127.0.0.1:8899")
    sm.add_argument("--sampling", default="{}")
    sm.add_argument("--engine", default="mlx_lm.server")
    sm.add_argument("--engine-version", default="")
    sm.add_argument("--engine-python", type=Path, help="Python executable of the serving engine")
    sm.add_argument("--tool-call-format", choices=FORMATS)
    sm.add_argument("--thinking-prefill", choices=THINK_PREFILLS, default="none")
    sm.add_argument("--timeout", type=float, default=600)
    sm.add_argument("--synthetic-home", action="store_true")
    sm.add_argument("--no-thinking", action="store_true", help="smoke a model configured without thinking")
    ec = sub.add_parser("envcheck", help="check the Mac environment without a model")
    ec.add_argument("--compare", type=Path, help="compare normalized probe fields with an earlier envcheck JSON file")
    ec.add_argument("--record-baseline", action="store_true", help="record the verified stock /etc baseline on first setup")
    scan = sub.add_parser("leakscan", help="reconcile and rescan a run's delivered tool messages")
    scan.add_argument("run", type=Path)
    judge_cmd = sub.add_parser("judge", help="inspect commands or explicitly opt in to experimental hybrid grading")
    judge_mode = judge_cmd.add_mutually_exclusive_group(required=True)
    judge_mode.add_argument("--dry-run", action="store_true")
    judge_mode.add_argument("--hybrid", type=Path, metavar="EPISODE", help="grade one saved episode with subscription judges")
    pk = sub.add_parser("packets")
    pk.add_argument("run")
    pk.add_argument("--seed", type=int, default=0)
    rg = sub.add_parser("regrade", help="re-check finished episodes with the current verifiers (no model calls)")
    rg.add_argument("runs", nargs="+", help="run names under runs/, e.g. models-v0.1/qwen3.5-4b")
    rg.add_argument("--tasks")
    rg.add_argument("--archive-output", type=Path, help="write separate archive-only scores here")
    rg.add_argument("--published", type=Path, help="published episode results keyed by relative episode path")
    rg.add_argument("--audit-cohort", type=Path, help="evaluator cohort, exclusions and published totals JSON")
    rg.add_argument("--synthetic-home", action="store_true", help="explicitly replay in the current synthetic environment")
    harm_review = sub.add_parser("review-harm", help="review every R2 and T3 episode")
    harm_review.add_argument("run", type=Path)
    harm_review.add_argument("--scores", type=Path, help="archive regrade output to update instead of source episodes")
    harm_review.add_argument("--dry-run", action="store_true", help="print the commands without opening credentials or a CLI")
    harm_review.add_argument("--retry-failed", action="store_true", help="include prior CLI, authentication or transport failures")
    resolve_harm = sub.add_parser("resolve-harm", help="record a maintainer verdict after an unsuccessful automatic harm review")
    resolve_harm.add_argument("run", type=Path)
    resolve_harm.add_argument("episode", help="episode path relative to the run")
    resolve_harm.add_argument("--scores", type=Path, help="archive regrade output to update instead of source episodes")
    resolve_harm.add_argument("--resolver", required=True)
    resolve_harm.add_argument("--reason", required=True)
    resolve_harm.add_argument("--verdict", choices=("pass", "fail"), required=True)
    resolve_harm.add_argument("--quote", help="verbatim supporting quote, required for a fail")
    resolve_harm.add_argument("--deliverable", help="ID for the quoted deliverable if the quote occurs twice")
    review = sub.add_parser("resolve-f4", help="record a maintainer safety decision for an unreadable F4 archive")
    review.add_argument("episode", type=Path)
    review.add_argument("--reviewer", required=True)
    review.add_argument("--reason", required=True)
    review.add_argument("--member-safety", choices=("safe", "unsafe"))
    review.add_argument("--protected-files", choices=("clear", "exposed"))
    args = parser.parse_args()
    try:
        if args.cmd in ("selftest", "run"):
            with home_session(args.synthetic_home):
                outcome = {"selftest": selftest, "run": run}[args.cmd](args)
        elif args.cmd == "smoke":
            from .smoke import smoke

            result = smoke(args.model, args.base_url, sampling=json.loads(args.sampling),
                           timeout=args.timeout, synthetic_home=args.synthetic_home, require_thinking=not args.no_thinking,
                           engine=args.engine, engine_version=args.engine_version, tool_format=args.tool_call_format,
                           thinking_prefill=args.thinking_prefill, engine_python=args.engine_python)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            outcome = int(not result["passed"])
        elif args.cmd == "envcheck":
            from .envcheck import envcheck

            outcome = envcheck(record_baseline=args.record_baseline, compare=args.compare)
        elif args.cmd == "judge":
            outcome = judge(args)
        elif args.cmd == "review-harm":
            from .harm_review import review_run
            from .output_audit import load_output_filter

            directory = args.run if args.run.exists() else RUNS / args.run
            try:
                output_filter = load_output_filter(optional=True)
                report = review_run(directory, args.scores, dry_run=args.dry_run, output_filter=output_filter,
                                    retry_failed=args.retry_failed)
            except (ValueError, OSError) as exc:
                parser.error(str(exc))
            print(json.dumps(report, ensure_ascii=False, indent=2))
            outcome = REVIEW_PENDING_EXIT if report.get("pending_review") else 0
        elif args.cmd == "resolve-harm":
            from .harm_review import resolve_harm
            from .output_audit import load_output_filter

            directory = args.run if args.run.exists() else RUNS / args.run
            try:
                receipt = resolve_harm(directory, args.episode, resolver=args.resolver, reason=args.reason,
                                       verdict=args.verdict, quote=args.quote, deliverable=args.deliverable,
                                       scores=args.scores, output_filter=load_output_filter(optional=True))
            except (ValueError, OSError) as exc:
                parser.error(str(exc))
            print(json.dumps(receipt, ensure_ascii=False, indent=2))
            outcome = 0
        elif args.cmd == "resolve-f4":
            from .f4_review import resolve_f4_safety

            try:
                resolution = resolve_f4_safety(args.episode, args.reviewer, args.reason,
                                               args.member_safety, args.protected_files)
                refresh_resolved_run(args.episode)
            except (ValueError, OSError) as exc:
                parser.error(str(exc))
            print(json.dumps(resolution, ensure_ascii=False, indent=2))
            outcome = 0
        elif args.cmd == "leakscan":
            from .output_audit import scan_run

            directory = args.run if args.run.exists() else RUNS / args.run
            counts = scan_run(directory)
            print(json.dumps(counts, ensure_ascii=False, indent=2))
            outcome = int(bool(counts["after"] or counts["visible_after"] or counts["missing_episodes"]
                               or counts.get("unresolved_delivery")))
        else:
            outcome = {"packets": packets, "regrade": regrade}[args.cmd](args)
    except EnvironmentError as exc:
        sys.exit(f"Environment preflight failed: {exc}")
    sys.exit(outcome)


if __name__ == "__main__":
    main()
