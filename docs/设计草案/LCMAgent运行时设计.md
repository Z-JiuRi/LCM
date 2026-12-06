# LCMAgent 运行时设计

## 1. 改造后的项目文件树

```text
src/LCMAgent/
├── __main__.py                     修改  bank-replay 增加 Agent 分支
├── agent/                          新增
│   ├── contracts.py                任务、事件、快照、模型调用、回执
│   ├── model.py                    原生 tool_calls 模型适配器
│   ├── tools.py                    工具声明、批次验证与分发
│   ├── csi_tools.py                CSI 查询、监测和试探意图
│   ├── context.py                  上下文预算、确定性压缩与证据引用
│   ├── skills.py                   规程发现、固定版本与加载
│   ├── memory.py                   线程证据、只读快照、离线晋升
│   ├── storage.py                  SQLite 事务与短期 checkpoint
│   ├── runtime.py                  事件驱动工具循环及恢复
│   ├── replay_driver.py            单窗执行、可信测量与断点推进
│   └── trace.py                    子步录制和零密钥离线复算
├── skills/csi-feedback-lcm/
│   └── SKILL.md                    新增  首个 CSI 任务规程
├── engine/session.py               修改  分离窗口推进、申请与结算
├── env/replay.py                   修改  显式在役监测和旧路径适配
├── env/measurement.py              复用  单波束、成对导频和 bootstrap
├── bank/registry.py                复用  版本、模型卡与模型加载
├── policies/
│   ├── rule_agent.py               新增  同工具确定性对照
│   └── rule.py、llm.py、transcript.py 复用  旧 CLI 与 Benchmark 基线
├── benchmark/
│   ├── __main__.py                 修改  Agent 模式的参数与分流
│   ├── policy.py                   修改  同工具规则入口和策略种类
│   ├── runner.py                   修改  每个 case 的独立运行时
│   ├── audit.py                    修改  Agent 轨迹复算分支
│   ├── scoring.py                  修改  核验入口与监测导频账单
│   ├── metrics.py                  修改  汇总监测与配对导频
│   ├── analysis.py                 修改  增加 Agent 配对计费指标
│   └── plan.py                     复用  公开窗口、留出位置和 case 计划
└── tests/test_agent_runtime.py      新增  工具、压缩、恢复和隔离验收
```

2026-12-04。本文为 Codex 与 Herdr `agy2` 互审后合并的逐文件实施设计。文件树展开本次改造范围。代码块给出拟议接口、关键逻辑和集成点。文中的辅助调用体现模块契约，已有物理测量、旧规则和评分逻辑直接复用。 [现有实现](../../src/LCMAgent/README.md) · [工具与决策边界](../问题分析/LCMAgent的工具与决策边界.md)

`bank-replay / benchmark run → replay_driver.run_window → AgentRuntime.advance → ModelClient.generate → ToolRegistry.run_batch → RuntimeStore.submit → Session.apply_intent`

已受理的窗口由可信回放端测量。结算走 `RuntimeStore.settle → Session.settle_decision`，写入公开事件后由下一合法窗口唤醒 Agent。模型调用、工具结果、环境随机条件和回执可复算。当前研究范围是进程内 CSI 回放与模型管理。

正文中的新增辅助函数按所属文件列示，代码片段明确保留接口、省略的旧算法和依赖边界。文件树中的 `__init__.py` 只负责包边界，现有 `registry.py`、`measurement.py`、`plan.py` 的算法直接调用。

## 2. agent/contracts.py

```python
from dataclasses import dataclass
from typing import Literal, Mapping, Protocol

Action = Literal["hold", "request_monitor", "request_probe"]
JsonObject = Mapping[str, object]


@dataclass(frozen=True)
class WindowKey:
    session_id: str
    window_id: int


@dataclass(frozen=True)
class DecisionKey(WindowKey):
    revision: int


@dataclass(frozen=True)
class Event:
    event_id: str
    seq: int
    thread_id: str
    kind: str
    payload: JsonObject
    window_key: DecisionKey | None = None


@dataclass(frozen=True)
class ScheduledWindow:
    key: WindowKey
    thread_id: str
    open_event_id: str
    settlement_id: str
    region_key: str
    cap_bits: int
    pair_cap_bits: int
    drop_ack: bool
    allow_probe: bool
    row_count: int


@dataclass(frozen=True)
class Snapshot:
    key: DecisionKey
    generation: int
    active_version: str
    deadline_ms: int
    allowed: frozenset[Action]
    remaining_monitor_pilots: int
    remaining_probe_windows: int
    candidates: tuple[JsonObject, ...]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: JsonObject


@dataclass(frozen=True)
class ModelReply:
    assistant_message: JsonObject
    calls: tuple[ToolCall, ...]
    usage: JsonObject


@dataclass(frozen=True)
class Intent:
    key: DecisionKey
    action: Action
    arguments: JsonObject


@dataclass(frozen=True)
class Receipt:
    operation_id: str
    status: Literal["accepted", "rejected", "stale"]
    reason: str
    public: JsonObject


class ModelClient(Protocol):
    def generate(self, messages, tools, *, timeout_ms: int,
                 max_output_tokens: int) -> ModelReply: ...
```

