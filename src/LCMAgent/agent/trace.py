"""准入时钟、协议指纹以及离线零密钥复算的 TraceModel / TraceToolReads。"""

import time
from dataclasses import asdict
from typing import Any

from .contracts import ModelReply, ToolCall, ToolInvocation
from .storage import canonical_sha256, deserialize_model_reply, serialize_model_reply


def frequency_grid_digest(grid) -> str:
    return canonical_sha256([float(x) for x in grid])


def measurement_protocol_digest(
    rules,
    *,
    input_noise: float = 0.01,
    pilot_noise: float = 0.1,
    nt: int = 32,
    nc: int = 64,
) -> str:
    return canonical_sha256(
        {
            "rules": asdict(rules),
            "input_noise": float(input_noise),
            "pilot_noise": float(pilot_noise),
            "nt": int(nt),
            "nc": int(nc),
            "monitor_tones_step": 8,
            "monitor_symbols": 4,
            "probe_tones_step": 8,
            "probe_symbols": 4,
        }
    )


class LiveClock:
    """在线准入时钟：记录每窗起始墙钟及每次提交时的已耗毫秒，供离线复算复用。"""

    def __init__(self, *, now_fn=time.monotonic):
        self._now = now_fn
        self._starts: dict[tuple[str, int], float] = {}
        self.recorded: dict[tuple[str, int, int, str], int] = {}

    def window_started(self, thread_id: str, window_id: int, *, opened_at: float) -> None:
        key = (thread_id, window_id)
        if key not in self._starts:
            self._starts[key] = self._now() - max(0, time.time() - opened_at)

    def remaining_ms(self, thread_id: str, window_id: int, deadline_ms: int, *, step: int) -> int:
        start = self._starts.get((thread_id, window_id))
        if start is None:
            return int(deadline_ms)
        elapsed = int(round((self._now() - start) * 1000))
        return max(0, int(deadline_ms) - elapsed)

    def recorded_admission_time(self, call_key: tuple[str, int, int, str]) -> int:
        thread_id, window_id, _, _ = call_key
        start = self._starts.get((thread_id, window_id))
        elapsed = 0 if start is None else max(0, int(round((self._now() - start) * 1000)))
        self.recorded[call_key] = elapsed
        return elapsed


class TraceClock:
    """离线复算时钟：按在线录制的 admission_ms 判定准入，不让离线 CPU 速度改变结果。"""

    def __init__(self, recorded_by_step: dict[tuple[int, int], int] | None = None, *, cutoff_steps=()):
        self._recorded = dict(recorded_by_step or {})
        self._cutoff_steps = frozenset(cutoff_steps)

    def window_started(self, thread_id: str, window_id: int, *, opened_at: float) -> None:
        return None

    def remaining_ms(self, thread_id: str, window_id: int, deadline_ms: int, *, step: int) -> int:
        return 0 if (window_id, step) in self._cutoff_steps else int(deadline_ms)

    def recorded_admission_time(self, call_key: tuple[str, int, int, str]) -> int:
        _, window_id, step, _ = call_key
        return int(self._recorded.get((window_id, step), 0))


