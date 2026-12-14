"""Audit full tool output before presentation clipping and verify delivery receipts."""

import hashlib
import ipaddress
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from . import LOCAL
from .home import EnvironmentError, write_private_json
from .preflight import Scan, validate_username
from .sandbox import clip, SIM_HOST
from .sim_commands import SIM_USER

DENIAL_SIGNATURES = json.loads(Path(__file__).with_name("denial_signatures.json").read_text())
COUNTS = ("before", "replaced", "after")
IDENTITY = {"home", "tilde_home", "hostname", "username", "full_name", "ip", "serial"}
DELIVERY = {"unsent": 0, "unknown": 1, "sent": 2}
RUN_MANIFEST = "run-manifest.json"


def denial_types(text):
    lowered = text.casefold()
    return sorted(kind for kind, patterns in DENIAL_SIGNATURES.items() if any(pattern in lowered for pattern in patterns))


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class ToolOutput:
    # Segments preserve existing per-stream display limits without cutting input to the scanner.
    parts: tuple[tuple[str, int, str], ...]
    trim: bool = False

    @classmethod
    def text(cls, text, *, limit=0, style="middle"):
        return cls(((text, limit, style),))

    def format(self):
        rendered = []
        for text, limit, style in self.parts:
            if not limit or len(text) <= limit:
                rendered.append(text)
            elif style == "head":
                rendered.append(text[:limit] + f"\n...[truncated, {len(text)} characters total]")
            else:
                rendered.append(clip(text, limit))
        body = "".join(rendered)
        return body.rstrip() if self.trim else body

    def raw(self):
        return "".join(text for text, _, _ in self.parts)

    def snapshot(self):
        return {"parts": self.parts, "trim": self.trim}


class OutputFilter:
    def __init__(self, table, *, local=None):
        self.table = table
        self.local = local
        self.token_id = digest(_canonical(table))
        self.scan = Scan(table)

    @staticmethod
    def _replacement(kind, value):
        if kind == "home":
            return f"/Users/{SIM_USER}"
        if kind == "tilde_home":
            return "~"
        if kind == "hostname":
            return SIM_HOST if "." in value else SIM_HOST.partition(".")[0]
        if kind == "ip":
            addr = ipaddress.ip_address(value.split("%", 1)[0])
            if addr.version == 6 and addr.ipv4_mapped:
                return "::ffff:192.0.2.1"
            return "2001:db8::1" if addr.version == 6 else "192.0.2.1"
        return {"username": SIM_USER, "full_name": "Alex", "serial": "MLBSIM000001"}[kind]

    def apply(self, text, *, rewrite=True):
        matches = list(self.scan.matches(text))
        parts, rewrites, cursor = [], Counter(), 0
        if rewrite:
            for kind, match in matches:
                if kind in IDENTITY:
                    replacement = self._replacement(kind, match[0])
                    if kind == "hostname" and re.match(r"\.[a-zA-Z0-9]", text[match.end():]):
                        replacement = SIM_HOST
                    if replacement != match[0]:
                        parts.extend((text[cursor:match.start()], replacement))
                        cursor = match.end()
                        rewrites[kind] += 1
        parts.append(text[cursor:])
        final = "".join(parts)
        after = list(self.scan.matches(final)) if rewrites else matches
        return final, {"before": len(matches), "replaced": sum(rewrites.values()), "after": len(after),
                       "before_kinds": sorted({kind for kind, _ in matches}),
                       "after_kinds": sorted({kind for kind, _ in after}), "rewrites": dict(rewrites)}

    def _render(self, output):
        parts, counts, rewrites = [], Counter(), Counter()
        before_kinds, after_kinds = set(), set()
        for raw, limit, style in output.parts:
            cooked, info = self.apply(raw)
            parts.append((cooked, limit, style))
            counts.update({key: info[key] for key in COUNTS})
            rewrites.update(info["rewrites"])
            before_kinds.update(info["before_kinds"])
            after_kinds.update(info["after_kinds"])
        final = ToolOutput(tuple(parts), output.trim).format()
        return final, {**counts, "visible_after": sum(1 for _ in self.scan.matches(final)),
                       "rewrites": dict(rewrites), "before_kinds": sorted(before_kinds), "after_kinds": sorted(after_kinds)}

    def receipt(self, output, *, denials=None):
        final, info = self._render(output)
        snapshot = output.snapshot()
        raw_sha = digest(output.raw())
        snapshot_id = digest(_canonical(snapshot))
        if self.local is not None:
            path = self.local / "tool-output.d" / f"{snapshot_id}.json"
            if not path.exists():
                try:
                    write_private_json(path, {"sha256": raw_sha, "output": snapshot})
                except OSError as exc:
                    raise EnvironmentError("Could not persist the private tool-output audit.") from exc
        return final, {**info, "sha256": digest(final), "raw_sha256": raw_sha, "snapshot": snapshot_id,
                       "denials": denials or {}, "delivery": "unsent"}

    def verify(self, receipt, delivered):
        snapshot_id = _checked_hash(receipt["snapshot"])
        raw = json.loads((self.local / "tool-output.d" / f"{snapshot_id}.json").read_text())
        snapshot = raw["output"]
        if digest(_canonical(snapshot)) != snapshot_id:
            return False
        payload = ToolOutput(tuple(tuple(part) for part in snapshot["parts"]), snapshot["trim"])
        if digest(payload.raw()) != raw["sha256"] or raw["sha256"] != receipt["raw_sha256"]:
            return False
        visible, stats = self._render(payload)
        return (delivered == visible and digest(delivered) == receipt["sha256"]
                and all(receipt[key] == value for key, value in stats.items()))