工具参数中的候选引用在当前快照解析。会话、窗口、revision、时限与费用来自持久化执行状态。调度和结算使用 `WindowKey`，策略提交还需 `DecisionKey` 的 revision。执行用 `Window` 和原始测量张量留在会话及回放后端。任务 ID 与协议会话 ID 各自独立，模型输出的工具 ID 用于关联协议消息。

`ScheduledWindow` 由 CLI 场景或 benchmark 公开计划生成。`region_key` 是策略可见的会话标签，实际地块和样本只由环境映射。`open_event_id` 与 `settlement_id` 从该运行的任务和冻结窗口派生。`decision_event` 绑定当时的 `DecisionKey`，结果事件的 ID 由已提交结算派生。模型步的操作 ID 由 `thread_id`、窗口、子步与调用序号稳定派生，参数摘要另行核验。

## 3. engine/session.py 与 env/replay.py

### engine/session.py

```python
@dataclass(frozen=True)
class WindowPlan:
    window: Window
    monitor_requested: bool
    operation_id: str | None


class Session:
    def begin_decision(self, region, cap, pair_cap, *, ack, link_bad,
                       wake_reasons, deadline_ms, allow_probe,
                       monitor_ceiling) -> Snapshot | WindowPlan:
        front = self._advance_boundary(region, cap, pair_cap, ack=ack,
                                       link_bad=link_bad)
        if front.locked_window is not None:
            return WindowPlan(front.locked_window, False, None)
        allowed = self._allowed_actions(
            front, allow_probe=allow_probe, monitor_ceiling=monitor_ceiling
        )
        if not wake_reasons:
            return WindowPlan(self._service_window(front), False, None)
        return self._make_snapshot(front, allowed, deadline_ms)

    def apply_intent(self, intent: Intent, operation_id: str, *, now_ms: int):
        snapshot = self.require_open_snapshot(intent.key, now_ms)
        if intent.action not in snapshot.allowed:
            return self.rejected(operation_id, "not_allowed"), None
        if intent.action == "request_probe":
            peer = self._resolve_legal_pair(intent.arguments["candidate_version"])
            self._reserve_probe_and_postcheck(peer)
            plan = WindowPlan(self._validation_window(peer), False, operation_id)
        elif intent.action == "request_monitor":
            self._reserve_monitor_pilots()
            plan = WindowPlan(self._service_window(), True, operation_id)
        else:
            plan = WindowPlan(self._service_window(), False, operation_id)
        self.close_decision(plan)
        return self.accepted(operation_id, plan), plan

    def settle_decision(self, plan: WindowPlan, observation) -> "Settlement":
        self._verify_measurement(plan, observation)
        decision = self.finish(
            observation.pair,
            spatial_blocks=observation.spatial_blocks,
            service_quality=observation.monitor_quality,
            service_bits=observation.costs["service_bits"],
            shadow_bits=observation.costs["shadow_bits"],
        )
        self._settle_reserved_resources(plan, observation.costs, decision)
        return self._public_settlement(plan, observation, decision)
```

`_advance_boundary` 提取现有 `begin` 的窗口递增、区域或预算变化、硬约束回退、ACK 与复核分支。`_allowed_actions` 分别检查监测和配对验证。配对保留原单/双份载荷、待复核窗口、候选排除与冷却。若监测完成后仍在配对冷却期，Agent 可以被唤醒并按当时合法动作查询或保持。配对预约在受理时预留两份窗口容量，实际分别结算候选验证与复核，拒绝或票据过期释放未使用的复核预留。旧 `begin/finish` 的配对计数与短名单逻辑按原场景保留。 `monitor_ceiling` 由冻结的采样规模和导频参数计算。

### env/replay.py

```python
class ReplayRadio:
    def measure(self, window, clean, rows, delays, positions, rules,
                delayed=False, *, monitor_requested: bool | None = None):
        # 复用现有输入噪声、时延对齐、业务码字解码与配对实现。
        ...
        monitor = (rules.quality_floor is not None
                   if monitor_requested is None else monitor_requested)
        if monitor:
            tones = np.arange(0, NC, 8)
            received = simulate_link_pilots(
                h, beam_from_csi(active)[:, None], tones, 4, self.pilot_noise,
                (self.seed, window.region, window.index, "monitor", rows.tolist()),
            )
            costs["service_quality"] = float(
                estimate_link_quality(received, self.pilot_noise).mean()
            )
            costs["monitor_pilot_symbols"] = len(rows) * len(tones) * 4
        # 后续配对证据继续使用现有 simulate_probe / bootstrap_interval。
        ...

    def export_replay_state(self) -> bytes:
        return encode_radio_checkpoint(self.last_packet)

    def restore_replay_state(self, checkpoint: bytes) -> None:
        self.last_packet = decode_radio_checkpoint(checkpoint)
```

