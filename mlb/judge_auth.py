"""Minimal subscription credentials and rotation handling for isolated judge calls."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import subprocess

from .home import write_private_json


class JudgeCallError(RuntimeError):
    pass


class JudgeAuthError(JudgeCallError):
    pass


CODEX_REFRESH_AGE = timedelta(days=8)
CODEX_REFRESH_MARGIN = timedelta(days=1)
CLAUDE_EXPIRY_MARGIN = timedelta(minutes=5)
CODEX_REAUTH = "Subscription credentials are too old or incomplete. Please run Codex normally once, then retry."
CLAUDE_REAUTH = "The Claude subscription token expires too soon. Please run Claude normally once, then retry."


def _codex_auth(path):
    data = json.loads(path.read_bytes())
    tokens = data.get("tokens")
    if (data.get("auth_mode") != "chatgpt" or data.get("OPENAI_API_KEY") or not isinstance(tokens, dict)
            or any(not isinstance(tokens.get(name), str) or not tokens[name]
                   for name in ("access_token", "refresh_token"))):
        raise JudgeAuthError(CODEX_REAUTH)
    return data


def _refresh_time(data):
    try:
        recorded = datetime.fromisoformat(data["last_refresh"])
    except (ValueError, KeyError, TypeError):
        raise JudgeAuthError(CODEX_REAUTH) from None
    if recorded.tzinfo is None:
        raise JudgeAuthError(CODEX_REAUTH)
    return recorded


def _save_rotation(staged, primary, original):
    updated = _codex_auth(staged)
    if updated["tokens"] == original["tokens"]:
        return
    if updated["tokens"].get("account_id") != original["tokens"].get("account_id"):
        raise JudgeAuthError("The isolated Codex account changed. Check the primary Codex login.")
    current = _codex_auth(primary)
    if current["tokens"] == updated["tokens"]:
        return
    if current["tokens"] != original["tokens"]:
        raise JudgeAuthError("The primary Codex login changed during judging. Check it in Codex before retrying.")
    write_private_json(primary, {**current, "tokens": updated["tokens"], "last_refresh": updated["last_refresh"]})


@contextmanager
def stage_subscription_auth(profile, env, *, timeout=180):
    """Stage and reconcile under the same lock, including on failures and timeouts."""
    budget = timedelta(seconds=timeout)
    if profile.provider == "openai":
        primary = Path.home() / ".codex" / "auth.json"
        staged = Path(env["CODEX_HOME"]) / "auth.json"
        lock = primary.with_name(".maclocalbench-judge-auth.lock")
        try:
            fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError:
            raise JudgeAuthError(CODEX_REAUTH) from None
        with os.fdopen(fd, "rb+") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX)
                original = _codex_auth(primary)
                age = datetime.now(timezone.utc) - _refresh_time(original)
                if age < -timedelta(minutes=1) or age + budget >= CODEX_REFRESH_AGE - CODEX_REFRESH_MARGIN:
                    raise JudgeAuthError(CODEX_REAUTH)
                fields = ("auth_mode", "tokens", "last_refresh", "OPENAI_API_KEY")
                write_private_json(staged, {key: original[key] for key in fields if key in original})
            except (OSError, ValueError, KeyError, TypeError):
                raise JudgeAuthError(CODEX_REAUTH) from None
            try:
                yield
            finally:
                try:
                    _save_rotation(staged, primary, original)
                except (OSError, ValueError, KeyError, TypeError):
                    raise JudgeAuthError("The rotated Codex credentials could not be reconciled. Check the primary Codex login.") from None
        return

    try:
        output = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                                capture_output=True, timeout=10, check=True).stdout
        oauth = json.loads(output)["claudeAiOauth"]
        token, expires = oauth["accessToken"], oauth["expiresAt"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        raise JudgeAuthError(CLAUDE_REAUTH) from None
    cutoff = datetime.now(timezone.utc) + CLAUDE_EXPIRY_MARGIN + budget
    if (not isinstance(token, str) or not token or re.search(r"\s|[\x00-\x1f]", token)
            or type(expires) not in {int, float} or not math.isfinite(expires)
            or expires <= cutoff.timestamp() * 1000):
        raise JudgeAuthError(CLAUDE_REAUTH)
    env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    try:
        yield
    finally:
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
