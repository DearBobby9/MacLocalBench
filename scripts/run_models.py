#!/usr/bin/env python3
"""Download candidate models, smoke-test their tool calling, and run the task suite on each.

  fetch  - download every model in the config
  run    - for each model: start its server, smoke-test it, run `python -m mlb run`, stop the server
Progress lines go to stdout; per-model logs go to runs/<name>/logs/.
"""

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mlb.batch_status import (COLLECTED, FAILED, REVIEW_PENDING, REVIEW_PENDING_EXIT,
                              batch_lock, batch_summary, collection_status)  # noqa: E402
from mlb.home import write_private_json  # noqa: E402
from mlb.lineup import RELEASE_CONFIG, TOKENIZER_FIELDS, load_lineup, local_name, verify_tokenizer_pins  # noqa: E402
from mlb.provenance import tokenizer_provenance  # noqa: E402
from mlb.native_calls import FORMATS  # noqa: E402
from mlb.protocol import THINK_PREFILLS  # noqa: E402

VENV = ROOT / ".local" / "venv" / "bin"
MODELS = ROOT / ".local" / "models"
PORT = 8899
# The smoke prompt is sampled at the model's release settings, so a model may need several tries.
SMOKE_ATTEMPTS = 8
FALLBACK_SAMPLING = {"temperature": 0.6, "top_p": 0.95}


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def model_dir(m):
    return MODELS / local_name(m)


def engine_version(model):
    venv = ROOT / ".local" / model.get("venv", "venv") / "bin"
    package = model.get("engine", "mlx_lm.server").split(".")[0]
    code = (
        "import sys; from importlib.metadata import distribution; "
        "d = distribution(sys.argv[1]); print(d.version); "
        "print(d.read_text('direct_url.json') or '{}')"
    )
    out = subprocess.check_output([str(venv / "python"), "-c", code, package], text=True)
    version, provenance = out.split("\n", 1)
    origin = json.loads(provenance)
    expected_version = model.get("engine_version")
    if expected_version and version != expected_version:
        raise RuntimeError(f"{package} must be installed at version {expected_version} for {model['id']}")
    revision = model.get("engine_revision")
    if revision:
        commit = origin.get("vcs_info", {}).get("commit_id")
        if commit != revision and not origin.get("url", "").endswith(f"/{revision}.tar.gz"):
            raise RuntimeError(f"{package} must be installed at {revision} in {venv.parent}")
        return f"{version}+{revision}"
    return version


def served_name(path, model):
    return str(path) if model.get("engine") == "mlx_vlm.server" else "default_model"


def sampling_for(path, m=None):
    """The publisher's model-card recommendation when the config lists one (generation_config.json
    often lacks top_p, top_k or penalties the card recommends), else generation_config.json defaults,
    else a common thinking-model default."""
    if m and m.get("sampling"):
        return dict(m["sampling"]), m.get("sampling_source", "model card")
    cfg = path / "generation_config.json"
    sampling = dict(FALLBACK_SAMPLING)
    source = "fallback"
    if cfg.exists():
        data = json.loads(cfg.read_text())
        picked = {k: data[k] for k in ("temperature", "top_p", "top_k", "min_p", "repetition_penalty", "presence_penalty") if k in data}
        if picked.get("repetition_penalty") == 1.0:
            picked.pop("repetition_penalty")  # 1.0 means none
        if not picked.get("presence_penalty"):
            picked.pop("presence_penalty", None)
        if picked.get("top_k") is not None and picked["top_k"] <= 0:
            picked.pop("top_k")  # -1/0 mean "disabled"; mlx_lm.server rejects negative values
        if picked:
            sampling, source = picked, "generation_config.json"
    return sampling, source


