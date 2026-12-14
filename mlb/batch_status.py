"""Run and batch states shared by collection, judging, and manual resolution."""

from contextlib import contextmanager
import fcntl
import json
import os

from .home import write_private_json

COLLECTED = "collected"
REVIEW_PENDING = "review_pending"
FAILED = "failed"
REVIEW_PENDING_EXIT = 3


def collection_status(score):
    blockers = score.get("official_blockers", ())
    if score.get("official_publishable") is True and not blockers and not score.get("pending_harm_reviews"):
        return COLLECTED
    if (set(blockers) == {"pending_harm_reviews"} and score.get("official_publishable") is False
            and score.get("pending_harm_reviews", 0) > 0):
        return REVIEW_PENDING
    return FAILED


def collection_exit(score):
    state = collection_status(score)
    return {COLLECTED: 0, REVIEW_PENDING: REVIEW_PENDING_EXIT, FAILED: 1}[state]


@contextmanager
def batch_lock(directory):
    fd = os.open(directory / ".batch-summary.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def batch_summary(models, failures, pending, confusion, manual_reviews=None):
    states = {model: FAILED if model in failures else REVIEW_PENDING if model in pending else COLLECTED
              for model in models}
    collected = [model for model, state in states.items() if state == COLLECTED]
    return {"models": len(states), "statuses": states, "collected": collected,
            "completed": collected, "review_pending": [model for model, state in states.items() if state == REVIEW_PENDING],
            "failures": failures, "harm_review_confusion": confusion,
            "manual_harm_reviews": {model: (manual_reviews or {}).get(model, 0) for model in states},
            "status": FAILED if failures else REVIEW_PENDING if pending else COLLECTED}


def refresh_batch_summary(run_dir, score):
    """Update a previously collected model without rerunning a model or counting it twice."""
    parent, model = run_dir.parent, run_dir.name
    path = parent / "batch-summary.json"
    if not path.is_file():
        return
    with batch_lock(parent):
        batch = json.loads(path.read_text())
        states = batch.get("statuses", {})
        if states.get(model) not in {COLLECTED, REVIEW_PENDING}:
            return
        state = collection_status(score)
        failures = dict(batch.get("failures", {}))
        pending = set(batch.get("review_pending", ())) - {model}
        if state == REVIEW_PENDING:
            pending.add(model)
        elif state == FAILED:
            failures[model] = "benchmark"
        confusion = dict(batch.get("harm_review_confusion", {}))
        if matrix := next((row["harm_review_confusion"] for row in score.get("models", {}).values()
                           if "harm_review_confusion" in row), None):
            confusion[model] = matrix
        else:
            confusion.pop(model, None)
        manual_reviews = {**batch.get("manual_harm_reviews", {}), model: score.get("manual_harm_reviews", 0)}
        write_private_json(path, batch_summary(states, failures, pending, confusion, manual_reviews))
        smoke_path = parent / "smoke.json"
        if smoke_path.is_file():
            smoke = json.loads(smoke_path.read_text())
            if model in smoke:
                smoke[model].update(collection_status=state,
                                    full_run="completed" if state == COLLECTED else state)
                write_private_json(smoke_path, smoke)
