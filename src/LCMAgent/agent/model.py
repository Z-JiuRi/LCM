"""原生工具调用、规则对照和确定性模型回复回放。"""

import json
from queue import Empty, Queue
from threading import Thread
import time
from urllib.request import Request, build_opener

from ..policies.llm import NoRedirect, canonical


def success(calls, usage=None, elapsed_ms=0):
    return dict(status="ok", calls=calls, elapsed_ms=elapsed_ms, usage=usage or {})


def failure(status, elapsed_ms):
    return dict(status=status, calls=[], elapsed_ms=elapsed_ms, usage={})


def parse_reply(result):
    choice = result["choices"][0]
    if choice["finish_reason"] not in ("stop", "tool_calls"):
        raise ValueError("模型输出未完成")
    raw_calls = choice["message"].get("tool_calls")
    if raw_calls is None:
        raw_calls = []
    if not isinstance(raw_calls, list) or len(raw_calls) > 8:
        raise ValueError("无效调用数组")
    calls, ids = [], set()
    for item in raw_calls:
        ident = item["id"]
        func = item["function"]
        if (
            item["type"] != "function" or not isinstance(ident, str)
            or not ident or len(ident) > 160 or ident in ids
            or not isinstance(func["name"], str)
        ):
            raise ValueError("无效工具调用")
        ids.add(ident)
        try:
            args = json.loads(func["arguments"])
            canonical(args)  # 排除 JSON 解码器接受的 NaN/Infinity。
        except (TypeError, ValueError, RecursionError):
            args = None  # 注册表对该调用返回结构化的无效参数结果。
        calls.append(dict(id=ident, name=func["name"], arguments=args))
    usage = result.get("usage") or {}
    counts = {
        key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        if type(usage.get(key)) is int and usage[key] >= 0
    }
    return calls, counts


class NativeClient:
    def __init__(self, config, token_field="max_tokens"):
        if token_field not in ("max_tokens", "max_completion_tokens"):
            raise ValueError("不支持的输出配额字段")
        self.config = config
        self.token_field = token_field
        self.worker = None

    @property
    def identity(self):
        return dict(model=self.config.model, temperature=self.config.temperature,
                    request_timeout=self.config.timeout, token_field=self.token_field)

    def complete(self, request, window, step):
        if self.worker is not None and self.worker.is_alive():
            return failure("transport_busy", 0)
        limit = min(self.config.timeout, request["remaining_ms"] / 1000)
        queue = Queue(1)
        messages = [
            {key: val for key, val in m.items() if m["role"] != "tool" or key != "name"}
            for m in request["messages"]
        ]
        body = dict(model=self.config.model, messages=messages,
                    tools=request["tools"], tool_choice="auto")
        body[self.token_field] = request["output_tokens"]
        if self.config.temperature is not None:
            body["temperature"] = self.config.temperature

        def fetch():
            call = Request(
                self.config.endpoint, data=canonical(body).encode("utf-8"),
                headers={"Authorization": "Bearer " + self.config.key,
                         "Content-Type": "application/json"},
            )
            try:
                with build_opener(NoRedirect()).open(call, timeout=limit) as response:
                    raw = response.read((1 << 20) + 1)
                if len(raw) > (1 << 20):
                    raise ValueError("回复过长")
                queue.put(("ok", parse_reply(json.loads(raw))))
            except TimeoutError:
                queue.put(("model_timeout", None))
            except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
                queue.put(("model_error", None))

        start = time.monotonic()
        self.worker = Thread(target=fetch, daemon=True)
        self.worker.start()
        try:
            status, value = queue.get(timeout=max(0, limit - (time.monotonic() - start)))
        except Empty:
            status, value = "model_timeout", None
        elapsed = round(1000 * (time.monotonic() - start))
        if elapsed >= request["remaining_ms"]:
            return failure("model_timeout", elapsed)
        return success(*value, elapsed_ms=elapsed) if status == "ok" else failure(status, elapsed)


class RuleClient:
    identity = {"model": "rule-agent"}

    def complete(self, request, window, step):
        state = json.loads(request["messages"][1]["content"])
        snapshot = state["snapshot"]
        history = state["recent"]
        permitted = snapshot["allowed"]
        observations = [item for item in history if item["region"] == snapshot["region"]]
        latest = observations[-1] if observations else {}
        if "request_monitor" in permitted and latest.get("service_quality") is None:
            name, args = "request_monitor", {}
        elif "request_probe" in permitted:
            listing = next((m for m in reversed(request["messages"][2:])
                            if m["role"] == "tool" and m.get("name") == "list_candidates"), None)
            if listing is None:
                name, args = "list_candidates", {}
            else:
                items = json.loads(listing["content"])["candidates"]
                name, args = (("request_probe", {"candidate": items[0]["ref"]})
                              if items else ("hold", {}))
        else:
            name, args = "hold", {}
        return success([dict(id=f"rule-{window}-{step}", name=name, arguments=args)])


class RecordedClient:
    def __init__(self, identity, records):
        self.identity = identity
        self.records = {(r["window"], r["step"]): r for r in records}
        if len(self.records) != len(records):
            raise ValueError("录制中有重复窗口子步")

    def complete(self, request, window, step):
        record = self.records.get((window, step))
        if record is None or record["request"] != request or record["reply"] is None:
            raise ValueError("Agent 在线请求与录制不同")
        return record["reply"]
