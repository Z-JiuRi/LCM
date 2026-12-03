"""原生 tool_calls 模型适配器与按题隔离的 HTTP/HTTPS 传输客户端。"""

import http.client
import json
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from ..policies.llm import Config as LegacyLLMConfig
from .contracts import ModelReply, ToolCall
from .storage import canonical_json, canonical_sha256

VALID_TOKEN_FIELDS = frozenset({"max_tokens", "max_completion_tokens"})
MAX_RESPONSE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class AgentEndpointConfig:
    endpoint: str
    model: str
    key: str = field(repr=False)
    timeout: float = 60.0
    temperature: float | None = None
    token_field: str = "max_tokens"

    def __post_init__(self):
        if self.token_field not in VALID_TOKEN_FIELDS:
            raise ValueError(f"unsupported output limit field: {self.token_field}")

    def identity(self) -> dict[str, Any]:
        return dict(model=self.model, endpoint_sha256=canonical_sha256(self.endpoint),
                    temperature=self.temperature, timeout=self.timeout, token_field=self.token_field)

    @classmethod
    def read(cls, path: Path) -> "AgentEndpointConfig":
        base_cfg = LegacyLLMConfig.read(Path(path))
        token_field = "max_tokens"
        for raw in Path(path).read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            name, sep, value = line.partition("=")
            if sep and name.strip() == "token_field":
                val = value.strip()
                if val[:1] in ("'", '"') and len(val) >= 2 and val[-1] == val[0]:
                    val = val[1:-1]
                token_field = val
        return cls(
            endpoint=base_cfg.endpoint,
            model=base_cfg.model,
            key=base_cfg.key,
            timeout=base_cfg.timeout,
            temperature=base_cfg.temperature,
            token_field=token_field,
        )


def build_request(
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    max_output_tokens: int,
    token_field: str = "max_tokens",
    temperature: float | None = None,
) -> dict[str, Any]:
    if token_field not in VALID_TOKEN_FIELDS:
        raise ValueError("unsupported output limit field")
    if type(max_output_tokens) is not int or max_output_tokens <= 0:
        raise ValueError("max_output_tokens must be a positive integer")
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "tools": tools,
        "tool_choice": "auto",
        token_field: max_output_tokens,
    }
    if temperature is not None:
        body["temperature"] = temperature
    return body


def _parse_json_object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        parsed = json.loads(raw) if raw.strip() else {}
        if not isinstance(parsed, dict):
            raise ValueError("tool call arguments must decode to a JSON object")
        return parsed
    raise ValueError("tool call arguments must be a JSON object string or dict")


def parse_tool_reply(
    raw_response: dict[str, Any],
    *,
    api_key: str = "",
    latency_ms: int = 0,
) -> ModelReply:
    """解析 OpenAI 兼容原生 tool_calls 响应并校验调用 ID 唯一性。"""
    if not isinstance(raw_response, dict):
        raise ValueError("response body must be a JSON object")
    choices = raw_response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("missing choices in model response")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise ValueError("invalid choice entry")
    if choice.get("finish_reason") not in (None, "stop", "tool_calls"):
        raise ValueError(f"incomplete finish_reason: {choice.get('finish_reason')}")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise ValueError("missing assistant message")

    raw_calls = message.get("tool_calls") or []
    if not isinstance(raw_calls, list):
        raise ValueError("tool_calls must be a list")
    calls: list[ToolCall] = []
    seen_ids: set[str] = set()
    for part in raw_calls:
        if not isinstance(part, dict):
            raise ValueError("invalid tool_call entry")
        call_id = part.get("id")
        fn = part.get("function")
        if not isinstance(call_id, str) or not call_id.strip():
            raise ValueError("tool_call missing valid id")
        if call_id in seen_ids:
            raise ValueError(f"duplicate tool_call id: {call_id}")
        seen_ids.add(call_id)
        if not isinstance(fn, dict) or not isinstance(fn.get("name"), str) or not fn["name"]:
            raise ValueError("tool_call missing function name")
        args = _parse_json_object(fn.get("arguments", "{}"))
        calls.append(ToolCall(id=call_id, name=fn["name"], arguments=args))

    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise ValueError("assistant content must be string or null")

    normalized_message: dict[str, Any] = {"role": "assistant", "content": content}
    if calls:
        normalized_message["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": canonical_json(tc.arguments)},
            }
            for tc in calls
        ]

    usage: dict[str, int] = {}
    raw_usage = raw_response.get("usage")
    if isinstance(raw_usage, dict):
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            val = raw_usage.get(key)
            if type(val) is int and val >= 0:
                usage[key] = val

    served = raw_response.get("model")
    if not (
        isinstance(served, str) and len(served) <= 200 and (not api_key or api_key not in served)
    ):
        served = None

    return ModelReply(
        status="ok",
        assistant_message=normalized_message,
        calls=tuple(calls),
        usage=usage,
        latency_ms=int(latency_ms),
        served_model=served,
    )


