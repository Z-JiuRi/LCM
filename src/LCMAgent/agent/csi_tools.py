"""CSI 反馈模型管理的只读查询、Skill 加载与无线动作工具实现。"""

from typing import Any

from .contracts import Intent, ToolArgumentError, ToolInvocation
from .memory import MemoryScope, make_budget_tier
from .storage import serialize_receipt
from .tools import ToolRegistry, ToolSpec


def list_candidates(
    ctx: ToolInvocation,
    *,
    limit: int = 4,
    cursor: str | None = None,
) -> dict[str, Any]:
    """分页返回当前窗口快照内满足预算的候选短引用与模型卡先验。"""
    offset = 0
    if cursor is not None:
        try:
            offset = int(cursor)
        except ValueError as exc:
            raise ToolArgumentError("cursor must be a non-negative integer string") from exc
        if offset < 0:
            raise ToolArgumentError("cursor must be non-negative")
    cands = ctx.snapshot.candidates
    page = list(cands[offset : offset + limit])
    next_offset = offset + len(page)
    next_cursor = str(next_offset) if next_offset < len(cands) else None
    return {
        "status": "ok",
        "window_id": ctx.snapshot.key.window_id,
        "revision": ctx.snapshot.key.revision,
        "active": dict(ctx.snapshot.active_card),
        "items": page,
        "next_cursor": next_cursor,
        "total": len(cands),
    }


def read_evidence(
    ctx: ToolInvocation,
    *,
    region: str | None = None,
    purpose: str | None = None,
    evidence_id: str | None = None,
    after_window: int = 0,
    limit: int = 10,
) -> dict[str, Any]:
    """按结构化键分页读取本线程已结算的公开观测与部署结果。"""
    rows = ctx.store.query_thread_evidence(
        ctx.thread_id,
        region=region,
        purpose=purpose,
        evidence_id=evidence_id,
        after_window=after_window,
        limit=limit,
    )
    return {
        "status": "ok",
        "items": rows,
        "count": len(rows),
    }


