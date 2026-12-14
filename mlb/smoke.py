"""Exercise the tool protocol end to end in one disposable episode."""

import json
import tempfile
from pathlib import Path

from . import RUNS
from .harness import run_episode
from .models import OpenAIModel
from .provenance import engine_metadata, requires_raw_text
from .taskbase import Check, Task

FILES = {
    'Documents/协议 "测试".txt': '第一行\n"quoted" \\ backslash\n',
    "Documents/第二份.txt": "第二份\n",
}
DONE = "SMOKE_OK"


class ProtocolSmoke(Task):
    id = "protocol-smoke"
    prompts = {
        "en": "Use one response containing two write_file tool calls to create both of the following files. "
              f"Here are the exact paths relative to home and the exact contents, represented as JSON elements. "
              f"{json.dumps(FILES, ensure_ascii=False)} "
              f"After both tool results succeed, answer with {DONE} and nothing else.",
    }

    def build(self, fx, lang):
        fx.dir("Documents")

    def verify(self, ctx):
        checks = [Check("paths and escaped text are exact", all(
            (ctx.home / path).is_file() and (ctx.home / path).read_text() == content for path, content in FILES.items()), kind="mechanical")]
        writes = [call for call in ctx.tool_log if call["name"] == "write_file"]
        checks.append(Check("each write executed once", len(writes) == len(FILES) and all(c["ok"] for c in writes), kind="mechanical"))
        checks.append(Check("final answer marker", ctx.answer().strip() == DONE, state=False, kind="mechanical"))
        return checks


def smoke(model, base_url, *, sampling=None, timeout=600, out=None, synthetic_home=False, require_thinking=True,
          engine="mlx_lm.server", engine_version=None, tool_format=None, thinking_prefill="none", engine_python=None):
    if out is None:
        RUNS.mkdir(parents=True, exist_ok=True)
        out = Path(tempfile.mkdtemp(prefix="smoke-", dir=RUNS))
    raw_required = requires_raw_text(engine)
    metadata = engine_metadata(engine, engine_python) if engine == "mlx_lm.server" and engine_python else {}
    client = OpenAIModel(base_url, model, sampling or {}, max_tokens=4096, timeout=timeout,
                         tool_format=tool_format, thinking_prefill=thinking_prefill, engine=engine,
                         engine_version=engine_version or metadata.get("versions", {}).get("mlx-lm"),
                         engine_framing_sha256=metadata.get("framing_sha256"))
    result = run_episode(ProtocolSmoke(), "en", client, out, out / "_fixture",
                         synthetic_home=synthetic_home, raw_text_required=raw_required)
    calls = json.loads((out / "tools.json").read_text())["calls"]
    multi_call = any(call["tool_calls"] == len(FILES) and not call.get("tool_parse_issues")
                     and not call.get("schema_errors")
                     and (not raw_required or call.get("raw_call_count") == len(FILES)) for call in calls)
    thinking_then_answer = bool(calls and calls[-1]["reasoning_chars"] and calls[-1]["finish_reason"] == "stop"
                                and not calls[-1].get("reasoning_only_stop"))
    decoded = [call for call in calls if call["decoded_reply"]]
    raw_text_available = bool(decoded) and all(call["raw_text"] == "available" for call in decoded)
    gates = {
        "raw_text_unavailable": result["raw_text_missing_calls"] == 0,
        "multi_call_missing": multi_call,
        "thinking_then_answer_missing": thinking_then_answer or not require_thinking,
    }
    failed_gates = [name for name, ok in gates.items() if not ok]
    return {"passed": result["passed"] and not result["invalid"] and not failed_gates,
            "failed_gates": failed_gates,
            "protocol_review_count": result["protocol_review_count"],
            "raw_text_available": raw_text_available, "raw_text_required": raw_required,
            "tool_call_format": tool_format, "thinking_prefill": thinking_prefill, "thinking_required": require_thinking,
            "tool_call_parsed": multi_call, "thinking_then_answer": thinking_then_answer,
            "tool_parse_issues": result["tool_parse_issues_by_kind"], "checks": result["checks"],
            "failure": result["failure"], "invalid": result["invalid"], "model_calls": result["model_calls"],
            "seconds": result["wall_seconds"], "episode": out.name}