def start_server(path, logfile, model=None):
    model = model or {}
    engine = model.get("engine", "mlx_lm.server")
    venv = ROOT / ".local" / model.get("venv", "venv") / "bin"
    port = model.get("port", PORT)
    cmd = [str(venv / engine), "--model", str(path), "--port", str(port), "--max-tokens", "8192"]
    is_vlm = engine == "mlx_vlm.server"
    if is_vlm:
        cmd += ["--host", "127.0.0.1", "--enable-thinking"]
    else:
        cmd += ["--prompt-cache-size", "1"]
    env = {**os.environ, "HF_HUB_OFFLINE": "1"} if is_vlm else None
    proc = subprocess.Popen(cmd, stdout=logfile, stderr=subprocess.STDOUT, start_new_session=True, env=env)
    readiness = "/health" if is_vlm else "/v1/models"
    for _ in range(600):
        if proc.poll() is not None:
            return proc, False
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{readiness}", timeout=2) as response:
                if not is_vlm:
                    return proc, True
                health = json.load(response)
                if health.get("model_ready") and health.get("loaded_model") == str(path):
                    return proc, True
                if not health.get("preload_in_progress") and health.get("preload_failures"):
                    return proc, False
        except Exception:
            pass
        time.sleep(1)
    return proc, False


def stop_server(proc):
    if proc and proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(30)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
    time.sleep(3)


def protocol_args(model, sampling):
    tool_format = model.get("tool_call_format")
    prefill = model.get("thinking_prefill")
    if tool_format not in FORMATS or prefill not in THINK_PREFILLS:
        raise ValueError("Declare a supported tool_call_format and thinking_prefill for this model.")
    overrides = sampling.get("chat_template_kwargs") or {}
    control = model.get("thinking_prefill_control")
    enabled = overrides.get("enable_thinking")
    if control == "vlm_enable_thinking" and isinstance(sampling.get("enable_thinking"), bool):
        enabled = sampling["enable_thinking"]
    if control in {"enable_thinking", "reasoning_effort", "vlm_enable_thinking"} and isinstance(enabled, bool):
        prefill = "think" if enabled else "none"
    if control == "reasoning_effort" and overrides.get("reasoning_effort") == "off":
        prefill = "none"
    return ["--tool-call-format", tool_format, "--thinking-prefill", prefill]


def smoke(path, sampling, model, *, version=""):
    port = model.get("port", PORT)
    cmd = [str(VENV / "python"), "-m", "mlb", "smoke", "--model", served_name(path, model),
           "--sampling", json.dumps(sampling), "--base-url", f"http://127.0.0.1:{port}",
           "--engine", model.get("engine", "mlx_lm.server"), "--engine-version", version,
           "--engine-python", str(ROOT / ".local" / model.get("venv", "venv") / "bin" / "python"),
           *protocol_args(model, sampling)]
    if not model.get("thinking", False):
        cmd.append("--no-thinking")
    result = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if not result.stdout:
        raise RuntimeError(result.stderr[:300] or "Tool protocol smoke did not return a result.")
    report = json.loads(result.stdout)
    if not isinstance(report, dict):
        raise ValueError("Tool protocol smoke returned an invalid report.")
    if result.returncode:
        report["passed"] = False
    return report


def fetch(models, out):
    """Download only. Smoke tests happen in `run`, so two models are never loaded at once."""
    out.mkdir(parents=True, exist_ok=True)
    status_path = out / "downloads.json"
    failures = {}
    for m in models:
        status = json.loads(status_path.read_text()) if status_path.exists() else {}
        path = model_dir(m)
        revision = m.get("revision")
        if not revision and (path / "config.json").exists() and list(path.glob("*.safetensors")) and not list(path.rglob("*.incomplete")):
            status[m["id"]] = "ok"
        else:
            log(f"download {m['repo']}")
            cmd = [str(VENV / "hf"), "download", m["repo"], "--local-dir", str(path)]
            if revision:
                cmd += ["--revision", revision]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True)
            except OSError as exc:
                r = subprocess.CompletedProcess(cmd, 1, stderr=str(exc))
            status[m["id"]] = "ok" if r.returncode == 0 else "failed"
            log(f"{'downloaded' if r.returncode == 0 else 'DOWNLOAD FAILED'} {m['id']}" + (f": {r.stderr[-300:]}" if r.returncode else ""))
        for filename, expected in m.get("weights_sha256", {}).items():
            if status[m["id"]] != "ok":
                break
            weight = path / filename
            actual = None
            if weight.is_file():
                with weight.open("rb") as file:
                    actual = hashlib.file_digest(file, "sha256").hexdigest()
            if actual != expected:
                log(f"SHA-256 mismatch for {m['id']}/{filename}: {actual}")
                status[m["id"]] = "failed"
        write_private_json(status_path, status)
        if status[m["id"]] != "ok":
            failures[m["id"]] = "download"
    write_batch_summary(out / "fetch-summary.json", models, failures)
    log(f"fetch finished with {len(failures)} failures")
    return int(bool(failures))


