"""每次调用前的上下文预算校验、确定性历史压缩与协议顺序装配。"""

from dataclasses import dataclass
from typing import Any

from .contracts import BudgetConfig, ContextBudgetExceeded, Snapshot
from .skills import estimate_text_tokens_v1
from .storage import StepRecord, ThreadState, canonical_json

SYSTEM_INSTRUCTIONS = (
    "You manage CSI feedback encoder/decoder models within strict air-interface budgets. "
    "Use read tools (list_candidates, read_evidence, search_memory, load_skill) to inspect "
    "admissible candidates and settled evidence before acting. "
    "Wireless action tools (request_monitor, request_probe, hold) must each be submitted alone "
    "in a single-tool-call turn. Missing measurements are unknown; distinguish reject, "
    "inconclusive, rolled_back, and ack_expired outcomes."
)


def estimate_tokens_v1(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
    """确定性上下文 token 估算（含协议消息与全部工具 schema）。"""
    total = 0
    for msg in messages:
        total += 4 + estimate_text_tokens_v1(canonical_json(msg))
    for tool in tools:
        total += 8 + estimate_text_tokens_v1(canonical_json(tool))
    return total


@dataclass(frozen=True)
class BuiltContext:
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    token_estimate: int
    summary: dict[str, Any]
    summary_rebuilt: bool
    context_refs: tuple[str, ...]


def compact_history(
    evidence_rows: list[dict[str, Any]],
    *,
    through_window: int,
    invalidation_seq: int,
    skill_digest: str | None,
    max_entries: int = 16,
) -> dict[str, Any]:
    """把已结算线程证据确定性折叠为结构化摘要，明确保留拒绝/未决/回退/缺ACK区别。"""
    entries: list[dict[str, Any]] = []
    counts = {
        "confirmed": 0,
        "rejected": 0,
        "inconclusive": 0,
        "rolled_back": 0,
        "ack_expired": 0,
        "monitored": 0,
    }
    for row in evidence_rows:
        init_status = row.get("initial_status")
        final_status = row.get("final_status")
        purpose = row.get("purpose")
        if final_status == "confirmed":
            counts["confirmed"] += 1
        elif final_status == "rolled_back":
            counts["rolled_back"] += 1
        elif final_status == "ack_expired":
            counts["ack_expired"] += 1
        elif init_status == "reject":
            counts["rejected"] += 1
        elif init_status == "inconclusive":
            counts["inconclusive"] += 1
        elif row.get("monitor_requested"):
            counts["monitored"] += 1

        if purpose in ("validate", "postcheck") or row.get("monitor_requested"):
            entries.append(
                {
                    "evidence_id": row["evidence_id"],
                    "window_id": row["window_id"],
                    "region": row["region"],
                    "purpose": purpose,
                    "active": row.get("active"),
                    "active_version": row.get("active_version"),
                    "peer": row.get("peer"),
                    "peer_version": row.get("peer_version"),
                    "initial_status": init_status,
                    "final_status": final_status,
                    "positive_valid": bool(row.get("positive_valid", False)),
                    "gain_interval": (
                        [row["gain_low"], row["gain_high"]]
                        if row.get("gain_low") is not None and row.get("gain_high") is not None
                        else None
                    ),
                    "monitor_quality": row.get("monitor_quality"),
                }
            )
    kept = entries[-max_entries:]
    return {
        "through_window": int(through_window),
        "invalidation_seq": int(invalidation_seq),
        "skill_digest": skill_digest,
        "counts": counts,
        "omitted_entries": max(0, len(entries) - len(kept)),
        "entries": kept,
    }


def _current_projection(
    snapshot: Snapshot,
    evidence_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """只固化当前窗口必选投影（有界体积），旧账本通过 read_evidence 分页查询。"""
    same_region = [r for r in evidence_rows if r.get("region") == snapshot.region_key]
    latest_monitor = next(
        (r for r in reversed(same_region) if r.get("monitor_quality") is not None),
        None,
    )
    latest_pair = next(
        (r for r in reversed(same_region) if r.get("purpose") in ("validate", "postcheck")),
        None,
    )
    return {
        "settled_in_region": len(same_region),
        "latest_monitor": (
            None
            if latest_monitor is None
            else {
                "window_id": latest_monitor["window_id"],
                "evidence_id": latest_monitor["evidence_id"],
                "service_quality": latest_monitor["monitor_quality"],
            }
        ),
        "latest_pair": (
            None
            if latest_pair is None
            else {
                "window_id": latest_pair["window_id"],
                "evidence_id": latest_pair["evidence_id"],
                "purpose": latest_pair["purpose"],
                "peer": latest_pair.get("peer"),
                "initial_status": latest_pair.get("initial_status"),
                "final_status": latest_pair.get("final_status"),
                "positive_valid": bool(latest_pair.get("positive_valid", False)),
                "gain_interval": (
                    [latest_pair["gain_low"], latest_pair["gain_high"]]
                    if latest_pair.get("gain_low") is not None
                    and latest_pair.get("gain_high") is not None
                    else None
                ),
            }
        ),
    }


def _complete_tool_groups(window_steps: list[StepRecord]) -> list[list[dict[str, Any]]]:
    """提取本窗已闭合的 (assistant, tool...) 完整消息组，绝不拆散单组。"""
    groups: list[list[dict[str, Any]]] = []
    for step in window_steps:
        if not step.completed or step.reply is None or not step.reply.assistant_message:
            continue
        group = [dict(step.reply.assistant_message)]
        if isinstance(step.tool_results, list):
            group.extend(dict(m) for m in step.tool_results)
        groups.append(group)
    return groups


def build_context(
    state: ThreadState,
    snapshot: Snapshot,
    recent_events: list[dict[str, Any]],
    evidence_rows: list[dict[str, Any]],
    window_steps: list[StepRecord],
    tools: list[dict[str, Any]],
    budget: BudgetConfig,
    *,
    skills_index: list[dict[str, Any]] = (),
    memory_snapshot_id: str | None = None,
    count_fn=estimate_tokens_v1,
) -> BuiltContext:
    """在每次模型调用前计算完整请求预算，按协议顺序装配硬状态、压缩摘要与近期工具组。"""
    room = budget.model_tokens - budget.output_reserve - budget.safety_margin
    if room <= 0:
        raise ContextBudgetExceeded("non-positive available context budget")

    active_skill = state.active_skill
    skill_digest = None if active_skill is None else active_skill.get("sha256")
    system_parts = [SYSTEM_INSTRUCTIONS]
    if skills_index:
        system_parts.append("Available skills metadata: " + canonical_json(list(skills_index)))
    if active_skill is not None:
        system_parts.append(
            f"Active skill ({active_skill['name']}@{active_skill['version']}):\n"
            f"{active_skill['body']}"
        )
    system_msg = {"role": "system", "content": "\n\n".join(system_parts)}

    projection = _current_projection(snapshot, evidence_rows)
    hard_payload = {
        "kind": "decision_snapshot",
        "window_id": snapshot.key.window_id,
        "revision": snapshot.key.revision,
        "generation": snapshot.generation,
        "region_key": snapshot.region_key,
        "active": snapshot.active_card,
        "cap_bits": snapshot.cap_bits,
        "pair_cap_bits": snapshot.pair_cap_bits,
        "wake_reasons": list(snapshot.wake_reasons),
        "allowed_actions": sorted(snapshot.allowed),
        "remaining_probe_windows": snapshot.remaining_probe_windows,
        "remaining_monitor_pilots": snapshot.remaining_monitor_pilots,
        "monitor_ceiling": snapshot.monitor_ceiling,
        "attempt": snapshot.attempt,
        "attempt_limit": snapshot.attempt_limit,
        "candidate_count": len(snapshot.candidates),
        "memory_snapshot_id": memory_snapshot_id,
        "projection": projection,
    }
    snapshot_msg = {"role": "user", "content": canonical_json(hard_payload)}

    mandatory = [system_msg, snapshot_msg]
    if count_fn(mandatory, tools) > room:
        raise ContextBudgetExceeded("mandatory snapshot and tool schemas exceed context budget")

    max_settled_win = max((int(r["window_id"]) for r in evidence_rows), default=0)
    cached = state.summary
    need_rebuild = (
        cached is None
        or cached.get("invalidation_seq") != state.invalidation_seq
        or cached.get("skill_digest") != skill_digest
        or int(cached.get("through_window", -1)) < max_settled_win
    )
    if need_rebuild:
        summary = compact_history(
            evidence_rows,
            through_window=max_settled_win,
            invalidation_seq=state.invalidation_seq,
            skill_digest=skill_digest,
        )
    else:
        summary = cached

    # 优先保留本窗最近的完整 (assistant, tool...) 组，再填入较旧的结构化摘要与近期事件。
    groups = _complete_tool_groups(window_steps)
    selected_groups_rev: list[list[dict[str, Any]]] = []
    for group in reversed(groups):
        candidate_groups = list(reversed([*selected_groups_rev, group]))
        trial = [system_msg, snapshot_msg, *(m for g in candidate_groups for m in g)]
        if count_fn(trial, tools) <= room:
            selected_groups_rev.append(group)
        else:
            break
    selected_groups = list(reversed(selected_groups_rev))
    flat_groups = [m for g in selected_groups for m in g]

    # 尝试放入结构化历史摘要；若整份摘要超限则确定性收缩保留条目数。
    summary_msg: dict[str, Any] | None = None
    refs: list[str] = []
    if summary["entries"] or any(summary["counts"].values()):
        entries = list(summary["entries"])
        for keep in range(len(entries), -1, -1):
            sliced = dict(summary)
            sliced["entries"] = entries[-keep:] if keep > 0 else []
            sliced["omitted_entries"] = summary["omitted_entries"] + (len(entries) - keep)
            cand_msg = {
                "role": "user",
                "content": canonical_json({"kind": "history_summary", "summary": sliced}),
            }
            trial = [system_msg, cand_msg, snapshot_msg, *flat_groups]
            if count_fn(trial, tools) <= room:
                summary_msg = cand_msg
                refs.extend(e["evidence_id"] for e in sliced["entries"])
                break

    # 尝试放入有界的近期公开事件摘要（早于当前窗口快照和工具组）。
    events_msg: dict[str, Any] | None = None
    compact_events = [
        {"seq": e["seq"], "kind": e["kind"], "window_id": e["payload"].get("window_id")}
        for e in recent_events[-8:]
    ]
    if compact_events:
        cand_ev = {
            "role": "user",
            "content": canonical_json({"kind": "recent_events", "events": compact_events}),
        }
        prefix = [system_msg]
        if summary_msg is not None:
            prefix.append(summary_msg)
        prefix.append(cand_ev)
        trial = [*prefix, snapshot_msg, *flat_groups]
        if count_fn(trial, tools) <= room:
            events_msg = cand_ev

    # 按严格协议时间顺序装配：
    # system -> older summary -> recent events -> current snapshot -> tool groups
    messages: list[dict[str, Any]] = [system_msg]
    if summary_msg is not None:
        messages.append(summary_msg)
    if events_msg is not None:
        messages.append(events_msg)
    messages.append(snapshot_msg)
    messages.extend(flat_groups)

    for key_name in ("latest_monitor", "latest_pair"):
        item = projection.get(key_name)
        if item and item.get("evidence_id"):
            refs.append(item["evidence_id"])
    dedup_refs = tuple(dict.fromkeys(refs))

    token_est = count_fn(messages, tools)
    if token_est > room:
        raise ContextBudgetExceeded("assembled context exceeds budget")

    return BuiltContext(
        messages=messages,
        tools=list(tools),
        token_estimate=token_est,
        summary=summary,
        summary_rebuilt=need_rebuild,
        context_refs=dedup_refs,
    )
