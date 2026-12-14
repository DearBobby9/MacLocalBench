"""Drive the pinned engine's text path without importing MLX or loading weights."""

import ast
import hashlib
import importlib
import importlib.util
import json
import logging
import sys
import types
import uuid
from collections import deque
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, get_args


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def namespace(name, path):
    package = types.ModuleType(name)
    package.__path__ = [str(path)]
    sys.modules[name] = package


def source_tree(path):
    return ast.parse(path.read_text(), filename=path.name)


def execute(nodes, scope):
    tree = ast.Module(body=nodes, type_ignores=[])
    exec(compile(tree, "<installed text protocol>", "exec"), scope)


def definitions(tree, names):
    selected = [item for item in tree.body if getattr(item, "name", None) in names]
    assert {item.name for item in selected} == set(names)
    return selected


def assigns(node, name):
    return isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id == name


def slice_from(body, variable):
    return next(i for i, node in enumerate(body) if assigns(node, variable))


def lm_decoder(site, parser):
    generation = source_tree(site / "mlx_lm/generate.py")
    server = source_tree(site / "mlx_lm/server.py")
    scope = dict(globals(), TokenizerWrapper=types.SimpleNamespace)
    reader_api = any(assigns(node, "TextState") for node in generation.body)
    helpers = {"_build_trie", "TextStateMachine", "_check_state" if reader_api else "make_text_state_machine"}
    declarations = [node for node in generation.body if assigns(node, "TextState")]
    execute(declarations + definitions(generation, helpers), scope)
    execute(definitions(server, {"ToolCallFormatter"}), scope)

    # Execute the actual non-streamed server loop with mock generated chunks.
    # The LLM call, HTTP writer and token accounting beyond this loop are unused.
    method = next(node for node in ast.walk(server) if isinstance(node, ast.FunctionDef)
                  and any(assigns(part, "tool_formatter") for part in node.body))
    start = slice_from(method.body, "tool_formatter")
    loop = next(i for i in range(start, len(method.body)) if isinstance(method.body[i], ast.Try))
    body = method.body[loop].body
    # The verified raw-text patch initializes its buffer before this loop.
    generation_start = next(i for i, node in enumerate(body) if isinstance(node, ast.For)
                            and isinstance(node.target, ast.Name) and node.target.id == "gen")
    assert all(assigns(node, "mlb_raw_chunks") for node in body[:generation_start])
    stream = next(i for i, node in enumerate(body) if isinstance(node, ast.If)
                  and isinstance(node.test, ast.Attribute) and node.test.attr == "stream")
    collect = method.body[start:loop] + body[:stream]
    collect = compile(ast.Module(body=collect, type_ignores=[]), "<installed completion collector>", "exec")

    tokenize = next(node for node in ast.walk(server) if isinstance(node, ast.FunctionDef) and node.name == "_tokenize")
    begin = slice_from(tokenize.body, "initial_state")
    initial = compile(ast.Module(body=tokenize.body[begin:begin + 3], type_ignores=[]),
                      "<installed initial state>", "exec")

    def decode(case, schemas):
        opening, closing = case["thinking_markers"]
        prompt = opening if case["prefill"] and opening else ""
        tokenizer = types.SimpleNamespace(
            has_thinking=bool(opening), think_start=opening, think_end=closing,
            has_tool_calling=True, tool_call_start=parser.tool_call_start, tool_call_end=parser.tool_call_end,
            response_initial_state=None, response_transitions={}, structural_markers=(),
            rfind_think_start=lambda tokens: tokens.rfind(opening),
            rfind_think_end=lambda tokens: tokens.rfind(closing),
        )
        state_scope = dict(scope, tokenizer=tokenizer, prompt=prompt)
        exec(initial, state_scope)
        sm = (scope["TextStateMachine"].from_tokenizer(tokenizer) if reader_api
              else scope["make_text_state_machine"](tokenizer))
        # Split even inside markers to exercise the engine's buffering;
        # stop uses an empty final chunk, as with a discarded EOS.
        raw = case["raw"]
        chunks = [types.SimpleNamespace(text=raw[i:i + 7], finish_reason=None, token=0)
                  for i in range(0, len(raw), 7)]
        chunks.append(types.SimpleNamespace(text="", finish_reason=case["finish"], token=0))
        context = types.SimpleNamespace(tool_parser=parser.parse_tool_call, text_sm=sm,
                                        initial_state=state_scope["initial_state"])
        env = dict(scope, ctx=context, self=types.SimpleNamespace(stream=False),
                   request=types.SimpleNamespace(tools=schemas),
                   args=types.SimpleNamespace(logprobs=False, top_logprobs=0), response=chunks)
        errors = []
        try:
            exec(collect, env)
            calls = env["tool_calls"] if reader_api else env["tool_formatter"](env["tool_calls"])
        except (KeyError, TypeError, AttributeError) as exc:
            # A formatter failure is a failed tool turn, rather than a decoded batch.
            calls = []
            errors.append(type(exc).__name__)
        if reader_api:
            pending = env["pending"]
            data = dict(frames=len(pending.tool_calls), reasoning=pending.reasoning, content=pending.content)
        else:
            data = dict(frames=len(env["tool_calls"]), reasoning=env["reasoning_text"], content=env["text"])
        return dict(data, calls=wire_calls(calls), errors=errors, finish=env["finish_reason"])

    return decode