class NativeClient:
    """按 case 独立持有的原生 tool_calls 传输客户端；超时主动断开连接并拦截迟到结果。"""

    def __init__(
        self,
        config: AgentEndpointConfig,
        *,
        case_id: str,
        transport: Callable[[dict[str, Any], float, threading.Event], dict[str, Any]] | None = None,
    ):
        self.config = config
        self.case_id = case_id
        self._transport = transport
        self._lock = threading.Lock()
        self._busy = False
        self._closed = False
        self._generation = 0
        self._active_conn: http.client.HTTPConnection | None = None
        self.late_replies_dropped = 0
        self.calls_issued = 0

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._generation += 1
            conn = self._active_conn
            self._active_conn = None
        self._abort_connection(conn)

    @staticmethod
    def _abort_connection(conn):
        if conn is None:
            return
        sock = conn.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        try:
            conn.close()
        except OSError:
            pass

    def _http_post(self, body: dict[str, Any], timeout_s: float, generation: int) -> dict[str, Any]:
        parts = urlsplit(self.config.endpoint)
        host = parts.hostname
        if not host:
            raise ValueError("invalid endpoint host")
        path = parts.path or "/"
        if parts.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host,
                parts.port or 443,
                timeout=timeout_s,
                context=ssl.create_default_context(),
            )
        elif parts.scheme == "http":
            conn = http.client.HTTPConnection(host, parts.port or 80, timeout=timeout_s)
        else:
            raise ValueError(f"unsupported scheme: {parts.scheme}")
        conn.auto_open = 0
        with self._lock:
            if self._generation != generation:
                raise TimeoutError("call cancelled")
            self._active_conn = conn
        try:
            payload = canonical_json(body).encode("utf-8")
            headers = {
                "Authorization": "Bearer " + self.config.key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            conn.connect()
            with self._lock:
                if self._generation != generation:
                    raise TimeoutError("call cancelled")
            conn.request("POST", path, body=payload, headers=headers)
            resp = conn.getresponse()
            if 300 <= resp.status < 400:
                raise http.client.HTTPException(f"unexpected redirect {resp.status}")
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("response too large")
            if resp.status in (408, 504):
                raise TimeoutError(f"HTTP {resp.status}")
            if resp.status >= 400:
                raise http.client.HTTPException(f"HTTP {resp.status}")
            return json.loads(raw.decode("utf-8"))
        finally:
            with self._lock:
                if self._active_conn is conn:
                    self._active_conn = None
            try:
                conn.close()
            except OSError:
                pass

    def generate(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        timeout_ms: int,
        max_output_tokens: int,
    ) -> ModelReply:
        if timeout_ms <= 0:
            return ModelReply(status="call_timeout", error_detail="no remaining timeout budget")

        with self._lock:
            if self._closed:
                return ModelReply(status="policy_error", error_detail="transport is closed")
            if self._busy:
                return ModelReply(
                    status="transport_busy_timeout",
                    error_detail=f"case {self.case_id} transport still busy from abandoned call",
                )
            self._busy = True
            self._generation += 1
            my_gen = self._generation
            self.calls_issued += 1

        body = build_request(
            self.config.model,
            messages,
            tools,
            max_output_tokens=max_output_tokens,
            token_field=self.config.token_field,
            temperature=self.config.temperature,
        )
        timeout_s = min(float(self.config.timeout), max(0.001, timeout_ms / 1000.0))
        start = time.monotonic()
        done = threading.Event()
        cancel = threading.Event()
        holder: dict[str, Any] = {}

        def _worker() -> None:
            try:
                if self._transport is not None:
                    raw = self._transport(body, timeout_s, cancel)
                else:
                    raw = self._http_post(body, timeout_s, my_gen)
                elapsed = round((time.monotonic() - start) * 1000)
                reply = parse_tool_reply(raw, api_key=self.config.key, latency_ms=elapsed)
                with self._lock:
                    if cancel.is_set() or self._generation != my_gen:
                        self.late_replies_dropped += 1
                    else:
                        holder["reply"] = reply
            except (TimeoutError, socket.timeout):
                elapsed = round((time.monotonic() - start) * 1000)
                with self._lock:
                    if not cancel.is_set() and self._generation == my_gen:
                        holder["reply"] = ModelReply(
                            status="call_timeout",
                            latency_ms=elapsed,
                            error_detail="socket timeout",
                        )
            except (
                ValueError,
                KeyError,
                IndexError,
                TypeError,
                UnicodeError,
                RecursionError,
            ):
                elapsed = round((time.monotonic() - start) * 1000)
                with self._lock:
                    if not cancel.is_set() and self._generation == my_gen:
                        holder["reply"] = ModelReply(
                            status="invalid_proposal",
                            latency_ms=elapsed,
                            error_detail="invalid model reply",
                        )
            except (OSError, http.client.HTTPException):
                elapsed = round((time.monotonic() - start) * 1000)
                with self._lock:
                    if not cancel.is_set() and self._generation == my_gen:
                        holder["reply"] = ModelReply(
                            status="policy_error",
                            latency_ms=elapsed,
                            error_detail="HTTP transport error",
                        )
            finally:
                with self._lock:
                    self._busy = False
                    done.set()

        thread = threading.Thread(target=_worker, daemon=True, name=f"lcm-client-{self.case_id}")
        thread.start()
        finished = done.wait(timeout=timeout_s)
        if not finished:
            cancel.set()
            conn = None
            with self._lock:
                if self._generation == my_gen:
                    self._generation += 1
                    conn = self._active_conn
                    self._active_conn = None
            self._abort_connection(conn)
            elapsed = round((time.monotonic() - start) * 1000)
            return ModelReply(
                status="call_timeout",
                latency_ms=elapsed,
                error_detail="deadline exceeded before response",
            )

        return holder.get(
            "reply",
            ModelReply(
                status="policy_error",
                latency_ms=round((time.monotonic() - start) * 1000),
                error_detail="empty worker result",
            ),
        )