`WindowPlan` 单独记录显式监测，旧 `Window` 序列化保持原字段。新版包装统一补足 `monitor_pilot_symbols=0`，监测导频与现有 `pilot_symbols` 分开。`scenario_windows()` 复用 `_samples()` 取得物理输入与样本数，生成 `ScheduledWindow` 和可信的 `PrivateInput`。`PrivateInput.measure()` 把 `rows`、CSI 和 `monitor_requested` 送入 `ReplayRadio.measure()`，返回仅供结算使用的 `pair`、`spatial_blocks`、`monitor_quality`、`costs` 和 `radio_checkpoint`。环境 checkpoint 保存或重建 `last_packet` 的标签、必要载荷与批大小。 [现有状态机](../../src/LCMAgent/engine/session.py) · [现有测量路径](../../src/LCMAgent/env/replay.py)

## 4. agent/storage.py

```sql
CREATE TABLE session_state (
    session_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    state_json TEXT NOT NULL,
    radio_checkpoint BLOB
);
CREATE TABLE windows (
    session_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    open_event_id TEXT NOT NULL UNIQUE,
    decision_json TEXT,
    plan_json TEXT,
    PRIMARY KEY (session_id, window_id)
);
CREATE TABLE events (
    event_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    public_json TEXT NOT NULL,
    UNIQUE (thread_id, seq)
);
CREATE TABLE model_steps (
    thread_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    step INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    request_json TEXT NOT NULL,
    reply_json TEXT,
    tool_results_json TEXT,
    PRIMARY KEY (thread_id, window_id, step)
);
CREATE TABLE thread_evidence (
    thread_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    evidence_id TEXT NOT NULL,
    region TEXT NOT NULL,
    purpose TEXT NOT NULL,
    public_json TEXT NOT NULL,
    PRIMARY KEY (thread_id, evidence_id)
);
CREATE TABLE operations (
    operation_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    payload_hash TEXT NOT NULL,
    receipt_json TEXT
);
CREATE TABLE decisions (
    session_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    operation_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY (session_id, window_id)
);
CREATE TABLE settlements (
    settlement_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    payload_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    UNIQUE (session_id, window_id)
);
CREATE TABLE thread_checkpoints (
    thread_id TEXT PRIMARY KEY,
    last_event_seq INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
```

```python
class RuntimeStore:
    def operation_receipt(self, operation_id: str):
        row = self.read_operation(operation_id)
        return row.receipt if row is not None else None

    def get_or_start_step(self, thread_id, key, index, request):
        with self.immediate() as tx:
            saved = tx.model_step(thread_id, key.window_id, index)
            if saved is not None:
                tx.require_same_decision(saved, key)
                return saved
            return tx.insert_model_step(thread_id, key, index, request)

    def restore_or_open(self, scheduled):
        with self.immediate() as tx:
            existing = tx.window_for_event(scheduled.open_event_id)
            if existing is not None:
                return existing.original_outcome()
            session = tx.load_session(scheduled.session_id)
            args = scheduled.decision_arguments()
            args["ack"] = None if scheduled.drop_ack else session.pending
            outcome = session.begin_decision(**args)
            tx.save_session(session)
            tx.insert_window(scheduled, outcome)
            return outcome

    def query_thread_evidence(self, thread_id, *, region=None, purpose=None,
                              evidence_id=None, after_window=0, limit=20):
        if not 1 <= limit <= 100:
            raise ValueError("invalid evidence page size")
        return self.read_public_rows(
            """SELECT public_json FROM thread_evidence
               WHERE thread_id = ? AND window_id > ?
                 AND (? IS NULL OR region = ?)
                 AND (? IS NULL OR purpose = ?)
                 AND (? IS NULL OR evidence_id = ?)
               ORDER BY window_id, evidence_id LIMIT ?""",
            (thread_id, after_window, region, region, purpose, purpose,
             evidence_id, evidence_id, limit),
        )

    def submit(self, operation_id: str, intent: Intent, clock, *, call_key) -> Receipt:
        self.record_intent(operation_id, intent, call_key=call_key)
        with self.immediate() as tx:
            previous = tx.receipt_for(operation_id)
            if previous is not None:
                return previous
            session = tx.load_session(intent.key.session_id)
            now_ms = clock.recorded_admission_time(call_key)
            rejection = tx.check_decision_slot(session, intent.key, now_ms)
            if rejection:
                receipt = tx.save_rejection(operation_id, rejection)
                tx.save_action_tool_result(call_key, receipt)
                return receipt
            receipt, plan = session.apply_intent(intent, operation_id, now_ms=now_ms)
            if plan is not None:
                tx.insert_window_slot(intent.key, operation_id)
                tx.save_window(plan)
                tx.save_session(session)
            tx.save_receipt(receipt, window_plan=plan)
            tx.save_action_tool_result(call_key, receipt)
            return receipt

    def settle(self, key: WindowKey, settlement_id: str, observation):
        with self.immediate() as tx:
            previous = tx.find_settlement(key, settlement_id, observation)
            if previous is not None:
                return previous
            session, plan = tx.load_unsettled_window(key)
            result = session.settle_decision(plan, observation)
            tx.save_session(session)
            tx.insert_settlement(key, settlement_id, observation, result)
            tx.append_public_event(result)
            tx.save_environment_checkpoint(key, observation.radio_checkpoint)
            return result
```