def vlm_decoder(site, parser, tool_format):
    extractor = importlib.import_module("mlb_ref_tools.extractor")
    state = source_tree(site / "mlx_vlm/server/responses_state.py")
    scope = dict(globals(), process_tool_calls=extractor.process_tool_calls,
                 minicpm5=parser if tool_format == "minicpm5" else None, ParseResult=extractor.ParseResult)
    constants = [node for node in state.body if assigns(node, "_CONTENT_MARKERS")]
    execute(constants + definitions(state, {"ThinkingStreamDelta", "ThinkingStreamState", "_strip_content_markers",
                                "make_response_stream_state", "prompt_has_open_thinking",
                                "parse_assistant_tool_calls"}), scope)

    def decode(case, schemas):
        opening, closing = case["thinking_markers"]
        prompt = opening if case["prefill"] and opening else ""
        starts = scope["prompt_has_open_thinking"](prompt, bool(case["prefill"]), opening, closing)
        kwargs = dict(starts_in_thinking=starts, thinking_start_token=opening, thinking_end_token=closing)
        thought = scope["ThinkingStreamState"](starts, opening, closing).feed(case["raw"], last=True)
        try:
            result = scope["parse_assistant_tool_calls"](case["raw"], parser, schemas,
                                                        **kwargs, finish_reason=case["finish"])
        except ValueError as exc:
            return {"calls": [], "frames": None, "errors": [type(exc).__name__],
                    "reasoning": thought.reasoning, "content": "", "finish": case["finish"]}
        finish = "tool_calls" if result.calls and case["finish"] != "length" else case["finish"]
        return {"calls": wire_calls(result.calls), "frames": None, "errors": list(result.errors),
                "reasoning": thought.reasoning, "content": result.remaining_text or "", "finish": finish}

    return decode


def wire_calls(items):
    return [{"name": item["function"]["name"], "arguments": json.loads(item["function"]["arguments"])}
            for item in items]


def main():
    logging.disable(logging.CRITICAL)
    request = json.load(sys.stdin)
    site = Path(request["site"])
    for source, expected in request["sha256"].items():
        observed = hashlib.sha256((site / source).read_bytes()).hexdigest()
        if observed not in {expected, request.get("patched_sha256", {}).get(source)}:
            raise RuntimeError(f"Engine text protocol source changed: {source}")
    relative = request["parser"]
    if relative.startswith("mlx_lm/"):
        parser = load_module("mlb_ref_parser", site / relative)
        decode = lm_decoder(site, parser)
    else:
        root = site / "mlx_vlm/tools"
        namespace("mlb_ref_tools", root)
        namespace("mlb_ref_tools.parsers", root / "parsers")
        parser = importlib.import_module(f"mlb_ref_tools.parsers.{Path(relative).stem}")
        decode = vlm_decoder(site, parser, request["format"])
    package_version = version("mlx-lm" if relative.startswith("mlx_lm/") else "mlx-vlm")
    print(json.dumps([dict(decode(case, request["schemas"]), engine_version=package_version,
                           engine_framing_sha256=request["sha256"].get("mlx_lm/generate.py"))
                      for case in request["cases"]], ensure_ascii=False))


if __name__ == "__main__":
    main()
