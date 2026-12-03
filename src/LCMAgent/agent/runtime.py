"""事件驱动的工具型 Agent 核心循环与子步断点恢复。"""

from dataclasses import dataclass

from .context import build_context
from .contracts import (
    AdmissionClock,
    BudgetConfig,
    ContextBudgetExceeded,
    Event,
    ModelClient,
    ModelDeadlineExceeded,
    ModelReply,
    ToolCall,
    ToolInvocation,
)
from .memory import MemorySnapshot
from .skills import SkillManifest
from .storage import RuntimeStore, canonical_sha256
from .tools import ToolRegistry
from .trace import TraceToolReads


@dataclass(frozen=True)
class Waiting:
    operation_id: str | None = None
    reason: str = "waiting"


class AgentRuntime:
    """事件驱动运行时：同窗口多次只读，单次无线动作受理即让出，恢复续跑未完成子步。"""

    def __init__(
        self,
        store: RuntimeStore,
        model: ModelClient,
        tools: ToolRegistry,
        clock: AdmissionClock,
        budget: BudgetConfig = BudgetConfig(),
        *,
        skills: SkillManifest | None = None,
        memory_snapshot: MemorySnapshot | None = None,
        token_field: str = "max_tokens",
        frequency_grid_sha256: str = "",
        measurement_protocol_sha256: str = "",
        replay_reads: TraceToolReads | None = None,
        model_kind: str = "provider",
    ):
        self.store = store
        self.model = model
        self.tools = tools
        self.clock = clock
        self.budget = budget
        self.skills = skills
        self.memory_snapshot = memory_snapshot
        self.token_field = token_field
        self.frequency_grid_sha256 = frequency_grid_sha256
        self.measurement_protocol_sha256 = measurement_protocol_sha256
        self.replay_reads = replay_reads
        self.model_kind = model_kind

    def advance(self, thread_id: str, event: Event) -> Waiting:
        state = self.store.ingest_once(thread_id, event)
        if event.kind != "decision_opened":
            return Waiting(reason="event_ingested")
        if event.window_key is None:
            raise ValueError("decision_opened event missing window_key")

        view = self.store.current_view(event.window_key)
        if view.locked or view.snapshot is None:
            return Waiting(operation_id=view.accepted_operation_id, reason="already_locked")
        snapshot = view.snapshot
        accepted = self.store.accepted_for(snapshot.key)
        if accepted is not None:
            return Waiting(operation_id=accepted.operation_id, reason="already_accepted")

        self.clock.window_started(
            thread_id, snapshot.key.window_id, opened_at=self.store.window_opened_at(snapshot.key)
        )
        effective_deadline = min(snapshot.deadline_ms, self.budget.window_deadline_ms)
        skills_index = self.skills.index_summaries() if self.skills is not None else []
        mem_id = self.memory_snapshot.snapshot_id if self.memory_snapshot is not None else None

        try:
            for step in range(1, self.budget.max_model_calls + 1):
                saved = self.store.model_step(thread_id, snapshot.key.window_id, step)
                if saved is not None and saved.completed:
                    if saved.reply.status != "ok" or not saved.reply.calls:
                        reason = saved.reply.status if saved.reply.status != "ok" else "invalid_proposal"
                        self.store.selected_or_service(snapshot.key, reason=reason)
                        return Waiting(reason=reason)
                    accepted = self.store.accepted_for(snapshot.key)
                    if accepted is not None:
                        return Waiting(operation_id=accepted.operation_id, reason="accepted")
                    state = self.store.activate_pending_skill(thread_id)
                    continue

                if saved is not None:
                    pending = saved
                else:
                    state = self.store.activate_pending_skill(thread_id)
                    exposed_tools = self.tools.definitions_for(snapshot)
                    recent_events = self.store.read_events(
                        thread_id,
                        after_seq=max(0, state.last_event_seq - 16),
                        limit=16,
                    )
                    evidence_rows = self.store.all_thread_evidence(thread_id)
                    window_steps = self.store.window_steps(thread_id, snapshot.key.window_id)
                    built = build_context(
                        state,
                        snapshot,
                        recent_events,
                        evidence_rows,
                        window_steps,
                        exposed_tools,
                        self.budget,
                        skills_index=skills_index,
                        memory_snapshot_id=mem_id,
                    )
                    if built.summary_rebuilt:
                        self.store.save_summary(thread_id, built.summary)

                    request_sha = canonical_sha256(
                        {
                            "messages": built.messages,
                            "tools": built.tools,
                            "max_output_tokens": self.budget.output_reserve,
                            "token_field": self.token_field,
                        }
                    )
                    request_payload = {
                        "messages": built.messages,
                        "tools": built.tools,
                        "max_output_tokens": self.budget.output_reserve,
                        "token_field": self.token_field,
                        "model_kind": self.model_kind,
                        "token_estimate": built.token_estimate,
                    }
                    pending = self.store.get_or_start_step(
                        thread_id,
                        snapshot.key,
                        step,
                        request_payload,
                        request_sha,
                        context_refs=built.context_refs,
                    )

                reply = pending.reply
                if reply is None:
                    rem_ms = self.clock.remaining_ms(
                        thread_id, snapshot.key.window_id, effective_deadline, step=step
                    )
                    if rem_ms <= 0:
                        reply = ModelReply(status="window_deadline_exceeded")
                    else:
                        reply = self.model.generate(
                            pending.request["messages"],
                            pending.request["tools"],
                            timeout_ms=min(self.budget.call_timeout_ms, rem_ms),
                            max_output_tokens=self.budget.output_reserve,
                        )
                    self.store.record_model_reply(thread_id, snapshot.key, step, reply)

                if reply.status != "ok":
                    self.store.checkpoint_tool_step(thread_id, snapshot.key.window_id, step, [])
                    self.store.selected_or_service(snapshot.key, reason=reply.status)
                    return Waiting(reason=reply.status)

                if not reply.calls:
                    self.store.checkpoint_tool_step(thread_id, snapshot.key.window_id, step, [])
                    self.store.selected_or_service(snapshot.key, reason="invalid_proposal")
                    return Waiting(reason="invalid_proposal")

                def _make_invocation(call_index: int, call: ToolCall) -> ToolInvocation:
                    op_id = (
                        f"{thread_id}:w{snapshot.key.window_id}"
                        f":r{snapshot.key.revision}:s{step}:c{call_index}"
                    )
                    return ToolInvocation(
                        thread_id=thread_id,
                        snapshot=snapshot,
                        store=self.store,
                        skills=self.skills,
                        memory_snapshot=self.memory_snapshot,
                        clock=self.clock,
                        step=step,
                        call_index=call_index,
                        call_id=call.id,
                        operation_id=op_id,
                        frequency_grid_sha256=self.frequency_grid_sha256,
                        measurement_protocol_sha256=self.measurement_protocol_sha256,
                        replay_reads=self.replay_reads,
                    )

                tool_messages, read_records = self.tools.run_batch(
                    reply.calls,
                    _make_invocation,
                    max_tool_bytes=self.budget.max_tool_bytes,
                    max_reads=self.budget.max_parallel_reads,
                )
                self.store.checkpoint_tool_step(
                    thread_id,
                    snapshot.key.window_id,
                    step,
                    tool_messages,
                    read_records=read_records,
                )
                accepted = self.store.accepted_for(snapshot.key)
                if accepted is not None:
                    return Waiting(operation_id=accepted.operation_id, reason="accepted")
                state = self.store.load_thread(thread_id)
        except (ModelDeadlineExceeded, ContextBudgetExceeded) as exc:
            self.store.selected_or_service(snapshot.key, reason=exc.status)
            return Waiting(reason=exc.status)

        self.store.selected_or_service(snapshot.key, reason="step_limit_reached")
        return Waiting(reason="step_limit_reached")