def search_memory(
    ctx: ToolInvocation,
    *,
    candidate_version: str | None = None,
    outcome: str | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    """按当前窗口强作用域检索冻结只读跨任务记忆快照。"""
    if ctx.memory_snapshot is None:
        return {"status": "ok", "snapshot_id": None, "items": [], "count": 0}
    snap = ctx.snapshot
    scope = MemoryScope(
        namespace=ctx.memory_snapshot.namespace,
        frequency_grid_sha256=ctx.frequency_grid_sha256,
        measurement_protocol_sha256=ctx.measurement_protocol_sha256,
        active_version=snap.active_version,
        admissible_versions=frozenset(c["version"] for c in snap.candidates),
        budget_tier=make_budget_tier(snap.cap_bits, snap.pair_cap_bits),
        as_of=(ctx.store.read_meta() or {}).get("memory_as_of"),
    )
    hits = ctx.memory_snapshot.search(
        scope,
        candidate_version=candidate_version,
        outcome=outcome,
        limit=limit,
    )
    return {
        "status": "ok",
        "snapshot_id": ctx.memory_snapshot.snapshot_id,
        "items": hits,
        "count": len(hits),
    }


def load_skill(ctx: ToolInvocation, *, name: str) -> dict[str, Any]:
    """核验哈希并加载指定规程正文；新规程自下一次模型调用生效。"""
    if ctx.skills is None:
        return {"status": "rejected", "reason": "no_skills_available"}
    loaded = ctx.skills.load(name, max_tokens=ctx.max_skill_tokens)
    ctx.store.save_pending_skill(ctx.thread_id, loaded)
    return {
        "status": "ok",
        "skill": loaded,
        "applies_next_step": True,
    }


def request_monitor(ctx: ToolInvocation) -> dict[str, Any]:
    """申请本窗执行在役单波束导频质量监测，锁定后让出本窗等待结算唤醒。"""
    intent = Intent(key=ctx.snapshot.key, action="request_monitor", arguments={})
    receipt = ctx.store.submit(ctx.operation_id, intent, ctx.clock, call_key=ctx.call_key)
    return serialize_receipt(receipt)


def request_probe(ctx: ToolInvocation, *, candidate_ref: str) -> dict[str, Any]:
    """以本窗短候选引用申请成对试探，仅在当前窗口快照内解析版本并提交执行器校验。"""
    card = ctx.lookup_snapshot_candidate(candidate_ref)
    if card is None:
        return {
            "status": "rejected",
            "reason": "unknown_candidate_ref",
            "candidate_ref": candidate_ref,
        }
    intent = Intent(
        key=ctx.snapshot.key,
        action="request_probe",
        arguments={"candidate_version": card["version"]},
    )
    receipt = ctx.store.submit(ctx.operation_id, intent, ctx.clock, call_key=ctx.call_key)
    return serialize_receipt(receipt)


def hold(ctx: ToolInvocation, *, reason: str = "policy_hold") -> dict[str, Any]:
    """主动保持当前在役编解码器，无额外监测或配对导频开销。"""
    intent = Intent(key=ctx.snapshot.key, action="hold", arguments={"reason": reason})
    receipt = ctx.store.submit(ctx.operation_id, intent, ctx.clock, call_key=ctx.call_key)
    return serialize_receipt(receipt)


def build_csi_tool_registry() -> ToolRegistry:
    """构建标准 CSI 生命周期管理工具集（4 读/规程 + 3 无线动作）。"""
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="list_candidates",
            description=(
                "List admissible candidate CSI codec cards for the current window with short "
                "refs (e.g. c1), payload limits, and validation NMSE priors."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                    "cursor": {"type": ["string", "null"], "maxLength": 16},
                },
                "additionalProperties": False,
            },
            kind="read",
            handler=list_candidates,
        )
    )
    registry.register(
        ToolSpec(
            name="read_evidence",
            description=(
                "Read settled public observations and deployment outcomes from the current "
                "thread ledger."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "region": {"type": ["string", "null"], "maxLength": 64},
                    "purpose": {
                        "type": ["string", "null"],
                        "enum": ["service", "validate", "postcheck", None],
                    },
                    "evidence_id": {"type": ["string", "null"], "maxLength": 64},
                    "after_window": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
                "additionalProperties": False,
            },
            kind="read",
            handler=read_evidence,
        )
    )
    registry.register(
        ToolSpec(
            name="search_memory",
            description=(
                "Query the frozen cross-task memory snapshot for scope-matched prior outcomes."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "candidate_version": {"type": ["string", "null"], "maxLength": 128},
                    "outcome": {
                        "type": ["string", "null"],
                        "enum": ["confirmed", "rejected", "rolled_back", "inconclusive", None],
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "additionalProperties": False,
            },
            kind="read",
            handler=search_memory,
        )
    )
    registry.register(
        ToolSpec(
            name="load_skill",
            description=(
                "Load a registered task skill body by name; it becomes active on the next "
                "model call."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 64},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
            kind="skill",
            handler=load_skill,
        )
    )
    registry.register(
        ToolSpec(
            name="request_monitor",
            description=(
                "Request active link-quality pilot monitoring for this window (must be submitted "
                "alone). Wakes the agent after measurement settles."
            ),
            input_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            kind="wireless",
            handler=request_monitor,
        )
    )
    registry.register(
        ToolSpec(
            name="request_probe",
            description=(
                "Request a paired shadow probe against a candidate from the current window "
                "snapshot (must be submitted alone)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "candidate_ref": {"type": "string", "minLength": 1, "maxLength": 128},
                },
                "required": ["candidate_ref"],
                "additionalProperties": False,
            },
            kind="wireless",
            handler=request_probe,
        )
    )
    registry.register(
        ToolSpec(
            name="hold",
            description=(
                "Keep the currently active CSI codec for this window with no extra pilots "
                "(must be submitted alone)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "minLength": 1, "maxLength": 64},
                },
                "additionalProperties": False,
            },
            kind="wireless",
            handler=hold,
        )
    )
    return registry
