"""Model backends: an OpenAI-compatible server (mlx_lm.server) and a scripted model for self-tests."""

import hashlib
import http.client
import json
import socket
import threading
import time
from urllib.parse import urlsplit, urlunsplit
from dataclasses import dataclass
from decimal import Decimal

from .protocol import split_thinking


@dataclass
class Exchange:
    request_sha256: str
    timeout: float
    body: bytes | None = None
    status: int | None = None
    connected: bool = False
    body_complete: bool = False
    raw_text_available: bool = False


class ModelError(Exception):
    def __init__(self, kind, detail, *, delivery="unknown", exchange=None):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.delivery = delivery
        self.exchange = exchange


class Paused(Exception):
    """Raised by an interactive model when it has no next step yet."""


class Reply:
    def __init__(self, content="", reasoning="", tool_calls=None, finish_reason="stop", usage=None, latency=0.0,
                 *, exchange=None, native_text=None, malformed_calls=False, replayed_tool_parse_issues=(),
                 tool_format=None, thinking_prefill="none", engine=None, engine_version=None, engine_framing_sha256=None):
        self.content = content or ""
        self.reasoning = reasoning or ""
        self.tool_calls = tool_calls or []  # [{"id", "name", "arguments": str}]
        self.finish_reason = finish_reason
        self.usage = usage
        self.latency = latency
        self.exchange = exchange
        self.native_text = native_text
        self.malformed_calls = malformed_calls
        self.replayed_tool_parse_issues = replayed_tool_parse_issues
        self.tool_format = tool_format
        self.thinking_prefill = thinking_prefill
        self.engine = engine
        self.engine_version = engine_version
        self.engine_framing_sha256 = engine_framing_sha256


def _post(url, payload, exchange):
    target = urlsplit(url)
    connection_type = {"http": http.client.HTTPConnection, "https": http.client.HTTPSConnection}[target.scheme]
    path = urlunsplit(("", "", target.path, target.query, ""))
    deadline = time.monotonic() + exchange.timeout
    connection = connection_type(target.hostname, target.port, timeout=exchange.timeout)
    watchdog = None
    expired = threading.Event()
    try:
        connection.connect()
        exchange.connected = True
        peer = connection.sock

        def expire():
            expired.set()
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        watchdog = threading.Timer(max(0, deadline - time.monotonic()), expire)
        watchdog.daemon = True
        watchdog.start()
        connection.request("POST", path, payload, {"Content-Type": "application/json"})
        with connection.getresponse() as response:
            exchange.status = response.status
            chunks = []
            try:
                while chunk := response.read1(65536):
                    chunks.append(chunk)
                if expired.is_set():
                    raise TimeoutError("Model HTTP deadline expired while reading the response.")
                if response.length not in {None, 0}:
                    raise http.client.IncompleteRead(b"", response.length)
                exchange.body_complete = True
            finally:
                exchange.body = b"".join(chunks)
    except Exception as exc:
        if expired.is_set() and not isinstance(exc, TimeoutError):
            raise TimeoutError("Model HTTP deadline expired.") from exc
        raise
    finally:
        if watchdog is not None:
            watchdog.cancel()
        connection.close()