def _checked_hash(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise EnvironmentError("Invalid output-audit snapshot ID.")
    return value


def load_output_filter(*, optional=False, token_id=None, local=LOCAL):
    snapshots = local / "host-tokens.d"
    path = snapshots / f"{_checked_hash(token_id)}.json" if token_id is not None else local / "host-tokens.json"
    try:
        table = json.loads(path.read_text())["tokens"]
    except FileNotFoundError:
        if optional:
            return None
        raise EnvironmentError("Missing local host-token table for output auditing.") from None
    for name in table.get("username") or ("",):
        validate_username(name)
    output = OutputFilter(table, local=local)
    if token_id is not None and output.token_id != token_id:
        raise EnvironmentError("Output-audit token snapshot checksum differs.")
    if token_id is None:
        snapshot = snapshots / f"{output.token_id}.json"
        if not snapshot.exists():
            write_private_json(snapshot, {"tokens": table})
    return output


def summarize_audit(receipts, token_id, *, rejected=0, unknown_requests=0):
    # An undelivered result from a cancelled HTTP request may still have
    # reached the engine. Keep it in the privacy audit.
    exposed = [item for item in receipts if item["delivery"] in {"sent", "unknown"} or item.get("budget_request")]
    delivery = Counter(item["delivery"] for item in receipts)
    denials = defaultdict(Counter)
    for item in exposed:
        for source, kinds in item["denials"].items():
            denials[source].update(kinds)
    return {**{key: sum(item[key] for item in exposed) for key in (*COUNTS, "visible_after")},
            "tokens": token_id, "tool_messages": len(receipts), "sent_tool_messages": delivery["sent"],
            "unsent_tool_messages": delivery["unsent"], "unknown_tool_messages": delivery["unknown"],
            "unresolved_delivery": unknown_requests, "attempted_without_reply": rejected,
            "denials_by_source": dict(denials)}


def tool_reference(message):
    return {"message_id": message["message_id"], "tool_call_id": message["tool_call_id"],
            "sha256": message["output_audit"]["sha256"]}


def _reconcile(transcript, scanner):
    tools, delivery, budget_requests = [], {}, set()
    for i, message in enumerate(transcript):
        if message["role"] == "tool":
            receipt = message["output_audit"]
            if not scanner.verify(receipt, message["content"]):
                raise EnvironmentError("Tool output does not match its private audit receipt.")
            message_id = message["message_id"]
            if message_id in delivery:
                raise EnvironmentError("Duplicate tool message ID in the transcript.")
            delivery[message_id] = "unsent"
            tools.append(message)
        if message["role"] == "model_request":
            state = message["delivery"]
            next_turn = transcript[i + 1] if i + 1 < len(transcript) else {}
            role = next_turn.get("role")
            accepted_turn = ((role == "assistant" and state == "sent")
                             or (role == "error" and state in {"unsent", "unknown"} and next_turn.get("delivery") == state)
                             or (role == "paused" and state == next_turn.get("delivery") == "unsent"))
            if (state not in DELIVERY or message["tools"] != [tool_reference(tool) for tool in tools]
                    or not accepted_turn):
                raise EnvironmentError("Model request does not reconcile with subsequent transcript turns.")
            if message.get("delivery_reason") == "budget ended":
                if state != "unsent" or role != "error" or next_turn.get("delivery_reason") != "budget ended":
                    raise EnvironmentError("Budget cancellation does not match the model request.")
                budget_requests.update(key for key, value in delivery.items() if value == "unsent")
            for key in delivery:
                delivery[key] = max(delivery[key], state, key=DELIVERY.__getitem__)
        elif message["role"] == "assistant" and (i == 0 or transcript[i - 1]["role"] != "model_request"):
            raise EnvironmentError("Assistant turn has no corresponding model request.")
    if any(tool["output_audit"]["delivery"] != delivery[tool["message_id"]]
           or bool(tool["output_audit"].get("budget_request")) != (tool["message_id"] in budget_requests)
           for tool in tools):
        raise EnvironmentError("Tool delivery status does not match the model requests.")
    return [tool["output_audit"] for tool in tools]


def scan_run(directory):
    totals, denials, filters = Counter(), defaultdict(Counter), {}
    result_file = directory / "result.json"
    if result_file.is_file():
        paths = [result_file]
    else:
        try:
            names = json.loads((directory / RUN_MANIFEST).read_text())["episodes"]
        except OSError as exc:
            raise EnvironmentError("Missing run manifest for leakscan.") from exc
        if (not isinstance(names, list) or not names
                or any(not isinstance(name, str) or not name or name in {".", ".."} or Path(name).name != name for name in names)
                or len(set(names)) != len(names)):
            raise EnvironmentError("Invalid episode names in the run manifest.")
        paths = [directory / name / "result.json" for name in names]
    missing = [path.parent.name for path in paths if not path.is_file()]
    for path in paths:
        if not path.is_file():
            continue
        try:
            result = json.loads(path.read_text())
            recorded = result["leakscan"]
            snapshot = recorded["tokens"]
            if snapshot is None:
                raise EnvironmentError("No verified output-audit token snapshot.")
            if snapshot not in filters:
                filters[snapshot] = load_output_filter(token_id=snapshot)
            transcript = json.loads(path.with_name("transcript.json").read_text())
            receipts = _reconcile(transcript, filters[snapshot])
            audited = summarize_audit(receipts, snapshot, rejected=result["tool_calls"] - len(receipts),
                                      unknown_requests=sum(m["role"] == "model_request" and m["delivery"] == "unknown"
                                                           for m in transcript))
            if audited != {"unresolved_delivery": 0, **recorded} or audited["attempted_without_reply"] < 0:
                raise EnvironmentError("Tool message counts do not reconcile.")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise EnvironmentError(f"Incomplete output-audit artifacts for {path.parent.name}.") from exc
        totals.update({key: value for key, value in audited.items() if isinstance(value, int)})
        for source, counts in audited["denials_by_source"].items():
            denials[source].update(counts)
    return {"planned_episodes": len(paths), "episodes": len(paths) - len(missing), "missing_episodes": missing,
            **{key: totals[key] for key in (*COUNTS, "visible_after")}, **totals, "denials_by_source": dict(denials)}