`immediate()` 用 `BEGIN IMMEDIATE` 并在异常时回滚。会话从事务内快照加载为局部副本，提交前不发布状态。`record_intent` 在独立短事务预登记调用位置、操作 ID 和参数摘要。命中旧 operation_id 返回原窗口回执和原计划引用。受理事务同时保存该 tool_call_id 的返回，恢复时可闭合已录制的 assistant 工具组。查询和网络调用在短事务之外执行。窗口打开按冻结事件 ID 幂等，重复事件复用已开窗口。checkpoint 表按 `thread_id` 保存任务、已消费事件序号、当前窗口、调用序号、挂起操作和摘要游标。运行时在模型调用前后检查剩余时限。执行器在事务内再次校验窗口和 revision，并把准入时钟和结果一并提交。在线读取可信当前时钟，离线驱动注入原记录时钟，避免用离线实际耗时改变窗口有效性。关闭窗口、结算及重新导出工件都能读取持久化结果。

## 5. agent/model.py、agent/tools.py、agent/csi_tools.py

### agent/model.py

```python
def build_request(model, messages, tools, *, max_output_tokens, token_field):
    if token_field not in {"max_tokens", "max_completion_tokens"}:
        raise ValueError("unsupported output limit field")
    return {
        "model": model,
        "messages": messages,
        "tools": tools,
        "tool_choice": "auto",
        token_field: max_output_tokens,
    }


def parse_tool_reply(message, usage) -> ModelReply:
    calls = tuple(
        ToolCall(part["id"], part["function"]["name"],
                 parse_json_object(part["function"]["arguments"]))
        for part in message.get("tool_calls", [])
    )
    validate_unique_ids(calls)
    return ModelReply(message, calls, usage)
```

`NativeClient.generate` 复用端点和凭据读取，按调用及窗口双重时限发送有大小边界的请求。窗口内使用固定配置的原生工具端点，端点配置明确给出 `max_tokens` 或 `max_completion_tokens` 字段，固定在请求签名中。每个 case 持有独立客户句柄和等待状态，放弃的调用不得将迟到结果写入运行状态。

### agent/tools.py

```python
class ToolRegistry:
    def _validate_and_invoke(self, call, invocation):
        spec = self.specs.get(call.name)
        if spec is None or not invocation.permits(spec):
            return {"status": "rejected", "reason": "tool_not_available"}
        try:
            args = spec.parse_args(call.arguments)
            result = spec.handler(invocation.for_call(call), **args)
        except ToolArgumentError:
            return {"status": "rejected", "reason": "invalid_arguments"}
        return spec.bound_public_output(result)

    def run_batch(self, calls, invocation):
        domain_calls = [call for call in calls if self.is_window_action(call.name)]
        action_only = len(calls) == 1 and len(domain_calls) == 1
        results = []
        for call in calls:
            if self.is_window_action(call.name) and not action_only:
                result = {"status": "rejected", "reason": "submit_alone"}
            else:
                result = self._validate_and_invoke(call, invocation)
            results.append({
                "role": "tool", "tool_call_id": call.id,
                "content": canonical_json(result),
            })
        return results
```

`ToolSpec(name, description, input_schema, output_schema, kind, handler)` 在注册时核对名称唯一性。分发前按当前授权解析参数并校验未知字段，处理器返回前校验工具输出。批次只读时按顺序执行。混合批次继续回送可用查询结果，窗口动作不会受理。活动 Skill 的变化从下一次模型调用生效。

### agent/csi_tools.py

