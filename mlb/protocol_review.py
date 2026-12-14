"""Private per-run journal of decoded batches rejected by the protocol."""

import fcntl
import json
import os

PROTOCOL_REVIEW = "protocol_review.jsonl"


def append_review(path, event):
    line = json.dumps(event, ensure_ascii=True, default=str) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as journal:
        os.fchmod(journal.fileno(), 0o600)
        fcntl.flock(journal, fcntl.LOCK_EX)
        journal.write(line)


def count_reviews(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return 0
    with os.fdopen(fd, "rb") as journal:
        fcntl.flock(journal, fcntl.LOCK_SH)
        return sum(line.endswith(b"\n") for line in journal)