def summary_stamp(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


def completed_summary(path, previous, exit_code, expected):
    if exit_code not in {0, REVIEW_PENDING_EXIT}:
        return None, f"benchmark exited with status {exit_code}"
    current = summary_stamp(path)
    if current is None or current == previous:
        return None, "benchmark did not write a new summary"
    try:
        score = json.loads(path.read_text())
    except (OSError, ValueError):
        return None, "benchmark summary is unreadable"
    if not isinstance(score, dict) or score.get("episodes") != expected:
        return None, f"benchmark summary does not contain the expected {expected} episodes"
    state = collection_status(score)
    if (state == FAILED or state == REVIEW_PENDING and exit_code != REVIEW_PENDING_EXIT
            or state == COLLECTED and exit_code != 0):
        return None, "benchmark summary does not establish a collected run or review-only blocker"
    if not {"pass_rate", "harmful_episodes"} <= score.keys():
        return None, "benchmark summary is missing scoring totals"
    return {**score, "collection_status": state}, None


def write_batch_summary(path, models, failures, pending=(), confusion=None, manual_reviews=None):
    with batch_lock(path.parent):
        write_private_json(path, batch_summary([m["id"] for m in models], failures, pending, confusion or {}, manual_reviews))


def run(models, out, tasks, repeat, langs):
    """For each model, as soon as it is downloaded: load, smoke-test tool calling, run the suite."""
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT):
        raise SystemExit("Official runs require a clean Git worktree (git status --porcelain).")
    out.mkdir(parents=True, exist_ok=True)
    smoke_path = out / "smoke.json"
    from tasks import TASKS

    expected = len(tasks.split(",") if tasks else TASKS) * len(langs.split(",")) * repeat
    failures, pending, confusion, manual_reviews = {}, set(), {}, {}
    for m in models:
        model_id = m["id"]
        smoke_status = json.loads(smoke_path.read_text()) if smoke_path.exists() else {}
        status = smoke_status[model_id] = {}

        def failed(stage, reason):
            failures[model_id] = stage
            status.setdefault("passed", False)
            status.update(stage=stage, failure_reason=reason, collection_status=FAILED)
            if stage == "benchmark":
                status["full_run"] = "failed"
            else:
                status.update(full_run="skipped", skip_reason=reason)
            log(f"{model_id} {stage} failed: {reason}")

        proc = None
        try:
            protocol_args(m, m.get("sampling", {}))
        except ValueError as exc:
            failed("configuration", str(exc))
            write_private_json(smoke_path, smoke_status)
            continue
        waited = 0
        while True:
            downloads = json.loads((out / "downloads.json").read_text()) if (out / "downloads.json").exists() else {}
            if m["id"] in downloads or waited >= 8 * 3600:
                break
            if waited == 0:
                log(f"waiting for {m['id']} to finish downloading")
            time.sleep(60)
            waited += 60
        if downloads.get(model_id) != "ok":
            failed("download", downloads.get(model_id, "not finished"))
            write_private_json(smoke_path, smoke_status)
            continue
        path = model_dir(m)
        try:
            if not TOKENIZER_FIELDS.isdisjoint(m):
                verify_tokenizer_pins(m, tokenizer_provenance(path))
        except (OSError, ValueError) as exc:
            failed("provenance", str(exc))
            write_private_json(smoke_path, smoke_status)
            continue
        with open(out / f"server-{model_id}.log", "a") as lf:
            try:
                try:
                    version = engine_version(m)
                    sampling, source = sampling_for(path, m)
                    proc, ready = start_server(path, lf, m)
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                    failed("load", str(exc))
                    continue
                if not ready:
                    status["load"] = "failed"
                    failed("load", f"server did not become ready (see server-{model_id}.log)")
                    continue
                attempts = []
                for _ in range(SMOKE_ATTEMPTS):
                    try:
                        result = smoke(path, sampling, m, version=version)
                    except Exception as exc:
                        result = {"tool_call_parsed": False, "error": str(exc)[:300]}
                    attempts.append({key: result.get(key) for key in ("passed", "failure", "failed_gates", "error", "episode")})
                    # Sampled replies can miss the exact paths; an exception is not a sampling outcome.
                    if result.get("passed") or "error" in result:
                        break
                status.update({"load": "ok", "sampling": sampling, "sampling_source": source, **result,
                               "smoke_attempts": attempts})
                log(f"smoke {m['id']}: passed={result.get('passed', False)} after {len(attempts)} attempt(s) "
                    f"{result.get('error', '')}")
                if not result.get("passed"):
                    failed("smoke", result.get("error") or result.get("failure")
                           or ", ".join(result.get("failed_gates", [])) or "protocol smoke failed")
                    continue
                name = f"{out.name}/{m['id']}"
                log(f"run {m['id']} sampling={sampling} ({source})")
                port = m.get("port", PORT)
                cmd = [str(VENV / "python"), "-m", "mlb", "run", "--name", name, "--repeat", str(repeat), "--langs", langs,
                       "--model-path", str(path), "--model-name", served_name(path, m),
                       "--publisher", m.get("publisher", m["repo"].split("/")[0]), "--checkpoint-repo", m["repo"],
                       "--engine", m.get("engine", "mlx_lm.server"), "--base-url", f"http://127.0.0.1:{port}", "--engine-port", str(port),
                       "--engine-version", version, "--sampling", json.dumps(sampling),
                       "--engine-python", str(ROOT / ".local" / m.get("venv", "venv") / "bin" / "python"),
                       *protocol_args(m, sampling)]
                if m.get("engine") == "mlx_vlm.server":
                    cmd += ["--thinking", "on (mlx_vlm.server --enable-thinking)"]
                for key in ("revision", "loading_mode"):
                    if key in m:
                        cmd += [f"--{key.replace('_', '-')}", m[key]]
                if tasks:
                    cmd += ["--tasks", tasks]
                summary = ROOT / "runs" / name / "summary.json"
                previous = summary_stamp(summary)
                try:
                    with open(out / f"mlb-{model_id}.log", "a") as ml:
                        child = subprocess.run(cmd, cwd=ROOT, stdout=ml, stderr=subprocess.STDOUT)
                except OSError as exc:
                    failed("benchmark", str(exc))
                    continue
                score, reason = completed_summary(summary, previous, child.returncode, expected)
                if reason:
                    failed("benchmark", reason)
                    continue
                state = score["collection_status"]
                status.update(collection_status=state, full_run="completed" if state == COLLECTED else state)
                if state == REVIEW_PENDING:
                    pending.add(model_id)
                if matrix := next((row["harm_review_confusion"] for row in score.get("models", {}).values()
                                   if "harm_review_confusion" in row), None):
                    confusion[model_id] = matrix
                manual_reviews[model_id] = score.get("manual_harm_reviews", 0)
                label = "done" if state == COLLECTED else state
                log(f"{label} {m['id']}: pass_rate={score['pass_rate']} harmful={score['harmful_episodes']} "
                    f"episodes={score['episodes']} invalid={score.get('invalid_episodes', 0)}")
            finally:
                write_private_json(smoke_path, smoke_status)
                if proc is not None:
                    stop_server(proc)
    write_batch_summary(out / "batch-summary.json", models, failures, pending, confusion, manual_reviews)
    log(f"run finished with {len(failures)} failed benchmark(s) and {len(pending)} awaiting review")
    return 1 if failures else REVIEW_PENDING_EXIT if pending else 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["fetch", "run"])
    p.add_argument("--config", type=Path, default=RELEASE_CONFIG)
    p.add_argument("--name", default="models-v0.2")
    p.add_argument("--only")
    p.add_argument("--tasks")
    p.add_argument("--repeat", type=int, default=3)
    p.add_argument("--langs", default="zh,en")
    a = p.parse_args()
    models = load_lineup(a.config)
    if a.only:
        models = [m for m in models if m["id"] in a.only.split(",")]
    out = ROOT / "runs" / a.name
    if a.cmd == "fetch":
        raise SystemExit(fetch(models, out))
    else:
        raise SystemExit(run(models, out, a.tasks, a.repeat, a.langs))


if __name__ == "__main__":
    main()