```python
def list_candidates(view: Snapshot, *, limit: int, cursor: str | None):
    return page_candidates(view.candidates, limit=limit, cursor=cursor)


def read_evidence(store, thread_id, query):
    return store.read_thread_evidence(thread_id, query)


def request_probe(ctx, *, candidate_ref: str):
    version = ctx.lookup_snapshot_version(candidate_ref)
    intent = Intent(ctx.snapshot.key, "request_probe", {"candidate_version": version})
    return ctx.store.submit(ctx.operation_id, intent, ctx.clock, call_key=ctx.call_key)


def request_monitor(ctx):
    return ctx.store.submit(
        ctx.operation_id, Intent(ctx.snapshot.key, "request_monitor", {}),
        ctx.clock, call_key=ctx.call_key,
    )


def hold(ctx, *, reason: str):
    return ctx.store.submit(
        ctx.operation_id, Intent(ctx.snapshot.key, "hold", {"reason": reason}),
        ctx.clock, call_key=ctx.call_key,
    )
```

查询限定在运行时绑定的线程与冻结记忆快照。工具公开本窗口的短候选引用，例如 `c1`。运行时在该 revision 的候选快照内解析为精确版本，执行器按版本再校验准入。候选引用不跨窗口复用。 `search_memory` 和 `load_skill` 分别绑定对应模块，不开放私有评分或现成 Python 对象。

## 6. agent/context.py、agent/skills.py、agent/memory.py

### agent/context.py

```python
def compact_history(rows, *, through_seq, invalidation_seq, skill_digest):
    entries = tuple(
        {
            "evidence_id": row.evidence_id,
            "active_version": row.active_version,
            "candidate_version": row.candidate_version,
            "initial_status": row.initial_status,
            "final_status": row.final_status,
            "gain_interval": row.gain_interval,
        }
        for row in rows if row.in_summary_scope
    )
    return HistorySummary(through_seq, invalidation_seq, skill_digest, entries)


def build_context(state, snapshot, events, ledger, tools, budget, count):
    mandatory = mandatory_messages(state, snapshot, events, ledger.current_projection())
    room = budget.model_tokens - budget.output_reserve - budget.safety_margin
    selected = []
    if count(render(mandatory, selected), tools) > room:
        raise ContextBudgetExceeded()
    history = ledger.summary_or_rebuild(state.summary, scope=snapshot)
    ordered = context_fragments(state.complete_tool_groups(), history, state.memory_hits)
    for fragment in ordered:
        trial = [*selected, fragment]
        if count(render(mandatory, trial), tools) <= room:
            selected = trial
    refs = tuple(ref for fragment in selected for ref in fragment.references)
    return BuiltContext(render(mandatory, selected), tools, refs)
```

每次请求前对完整候选请求重新计数。硬快照包括当前任务、版本、费用与未决操作，体积有界。旧明细保留引用，以 `read_evidence` 分页查询。压缩依赖结算事实，区分拒绝、未决、回退和缺 ACK。旧摘要的依赖失效时重新计算，原始公开工具消息保留供审计。以工具调用和结果为单位保留近期消息。`assemble_in_protocol_order` 依消息位置装配，较旧摘要在近期消息之前。

### agent/skills.py 与 skills/csi-feedback-lcm/SKILL.md

```python
def discover_skills(root):
    return tuple(index_metadata(path) for path in sorted(root.glob("*/SKILL.md")))


def load_skill(manifest, name: str, task, max_tokens: int):
    record = manifest.require_for_task(name, task)
    raw = record.read_and_verify()             # 与 manifest 的内容哈希一致
    return validate_bounded_skill(raw, max_tokens=max_tokens)
```

```yaml
---
name: csi-feedback-lcm
description: 在反馈预算内为 CSI 编解码器选择测量、候选验证和保持。
---
```

规程正文写明已有证据优先、区分无测量和实测不足、以及等待结算和主动保持的条件。加载规程不能放宽无线执行器的预算和版本门槛。

### agent/memory.py

```python
class MemorySnapshot:
    def __init__(self, snapshot_id, namespace, entries):
        self.snapshot_id = snapshot_id
        self.namespace = namespace
        self.entries = freeze_entries(entries)

    def search(self, scope, filters, *, limit):
        rows = filter_structured_keys(self.entries, filters)
        matched = [row for row in rows if valid_for_use(row, scope)]
        return tuple(sorted(matched, key=stable_retrieval_key)[:limit])


def valid_for_use(row, scope):
    return (row.namespace == scope.namespace
            and row.frequency_grid == scope.frequency_grid
            and row.measurement_protocol == scope.measurement_protocol
            and row.active_version == scope.active_version
            and (row.candidate_version is None
                 or row.candidate_version in scope.admissible_versions)
            and row.budget_tier == scope.budget_tier
            and (row.expires_at is None or row.expires_at >= scope.as_of)
            and not row.revoked)


def promote_memory(audited_dev_runs, validation_policy):
    approved = [run for run in audited_dev_runs
                if validation_policy.admits_source(run)]
    outcomes = aggregate_independent_regions(approved)
    return publish_frozen_snapshot(outcomes, validation_policy)
```