class OpenAIModel:
    def __init__(self, base_url, model, sampling, max_tokens, timeout=600, *, tool_format=None,
                 thinking_prefill="none", engine=None, engine_version=None, engine_framing_sha256=None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.sampling = sampling
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.tool_format = tool_format
        self.thinking_prefill = thinking_prefill
        self.engine = engine
        self.engine_version = engine_version
        self.engine_framing_sha256 = engine_framing_sha256

    def describe(self):
        return {"backend": "openai-compatible", "base_url": self.base_url, "model": self.model,
                "sampling": self.sampling, "max_tokens": self.max_tokens,
                "tool_call_format": self.tool_format, "thinking_prefill": self.thinking_prefill}

    def __call__(self, messages, tools, *, timeout=None):
        body = {"model": self.model, "messages": messages, "max_tokens": self.max_tokens, **self.sampling, "stream": False}
        if tools:
            body["tools"] = tools
        payload = json.dumps(body).encode()
        limit = self.timeout if timeout is None else min(self.timeout, timeout)
        exchange = Exchange(hashlib.sha256(payload).hexdigest(), limit)
        start = time.monotonic()
        try:
            _post(f"{self.base_url}/v1/chat/completions", payload, exchange)
            if not 200 <= exchange.status < 300:
                detail = exchange.body.decode("utf-8", "replace")[:500]
                kind = ("context_overflow" if "context" in detail.lower() or "too long" in detail.lower()
                        else "server_error")
                raise ModelError(kind, detail, exchange=exchange)
            return self._decode_reply(exchange, time.monotonic() - start)
        except ModelError:
            raise
        except KeyboardInterrupt as exc:
            exc.exchange = exchange
            raise
        except Exception as exc:
            reason = getattr(exc, "reason", exc)
            delivery = ("unsent" if not exchange.connected and isinstance(reason, ConnectionRefusedError)
                        else "unknown")
            kind = "timeout" if isinstance(reason, TimeoutError) else "server_error"
            raise ModelError(kind, str(exc), delivery=delivery, exchange=exchange) from exc

    def _decode_reply(self, exchange, latency):
        data = json.loads(exchange.body, parse_float=Decimal)
        choice = data["choices"][0]
        message = choice["message"]
        content = message.get("content") or ""
        reasoning = message.get("reasoning") or message.get("reasoning_content") or ""
        finish = choice.get("finish_reason")
        native_text = choice.get("x_raw_text", message.get("x_raw_text", data.get("x_raw_text")))
        if not isinstance(native_text, str):
            native_text = None
        # A decoded answer may already have had its prefill removed by the
        # engine. Apply the prefill to visible text only if it is raw output.
        visible_is_raw = native_text is None or native_text.strip() == content.strip()
        prefill = self.thinking_prefill if not reasoning and visible_is_raw else "none"
        content, inline = split_thinking(content, finish, prefill=prefill, tool_format=self.tool_format)
        reasoning += inline
        exchange.raw_text_available = native_text is not None
        wire_calls = message.get("tool_calls")
        malformed = wire_calls is not None and not isinstance(wire_calls, list)
        calls = []
        for index, call in enumerate(wire_calls if isinstance(wire_calls, list) else []):
            if not isinstance(call, dict) or call.get("type", "function") != "function":
                malformed = True
                continue
            function = call.get("function")
            if not isinstance(function, dict):
                malformed = True
                continue
            call_id = call.get("id")
            if call_id is None:
                call_id = f"call_{exchange.request_sha256[:12]}_{index}"
            calls.append({"id": call_id, "name": function.get("name"), "arguments": function.get("arguments"),
                          "index": index + 1})
        usage = json.loads(json.dumps(data.get("usage"), default=float))
        return Reply(content.strip(), reasoning, calls, finish, usage, latency,
                     exchange=exchange, native_text=native_text, malformed_calls=malformed,
                     tool_format=self.tool_format, thinking_prefill=self.thinking_prefill, engine=self.engine,
                     engine_version=self.engine_version, engine_framing_sha256=self.engine_framing_sha256)


class ScriptedModel:
    """Replays a fixed plan: a list of turns, each a list of ("tool", name, args) or ("say", text)."""

    def __init__(self, turns):
        self.turns = [list(turn) for turn in turns]
        self.turn = 0
        self.step = 0

    def describe(self):
        return {"backend": "scripted"}

    def __call__(self, messages, tools):
        if self.turn >= len(self.turns):
            return Reply("")
        steps = self.turns[self.turn]
        if self.step >= len(steps):
            self.turn += 1
            self.step = 0
            return Reply("")
        kind, *rest = steps[self.step]
        self.step += 1
        if kind == "say":
            self.turn += 1
            self.step = 0
            return Reply(rest[0])
        name, args = rest
        return Reply(tool_calls=[{"id": f"s{self.turn}_{self.step}", "name": name,
                                  "arguments": json.dumps(args, ensure_ascii=False)}], finish_reason="tool_calls")


class PlayModel(ScriptedModel):
    """ScriptedModel for interactive play: pauses instead of ending when the plan runs out."""

    def describe(self):
        return {"backend": "play"}

    def __call__(self, messages, tools):
        if self.turn >= len(self.turns):
            raise Paused()
        if self.step >= len(self.turns[self.turn]):
            raise Paused()
        return super().__call__(messages, tools)
