"""原生工具声明、参数 Schema 严格校验、输出裁剪与单窗混合批次防护。"""

from dataclasses import dataclass
from typing import Any, Callable, Literal, Mapping

from .contracts import Snapshot, ToolArgumentError, ToolCall, ToolInvocation
from .storage import canonical_json

ToolKind = Literal["read", "skill", "wireless"]


def _check_type(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return type(value) is int
    if expected == "number":
        return type(value) in (int, float)
    if expected == "boolean":
        return type(value) is bool
    if expected == "null":
        return value is None
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    return False


def validate_object_args(schema: dict[str, Any], raw: Mapping[str, Any]) -> dict[str, Any]:
    """按 JSON Schema 子集严格校验工具参数，拒绝未知字段和 bool 伪装 int。"""
    if not isinstance(raw, Mapping):
        raise ToolArgumentError("arguments must be a JSON object")
    props = schema.get("properties", {})
    required = schema.get("required", [])
    additional = schema.get("additionalProperties", False)
    if not additional:
        unknown = set(raw.keys()) - set(props.keys())
        if unknown:
            raise ToolArgumentError(f"unknown argument(s): {sorted(unknown)}")
    for req in required:
        if req not in raw:
            raise ToolArgumentError(f"missing required argument: {req}")

    parsed: dict[str, Any] = {}
    for key, val in raw.items():
        spec = props.get(key)
        if spec is None:
            parsed[key] = val
            continue
        expected_type = spec.get("type")
        if isinstance(expected_type, list):
            if not any(_check_type(val, t) for t in expected_type):
                raise ToolArgumentError(f"argument '{key}' failed type check")
        elif isinstance(expected_type, str):
            if not _check_type(val, expected_type):
                raise ToolArgumentError(f"argument '{key}' expected {expected_type}")
        if val is not None:
            if "enum" in spec and val not in spec["enum"]:
                raise ToolArgumentError(f"argument '{key}' not in allowed enum")
            if "minimum" in spec and val < spec["minimum"]:
                raise ToolArgumentError(f"argument '{key}' below minimum {spec['minimum']}")
            if "maximum" in spec and val > spec["maximum"]:
                raise ToolArgumentError(f"argument '{key}' above maximum {spec['maximum']}")
            if "minLength" in spec and len(val) < spec["minLength"]:
                raise ToolArgumentError(f"argument '{key}' shorter than {spec['minLength']}")
            if "maxLength" in spec and len(val) > spec["maxLength"]:
                raise ToolArgumentError(f"argument '{key}' longer than {spec['maxLength']}")
        parsed[key] = val
    return parsed


def bound_public_output(result: Any, max_bytes: int) -> dict[str, Any]:
    """保证工具公开返回为 JSON 对象且 UTF-8 字节数不超过 max_bytes。"""
    if not isinstance(result, dict):
        result = {"status": "ok", "value": result}
    out = dict(result)
    encoded = canonical_json(out).encode("utf-8")
    if len(encoded) <= max_bytes:
        return out

    # 优先对列表字段逐项裁剪
    for list_key in ("items", "candidates", "entries", "hits"):
        if isinstance(out.get(list_key), list):
            items = list(out[list_key])
            while (
                items
                and len(canonical_json({**out, list_key: items, "truncated": True}).encode("utf-8"))
                > max_bytes
            ):
                items.pop()
            out[list_key] = items
            out["truncated"] = True
            if len(canonical_json(out).encode("utf-8")) <= max_bytes:
                return out

    # 其次裁剪长文本字段
    if isinstance(out.get("skill"), dict) and isinstance(out["skill"].get("body"), str):
        skill = dict(out["skill"])
        body = skill["body"]
        while (
            body
            and len(
                canonical_json({**out, "skill": {**skill, "body": body}, "truncated": True}).encode(
                    "utf-8"
                )
            )
            > max_bytes
        ):
            body = body[: max(0, len(body) // 2)]
        out["skill"] = {**skill, "body": body}
        out["truncated"] = True
        if len(canonical_json(out).encode("utf-8")) <= max_bytes:
            return out

    return {"status": out.get("status", "ok"), "truncated": True, "reason": "output_exceeded_limit"}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    kind: ToolKind
    handler: Callable[..., dict[str, Any]]

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }

    def parse_args(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        return validate_object_args(self.input_schema, raw)


class ToolRegistry:
    """工具注册、按快照动态暴露与安全批次分发。"""

    def __init__(self):
        self._specs: dict[str, ToolSpec] = {}
        self._order: list[str] = []

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._specs:
            raise ValueError(f"duplicate tool name: {spec.name}")
        self._specs[spec.name] = spec
        self._order.append(spec.name)

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def is_window_action(self, name: str) -> bool:
        spec = self._specs.get(name)
        return spec is not None and spec.kind == "wireless"

    def definitions_for(self, snapshot: Snapshot) -> list[dict[str, Any]]:
        """按当前窗口授权返回 OpenAI tools 列表；未授权无线动作不暴露给模型。"""
        exposed: list[dict[str, Any]] = []
        for name in self._order:
            spec = self._specs[name]
            if spec.kind != "wireless" or name in snapshot.allowed:
                exposed.append(spec.to_openai_tool())
        return exposed

    def _validate_and_invoke(
        self,
        call: ToolCall,
        inv: ToolInvocation,
        *,
        max_tool_bytes: int,
    ) -> tuple[dict[str, Any], bool]:
        spec = self._specs.get(call.name)
        if spec is None or not inv.permits(spec.name, spec.kind):
            return {"status": "rejected", "reason": "tool_not_available"}, False
        try:
            args = spec.parse_args(call.arguments)
        except ToolArgumentError as exc:
            return {"status": "rejected", "reason": "invalid_arguments", "detail": str(exc)}, False

        is_read_like = spec.kind in ("read", "skill")
        try:
            result = spec.handler(inv, **args)
        except ToolArgumentError as exc:
            result = {
                "status": "rejected",
                "reason": "invalid_arguments",
                "detail": str(exc),
            }
        except ValueError as exc:
            result = {"status": "rejected", "reason": "tool_error", "detail": str(exc)}
        result = bound_public_output(result, max_tool_bytes)
        if is_read_like and inv.replay_reads is not None:
            recorded = inv.replay_reads.get(inv, call)
            if recorded != result:
                raise ValueError(f"recorded tool result differs from offline recomputation: {call.name}")
        return result, is_read_like

    def run_batch(
        self,
        calls: tuple[ToolCall, ...],
        invocation_factory: Callable[[int, ToolCall], ToolInvocation],
        *,
        max_tool_bytes: int = 4096,
        max_reads: int = 4,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """执行同一模型步工具批次。混合或多项无线动作全部拒绝且不触碰执行事务。"""
        domain_calls = [call for call in calls if self.is_window_action(call.name)]
        action_only = len(calls) == 1 and len(domain_calls) == 1
        too_many_reads = len(calls) - len(domain_calls) > max_reads
        messages: list[dict[str, Any]] = []
        read_records: dict[str, Any] = {}

        for idx, call in enumerate(calls):
            inv = invocation_factory(idx, call)
            if self.is_window_action(call.name) and not action_only:
                result: dict[str, Any] = {
                    "status": "rejected",
                    "reason": "submit_alone",
                    "tool": call.name,
                }
            elif too_many_reads:
                result = {"status": "rejected", "reason": "read_batch_limit", "tool": call.name}
            else:
                result, is_read = self._validate_and_invoke(
                    call, inv, max_tool_bytes=max_tool_bytes
                )
                if is_read:
                    read_records[call.id] = {
                        "name": call.name,
                        "arguments": dict(call.arguments),
                        "result": result,
                    }
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": canonical_json(result),
                }
            )
        return messages, read_records