在线结算立即记为本线程证据。离线晋升绑定模型对、测量配置、场景、预算档、有效期、地理单元、证据 ID 与最终部署结果。回退保留实际首测并更新派生的部署成功结论。独立确认题共用只读快照及确定性排序，正式评测日志不进入晋升集合。 [Agent Skills 规范](https://agentskills.io/specification) · [持久化边界参考](https://docs.langchain.com/oss/python/langgraph/persistence)

## 7. agent/runtime.py、agent/replay_driver.py、agent/trace.py

### agent/runtime.py

```python
def advance(self, thread_id, event):
    state = self.store.ingest_once(thread_id, event)
    if event.kind != "decision_opened":
        return Waiting()
    view = self.store.current_view(thread_id, event.window_key)
    if view.locked:
        return Waiting()
    if (receipt := self.store.accepted_for(view.snapshot.key)) is not None:
        self.store.restore_committed_tool_group(thread_id, receipt.operation_id)
        return Waiting(receipt.operation_id)
    try:
        for step in state.remaining_steps():
            budget = self.deadline.budget_for(view.snapshot)
            if not budget.can_call():
                break
            key = view.snapshot.key
            pending = self.store.model_step(thread_id, key, step)
            if pending is None:
                allowed = self.tools.definitions_for(state, view.snapshot)
                request = self.context.build(state, view.snapshot, allowed, budget)
                pending = self.store.get_or_start_step(thread_id, key, step, request)
            reply = pending.reply
            if reply is None:
                request = pending.request
                reply = self.model.generate(request.messages, request.tools,
                                            timeout_ms=budget.timeout_ms,
                                            max_output_tokens=budget.output_tokens)
                self.deadline.check_response(view.snapshot, step)
                self.store.record_model_reply(thread_id, key, step, reply)
            results = self.tools.run_batch(reply.calls, self.invocation(view, step))
            self.store.checkpoint_tool_step(thread_id, step, results)
            if (receipt := self.store.accepted_for(view.snapshot.key)) is not None:
                return Waiting(receipt.operation_id)
            if not reply.calls:
                return self.close_window(view, reason="invalid_proposal")
            state = self.store.load_thread(thread_id)
    except (ModelDeadlineExceeded, ContextBudgetExceeded) as error:
        return self.close_window(view, reason=error.status)
    return self.close_window(view, reason="step_or_deadline_reached")
```

窗口阶段由执行器驱动。相同窗口的工具子步使用稳定的线程、窗口和调用序号。保存模型响应后再开始工具执行，每个工具回执绑定原调用 ID。非决策事件只更新游标，积压观测聚合进下一次合法唤醒。模型输入/返回与工具返回在子步落盘，恢复优先续跑已录制但尚未完成的子步，并用稳定调用序号生成操作 ID。恢复已受理操作时从存储回执继续，旧窗口不能重新提交。超时、上下文超限和工具错误走有界退化。

### agent/replay_driver.py

```python
def run_window(runtime, store, radio, scheduled, private_input):
    if (settled := store.settlement_for(scheduled.key)) is not None:
        runtime.advance(scheduled.thread_id, settled.public_event)
        return settled

    opened = store.restore_or_open(scheduled)
    if isinstance(opened, Snapshot):
        runtime.advance(scheduled.thread_id, scheduled.decision_event(opened))
    plan = store.selected_or_service(scheduled.key)
    radio.restore_replay_state(store.previous_committed_radio(scheduled.key))
    if plan.window.active is None:
        measurement = private_input.no_service_observation(scheduled)
    else:
        measurement = private_input.measure(radio, plan, scheduled)
    result = store.settle(scheduled.key, scheduled.settlement_id, measurement)
    runtime.advance(scheduled.thread_id, result.public_event)
    return result
```

`RuntimeStore.restore_or_open` 在事务内按调度的 ACK 故障规则读取当前票据，静态计划只保存丢包条件。`selected_or_service` 原子关闭未选动作的窗口。重复进入已结算窗时仍补投公开事件，由事件 ID 去重。未结算窗先恢复上一环境状态再测量。真实外部后端须以原操作 ID 对账。

### agent/trace.py

```python
class TraceModel:
    def generate(self, messages, tools, *, timeout_ms, max_output_tokens):
        record = self.reader.next_model_step()
        verify_request(record, messages, tools, max_output_tokens)
        return record.reply


class TraceToolReads:
    def get(self, call, step_id):
        record = self.reader.next_read(step_id, call.id)
        verify_read_request(record, call)
        return record.result
```

离线复算以私有模拟执行器重新走准入、ACK、结算和账单。读取工具以录制结果或同版可重建结果核验，由模型适配器回灌原生 tool_calls。冻结工具名称及 schema、公开输入、通过序列、调用状态、压缩/记忆引用、时间预算配置。请求散列覆盖协议消息、工具 schema 与输出预留。真实续跑使用最新窗口事实与已提交回执。暂停在模型返回和工具执行之间时优先处理已经录制的子步。

### policies/rule_agent.py

```python
class RuleSensingModelAdapter:
    def __init__(self, thresholds):
        self.thresholds = thresholds

    def generate(self, messages, tools, *, timeout_ms, max_output_tokens):
        view = read_rule_inputs(messages)
        allowed = exposed_tool_names(tools)
        if view.candidate_page is None and "list_candidates" in allowed:
            return single_call(view, "list_candidates", {"limit": 4})
        if view.should_monitor(self.thresholds) and "request_monitor" in allowed:
            return single_call(view, "request_monitor", {})
        candidate = view.recommended_probe(self.thresholds)
        if candidate is not None and "request_probe" in allowed:
            return single_call(view, "request_probe", {"candidate_ref": candidate})
        return single_call(view, "hold", {"reason": "rule_keep"})
```

`read_rule_inputs` 只读取和 LLM 相同的公开快照及工具结果。`candidate_page` 和观测按当前窗口、版本与作用域判定。规则阈值从开发条件冻结，监测费用、窗口限制与模型适配器最终经过同一个工具分发器和执行事务。规则调用耗时与 LLM/API 调用用量分别统计。

## 8. CLI、Benchmark 改动与验收

### __main__.py

```python
def run_agent_replay(args, bank, scenario):
    config = validate_agent_run_options(args)
    with open_agent_case(config, bank) as case:
        for scheduled, private_input in scenario_windows(scenario, bank):
            result = run_window(case.runtime, case.store, case.radio,
                                scheduled, private_input)
            case.collect(scheduled, result)
        return case.finish_replay()
```

`bank-replay` 分流 `llm-agent-live`、`llm-agent-replay` 和 `rule-agent`，`bank-list` 及旧策略保持原入口。

### benchmark/__main__.py

```python
def add_agent_run_args(parser):
    parser.add_argument("--agent-state", type=Path)
    parser.add_argument("--resume-agent", action="store_true")
    parser.add_argument("--memory-snapshot", type=Path)
```

继续使用已有 `--trace` 和 `--env-file`。`--resume-agent` 要求现有 `--agent-state`，核对已有状态签名、结果文件与路径冲突。旧策略拒绝专用选项。

### benchmark/policy.py

```python
AGENT_POLICIES = ("rule-agent", "llm-agent-live", "llm-agent-replay")


def make_agent_decider(kind, case, config):
    if kind == "rule-agent":
        return RuleSensingModelAdapter(config.developed_thresholds)
    if kind == "llm-agent-replay":
        return TraceModel(config.trace_for(case["id"]))
    if kind == "llm-agent-live":
        return NativeClient(config.endpoint, case_id=case["id"])
    raise ValueError(f"unknown Agent policy: {kind}")
```

`RuleDecider` 生成相同的工具调用，使用相同费用和无线准入。客户端及轨迹游标按 case 创建。

### benchmark/runner.py

```python
def episode_agent(bank, data, plan, case, factory):
    with factory.open_case(case["id"]) as handle:
        for scheduled in iter_frozen_case_windows(plan, case):
            result = run_window(handle.runtime, handle.store, handle.radio,
                                scheduled, data)
            handle.collect(scheduled, result)
        return handle.finish_case()
```

复用计划中的区域、窗口、ACK 故障和数据，保留 case/station/event 的结果结构。

### benchmark/audit.py

```python
def audit_agent(plan, bank, data, run, run_path):
    factory = open_audit_factory(run, run_path)
    for case, expected in zip(plan["cases"], run["cases"], strict=True):
        repeated = episode_agent(bank, data, plan, case, factory)
        compare_confirmed_results_and_costs(repeated, expected)
    factory.verify_trace_fully_consumed()
```

`run` 对新策略进入 `episode_agent`，旧 `episode` 仍用原 `Tape` 与候选接口。新旧记录按 schema 分流。 [现有运行器](../../src/LCMAgent/benchmark/runner.py) · [现有审计器](../../src/LCMAgent/benchmark/audit.py)

### benchmark/scoring.py

```python
def audit_before_scoring(plan, bank, data, run, run_path, legacy_measure):
    schema = run.get("agent_trace_schema")
    if schema == 1:
        return audit_agent(plan, bank, data, run, run_path)
    if schema is not None:
        raise ValueError("unknown Agent trace schema")
    return audit(plan, bank, data, run, legacy_measure, run_path)
```

`score` 按 schema 审计，私有 CSI 留在评分路径。新版必填账单字段在审计层校验。没有配对 peer 的窗口须满足 `shadow_bits == 0`，监测窗独立核对 `monitor_pilot_symbols == len(rows) * 8 * 4`，普通保持窗该字段为零。

### benchmark/metrics.py

```python
def summarize_agent_steps(model_steps, events):
    network = [step for step in model_steps if step["kind"] == "provider"]
    return {
        "model_calls": len(network),
        "tool_calls": sum(step["tool_count"] for step in model_steps),
        "decision_windows": len({step["window_id"] for step in model_steps}),
        "tokens": sum_known_usage(network),
        "costs": feedback_totals(events),
    }


def feedback_totals(events):
    events = tuple(events)
    return {
        key: sum(event.get(key, 0) for event in events)
        for key in ("service_bits", "shadow_bits", "pilot_symbols",
                    "monitor_pilot_symbols")
    }
```

`model_steps` 独立存每次模型调用。`summarize_agent_steps` 使用请求摘要、调用状态和 token/时延聚合子步。`totals` 从窗口记录累计空口成本，旧版提名诊断继续读取 `calls[*].candidates` 与 `attempt`。旧无监测字段轨迹补零。

### benchmark/analysis.py

```python
def pair_agent_cost(left, right):
    return {
        key: left[key] - right[key]
        for key in ("service_bits", "shadow_bits", "pilot_symbols",
                    "monitor_pilot_symbols")
    }
```

`compare` 保留原相对效用和影子反馈判据。对 Agent 结果增加各成本量的同地块差及配对区间，沿用地理聚类。导频与 bit 各自报告，便于应用事先约定的质量与资源约束。

### tests/test_agent_runtime.py

```python
def test_crash_after_accept_does_not_charge_twice(fixture):
    case = fixture.test_case
    with case.assertRaises(SimulatedCrash):
        fixture.submit("op-1", fault="after_commit")
    restored = fixture.restart()
    case.assertEqual(restored.submit("op-1"), fixture.persisted_receipt("op-1"))
    case.assertEqual(restored.accepted_count(), 1)
    case.assertEqual(restored.reserved_pilots(), fixture.monitor_quote)


def test_mixed_actions_never_take_slot(fixture):
    results = fixture.batch("read_evidence", "request_monitor")
    assert results[1]["reason"] == "submit_alone"
    assert fixture.accepted_count() == 0
```

同套测试再验证合法窗聚合唤醒、零配对额度监测、旧 revision、重复结算、上下文硬预算、Skill 停机条件、确认题隔离与断网回放。以小样本回放跑通 `查记录 → 监测 → 停进程 → 恢复 → 配对 → ACK 复核 → 晋升快照`。现有 `rule`、`rule-adaptive`、候选 JSON 策略保留回归。拟议迁移完成后，再以同预算同工具的规则与 LLM 检验主动取证的价值。 [实验设计](CSI压缩反馈区域模型管理Benchmark.md)

## 9. 端到端接线顺序与审阅取舍

| 实施顺序 | 通过条件 |
|---|---|
| 接通执行边界与单窗驱动 | 旧 `begin/finish`、旧 CLI 与旧 benchmark 回归。新路径的窗口退出、ACK 丢失、迟到报告、零配对额度监测可用 |
| 接通原生工具与任务进度 | 同一公开窗口在混合批次中不受理副作用，次轮单独提交后记一次回执。超时、空调用和过期 intent 各自留痕 |
| 接通 context、Skill 与记忆 | 压缩后保留拒绝和未决区别。确认集只读同一已冻结记忆，开发证据可发布快照。规则与 LLM 共用同一工具输入 |
| 接通恢复、审计与计分 | 对多个故障点断点续跑，逐窗核对回执、重复扣费与过期请求。断网复算工具轨迹与 A/B/C 账单，私有 D 只在离线评分里使用 |

| 互审议题 | 合并采用 |
|---|---|
| 事务及恢复 | 事务内读取私有会话状态，回执绑定当窗计划。无线回执与工具协议消息原子写入，按上一已提交环境状态恢复旧包 |
| 监测配额及触发 | 以导频符号单独计费。读取持久票据再构造 ACK，记录时钟供离线复算，监测完成独立唤醒 |
| Context 和经验 | 逐调用预算检查与确定性压缩，采用结构化记忆查询、固定排序、终态覆盖派生结论和离线晋升 |
| Benchmark 形状 | 每题独立 SQLite 与传输，多步模型轨迹、每窗账单和旧候选提议各走明确的数据接口，核对服务窗的监测导频和零影子反馈 |
