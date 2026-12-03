"""同工具确定性对照适配器：仅读取与 LLM 相同的公开消息与工具集合，输出原生 tool_calls。"""

import json
from dataclasses import dataclass
from typing import Any

from ..agent.contracts import ModelReply, ToolCall
from ..agent.storage import canonical_json


@dataclass(frozen=True)
class RuleThresholds:
    nmse_gap_db: float = 0.5
    monitor_quality_floor: float | None = None
    monitor_before_probe: bool = False
    monitor_when_no_probe: bool = False


def _single_call(window_id: int, step_seq: int, name: str, arguments: dict[str, Any]) -> ModelReply:
    call_id = f"rule_w{window_id}_s{step_seq}_{name}"
    call = ToolCall(id=call_id, name=name, arguments=dict(arguments))
    msg = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": canonical_json(arguments)},
            }
        ],
    }
    return ModelReply(
        status="ok",
        assistant_message=msg,
        calls=(call,),
        usage={},
        latency_ms=0,
        served_model="rule-agent",
    )


def _extract_public_view(messages: list[dict[str, Any]]) -> dict[str, Any]:
    snapshot: dict[str, Any] = {}
    candidates_page: list[dict[str, Any]] | None = None
    tool_steps = 0

    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if role == "user" and isinstance(content, str):
            try:
                parsed = json.loads(content)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and parsed.get("kind") == "decision_snapshot":
                snapshot = parsed
        elif role == "assistant" and msg.get("tool_calls"):
            tool_steps += 1
        elif role == "tool" and isinstance(content, str):
            try:
                parsed = json.loads(content)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and "items" in parsed and "active" in parsed:
                candidates_page = list(parsed["items"])

    return {
        "snapshot": snapshot,
        "candidates": candidates_page,
        "step_seq": tool_steps + 1,
    }


class RuleSensingModelAdapter:
    """使用完全相同的原生工具接口与公开消息的确定性对照模型客户端。"""

    def __init__(self, thresholds: RuleThresholds = RuleThresholds()):
        self.thresholds = thresholds

    def generate(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        timeout_ms: int,
        max_output_tokens: int,
    ) -> ModelReply:
        view = _extract_public_view(messages)
        snap = view["snapshot"]
        window_id = int(snap.get("window_id", 0))
        step_seq = int(view["step_seq"])
        exposed = {t["function"]["name"] for t in tools if isinstance(t, dict) and "function" in t}

        candidate_count = int(snap.get("candidate_count", 0))
        candidates = view["candidates"]
        if candidates is None and candidate_count > 0 and "list_candidates" in exposed:
            return _single_call(window_id, step_seq, "list_candidates", {"limit": 20})

        projection = snap.get("projection") or {}
        latest_monitor = projection.get("latest_monitor")
        latest_pair = projection.get("latest_pair")
        wake_reasons = set(snap.get("wake_reasons") or ())
        attempt = int(snap.get("attempt", 1))
        active_nmse = float((snap.get("active") or {}).get("val_nmse_db", 0.0))

        # 若配置了在役监测策略且本区域尚未监测，先申请单波束在役监测
        if (
            "request_monitor" in exposed
            and latest_monitor is None
            and "monitor_ready" not in wake_reasons
        ):
            if self.thresholds.monitor_before_probe:
                return _single_call(window_id, step_seq, "request_monitor", {})
            if self.thresholds.monitor_when_no_probe and "request_probe" not in exposed:
                return _single_call(window_id, step_seq, "request_monitor", {})

        if "request_probe" in exposed and candidates:
            best = candidates[0]
            if (
                latest_monitor is not None
                and self.thresholds.monitor_quality_floor is not None
                and float(latest_monitor["service_quality"])
                >= self.thresholds.monitor_quality_floor
            ):
                return _single_call(window_id, step_seq, "hold", {"reason": "rule_quality_ok"})

            if attempt == 1:
                if active_nmse - float(best["val_nmse_db"]) > self.thresholds.nmse_gap_db:
                    return _single_call(
                        window_id, step_seq, "request_probe", {"candidate_ref": best["ref"]}
                    )
            else:
                if latest_pair is not None and latest_pair.get("initial_status") == "inconclusive":
                    return _single_call(
                        window_id, step_seq, "request_probe", {"candidate_ref": best["ref"]}
                    )

        return _single_call(window_id, step_seq, "hold", {"reason": "rule_keep"})