class TraceReader:
    """严格顺序消费单题录制步与读工具输出，核对请求 SHA-256 与全量消费。"""

    def __init__(self, steps: list[dict[str, Any]], *, token_field: str = "max_tokens"):
        self._steps = list(steps)
        self.token_field = token_field
        self._index = 0
        self._consumed_steps: set[tuple[int, int]] = set()
        self._reads_by_key: dict[tuple[int, int, str], dict[str, Any]] = {}
        self._consumed_reads: set[tuple[int, int, str]] = set()
        self.admission_times: dict[tuple[int, int], int] = {}
        step_keys = set()
        for rec in self._steps:
            w_id = int(rec["window_id"])
            st = int(rec["step"])
            if (w_id, st) in step_keys:
                raise ValueError("duplicate agent trace step")
            step_keys.add((w_id, st))
            if rec.get("admission_ms") is not None:
                self.admission_times[(w_id, st)] = int(rec["admission_ms"])
            for call_id, read_rec in (rec.get("tool_reads") or {}).items():
                self._reads_by_key[(w_id, st, str(call_id))] = dict(read_rec)

    def next_model_step(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_output_tokens: int,
    ) -> ModelReply:
        if self._index >= len(self._steps):
            raise ValueError("agent trace exhausted before expected model step")
        record = self._steps[self._index]
        self._index += 1
        self._consumed_steps.add((record["window_id"], record["step"]))
        actual_sha = canonical_sha256(
            {
                "messages": messages,
                "tools": tools,
                "max_output_tokens": int(max_output_tokens),
                "token_field": self.token_field,
            }
        )
        if record.get("request_sha256") != actual_sha:
            raise ValueError(
                f"agent trace request digest mismatch at window {record.get('window_id')} "
                f"step {record.get('step')}"
            )
        reply_data = record.get("reply")
        if not isinstance(reply_data, dict):
            raise ValueError("agent trace step missing serialized reply")
        return deserialize_model_reply(reply_data)

    def consume_saved(self, steps) -> None:
        """进程恢复后核对已经持久化的回复与工具输出，再推进录制游标。"""
        for step in steps:
            if step.reply is None:
                continue
            key = (step.window_id, step.step)
            if key in self._consumed_steps:
                continue
            expected = self._steps[self._index] if self._index < len(self._steps) else {}
            recorded = export_step_records([step])[0]
            fields = recorded.keys() if step.completed else (
                "window_id", "step", "revision", "request_sha256", "reply",
            )
            if any(recorded[k] != expected.get(k) for k in fields):
                raise ValueError("saved Agent step differs from its replay trace")
            self._index += 1
            self._consumed_steps.add(key)
            if step.completed:
                self._consumed_reads.update((*key, cid) for cid in (step.tool_reads or {}))

    def read_result(
        self,
        window_id: int,
        step: int,
        call_id: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        key = (int(window_id), int(step), str(call_id))
        record = self._reads_by_key.get(key)
        if record is None:
            raise ValueError(f"missing recorded tool read for {key}")
        if record.get("name") != tool_name or record.get("arguments") != dict(arguments):
            raise ValueError(f"recorded tool read arguments mismatch for {key}")
        self._consumed_reads.add(key)
        return dict(record["result"])

    def verify_fully_consumed(self) -> None:
        if self._index != len(self._steps):
            raise ValueError(f"unused agent trace model steps ({self._index}/{len(self._steps)})")
        if len(self._consumed_reads) != len(self._reads_by_key):
            raise ValueError(
                f"unused agent trace read records "
                f"({len(self._consumed_reads)}/{len(self._reads_by_key)})"
            )


class TraceModel:
    """从冻结录制回灌原生 tool_calls 的离线 ModelClient。"""

    def __init__(self, reader: TraceReader):
        self.reader = reader

    def generate(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        timeout_ms: int,
        max_output_tokens: int,
    ) -> ModelReply:
        return self.reader.next_model_step(messages, tools, max_output_tokens=max_output_tokens)


class TraceToolReads:
    """给离线重算的只读工具提供一份待核对的录制结果。"""

    def __init__(self, reader: TraceReader):
        self.reader = reader

    def get(self, inv: ToolInvocation, call: ToolCall) -> dict[str, Any]:
        return self.reader.read_result(
            inv.snapshot.key.window_id,
            inv.step,
            call.id,
            call.name,
            call.arguments,
        )


def export_step_records(steps, *, include_request: bool = False) -> list[dict[str, Any]]:
    """将 RuntimeStore.all_model_steps 导出为可审计的公开轨迹列表。"""
    exported: list[dict[str, Any]] = []
    for rec in steps:
        reply_dict = serialize_model_reply(rec.reply) if rec.reply is not None else None
        item: dict[str, Any] = {
            "window_id": rec.window_id,
            "step": rec.step,
            "revision": rec.revision,
            "kind": rec.request.get("model_kind", "provider"),
            "request_sha256": rec.request_sha256,
            "token_estimate": rec.request.get("token_estimate"),
            "context_refs": list(rec.context_refs),
            "admission_ms": rec.admission_ms,
            "status": reply_dict["status"] if reply_dict else "incomplete",
            "tool_count": len(reply_dict["calls"]) if reply_dict else 0,
            "usage": reply_dict["usage"] if reply_dict else {},
            "latency_ms": reply_dict["latency_ms"] if reply_dict else 0,
            "served_model": reply_dict.get("served_model") if reply_dict else None,
            "reply": reply_dict,
            "tool_reads": rec.tool_reads or {},
            "tool_results": rec.tool_results,
        }
        if include_request:
            item["request"] = rec.request
        exported.append(item)
    return exported
