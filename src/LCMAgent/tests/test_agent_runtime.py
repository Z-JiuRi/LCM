"""工具型 LCMAgent 运行时验收测试：混合批次、配额、恢复、隔离、压缩、记忆与离线审计。"""

import json
import shutil
import tempfile
import threading
import unittest
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import torch

from src.UniversalNet.models.feedback import FeedbackConfig, FeedbackModel

from ..__main__ import main as cli_main
from ..agent.context import build_context, compact_history
from ..agent.contracts import (
    BudgetConfig,
    ContextBudgetExceeded,
    DecisionKey,
    Intent,
    MeasuredWindow,
    ModelReply,
    ScheduledWindow,
    Snapshot,
    ToolCall,
    WindowKey,
    WindowPlan,
    monitor_pilot_cost,
)
from ..agent.csi_tools import build_csi_tool_registry
from ..agent.memory import (
    MemoryEntry,
    MemoryScope,
    MemorySnapshot,
    make_budget_tier,
    promote_memory,
)
from ..agent.model import AgentEndpointConfig, NativeClient, build_request, parse_tool_reply
from ..agent.replay_driver import run_window
from ..agent.runtime import AgentRuntime
from ..agent.skills import DEFAULT_SKILLS_ROOT, SkillManifest
from ..agent.storage import RuntimeStore, canonical_json
from ..agent.trace import (
    LiveClock,
    TraceClock,
    TraceModel,
    TraceReader,
    export_step_records,
    frequency_grid_digest,
    measurement_protocol_digest,
)
from ..bank.registry import max_report_bits
from ..benchmark.analysis import compare
from ..benchmark.artifacts import read_json, write_json
from ..benchmark.plan import EG4, FALLBACK, STRONG, WEAK, prepare
from ..benchmark.runner import run as benchmark_run
from ..benchmark.scoring import score as benchmark_score
from ..engine.session import Evidence, Rules, Session
from ..env.replay import ReplayRadio, WindowInputAdapter


class SimulatedCrash(RuntimeError):
    """用于确定性故障注入的模拟进程崩溃。"""


def _tool_reply(calls: list[tuple[str, str, dict]], *, usage=None) -> ModelReply:
    tc_objs = tuple(ToolCall(id=cid, name=name, arguments=args) for cid, name, args in calls)
    msg = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": canonical_json(tc.arguments)},
            }
            for tc in tc_objs
        ],
    }
    return ModelReply(
        status="ok",
        assistant_message=msg,
        calls=tc_objs,
        usage=usage or {"prompt_tokens": 120, "completion_tokens": 20, "total_tokens": 140},
        latency_ms=12,
        served_model="mock-agent",
    )


class ScriptedModel:
    """按调用次序返回预编排原生 tool_calls 的确定性模型替身。"""

    def __init__(self, script):
        self._script = list(script)
        self.calls = 0
        self.seen_requests = []

    def generate(self, messages, tools, *, timeout_ms, max_output_tokens):
        self.calls += 1
        self.seen_requests.append((messages, tools, max_output_tokens))
        if not self._script:
            raise AssertionError("ScriptedModel exhausted")
        item = self._script.pop(0)
        return item(messages, tools) if callable(item) else item


def _make_mock_profiles():
    grid = ((np.arange(64) - 32) * 312500.0).tolist()
    specs = [
        (FALLBACK, 1, "plain", -6.9),
        (WEAK, 5, "plain", -6.4),
        (STRONG, 1, "eg", -15.0),
        (EG4, 4, "eg", -18.0),
    ]
    profiles = {}
    for name, q, mode, prior in specs:
        arch = name.split("-")[0]
        cfg = FeedbackConfig(arch, mode, q, 8, 32, 64, 64, 256, 2, 0.9, 1, 1, 2)
        profiles[name] = SimpleNamespace(
            name=name,
            identity=name + "-v1",
            config=cfg,
            val_nmse_db=prior,
            val_source="shared",
            max_bits=max_report_bits(cfg),
            frequency_grid_hz=grid,
        )
    return profiles


def _fake_measured(
    plan: WindowPlan,
    *,
    low: float | None = None,
    high: float | None = None,
    users: int = 16,
    blocks: int = 6,
    monitor_quality: float | None = None,
    stale: int = 0,
    radio_ckpt: bytes = b"ckpt",
) -> MeasuredWindow:
    win = plan.window
    pair = Evidence(win, users, low, high) if win.peer is not None else None
    mon_pilots = monitor_pilot_cost(users) if plan.monitor_requested else 0
    pair_pilots = 2 * monitor_pilot_cost(users) if win.peer is not None else 0
    return MeasuredWindow(
        pair=pair,
        users=users,
        spatial_blocks=blocks if win.peer is not None else None,
        monitor_quality=(
            (monitor_quality if monitor_quality is not None else 3.2)
            if plan.monitor_requested
            else None
        ),
        costs={
            "stale_reports_dropped": stale,
            "service_bits": users * 64,
            "shadow_bits": users * 64 if win.peer is not None else 0,
            "pilot_symbols": pair_pilots,
            "monitor_pilot_symbols": mon_pilots,
            "max_service_bits": 64,
            "max_pair_bits": 128 if win.peer is not None else 0,
        },
        radio_checkpoint=radio_ckpt,
        nmse_linear=0.1,
    )


class _DummyInput:
    """快速确定性测量替身，用于单元测试状态机、配额和事务恢复。"""

    def __init__(self, fn):
        self._fn = fn
        self.calls = 0

    def measure(self, radio, plan, rules):
        self.calls += 1
        return self._fn(radio, plan, rules)

    def no_service_observation(self, plan, radio):
        return _fake_measured(plan, users=0)


class _DummyRadio:
    def __init__(self):
        self.restored = []
        self.last_packet = None

    def restore_replay_state(self, checkpoint):
        self.restored.append(checkpoint)


class TestAgentUnitAndRecovery(unittest.TestCase):
    def setUp(self):
        self.profiles = _make_mock_profiles()
        self.tools = build_csi_tool_registry()
        self.grid_sha = frequency_grid_digest(((np.arange(64) - 32) * 312500.0).tolist())

    def _new_store(self, db_path, rules=Rules(), *, initial=WEAK, mon_budget=None, fault_hook=None):
        store = RuntimeStore(
            db_path,
            profiles=self.profiles,
            fallback=FALLBACK,
            supported=self.profiles.keys(),
            rules=rules,
            fault_hook=fault_hook,
        )
        session = Session(
            self.profiles,
            FALLBACK,
            self.profiles.keys(),
            rules,
            adaptive=True,
            session_id="s1",
            monitor_pilot_budget=mon_budget,
        )
        session._activate(initial)
        store.init_session(session)
        return store

    def _sched(self, wid, region="r1", *, cap=9000, pair=18000, drop_ack=False, delayed=False):
        return ScheduledWindow(
            key=WindowKey("s1", wid),
            thread_id="t1",
            open_event_id=f"open:{wid}",
            settlement_id=f"settle:{wid}",
            region_key=region,
            cap_bits=cap,
            pair_cap_bits=pair,
            drop_ack=drop_ack,
            delayed=delayed,
            row_count=16,
        )

    def test_mixed_and_multi_wireless_batch_rejected_without_taking_slot(self):
        with self._new_store(":memory:", mon_budget=1024) as store:
            sched = self._sched(1)
            snap = store.restore_or_open(sched)
            self.assertIsInstance(snap, Snapshot)

            # 1) 混合批次 [read_evidence, request_monitor]：读成功，无线动作全部 submit_alone
            # 2) 多无线批次 [request_monitor, hold]：全部 submit_alone，仍不占位
            # 3) 错误参数 list_candidates(limit=True) 与未知 candidate_ref：均被拒绝
            # 4) 单独提交 request_monitor：成功占位 1 次，预约导频恰好为 512
            model = ScriptedModel(
                [
                    _tool_reply(
                        [
                            ("c1", "read_evidence", {"limit": 5}),
                            ("c2", "request_monitor", {}),
                        ]
                    ),
                    _tool_reply(
                        [
                            ("c3", "request_monitor", {}),
                            ("c4", "hold", {"reason": "extra"}),
                        ]
                    ),
                    _tool_reply(
                        [
                            ("c5", "list_candidates", {"limit": True}),
                            ("c6", "request_probe", {"candidate_ref": "c999"}),
                        ]
                    ),
                    _tool_reply([("c7", "request_monitor", {})]),
                ]
            )
            runtime = AgentRuntime(
                store,
                model,
                self.tools,
                LiveClock(),
                BudgetConfig(max_model_calls=4),
                frequency_grid_sha256=self.grid_sha,
            )
            wait = runtime.advance("t1", sched.decision_event(snap))
            self.assertEqual(wait.reason, "accepted")
            self.assertEqual(store.accepted_count("s1"), 1)

            steps = store.window_steps("t1", 1)
            self.assertEqual(len(steps), 4)
            step1_msgs = [json.loads(m["content"]) for m in steps[0].tool_results]
            self.assertEqual(step1_msgs[0]["status"], "ok")
            self.assertEqual(step1_msgs[1]["reason"], "submit_alone")

            step2_msgs = [json.loads(m["content"]) for m in steps[1].tool_results]
            self.assertEqual([m["reason"] for m in step2_msgs], ["submit_alone", "submit_alone"])

            step3_msgs = [json.loads(m["content"]) for m in steps[2].tool_results]
            self.assertEqual(step3_msgs[0]["reason"], "invalid_arguments")
            self.assertEqual(step3_msgs[1]["reason"], "submit_alone")

            sess = store.load_session_snapshot("s1")
            self.assertEqual(sess.reserved_monitor_pilots, monitor_pilot_cost(16))
            self.assertTrue(store.current_view(sched.key).plan.monitor_requested)

    def test_zero_probe_quota_and_cooldown_allow_monitor_and_independent_wakeup(self):
        rules = Rules(probe_windows=0, cooldown=3)
        with self._new_store(":memory:", rules=rules, mon_budget=1024) as store:
            model = ScriptedModel(
                [
                    _tool_reply([("m1", "request_monitor", {})]),
                    _tool_reply([("h1", "hold", {"reason": "checked_quality"})]),
                ]
            )
            runtime = AgentRuntime(
                store,
                model,
                self.tools,
                LiveClock(),
                frequency_grid_sha256=self.grid_sha,
            )
            radio = _DummyRadio()
            w1 = self._sched(1, region="r1")
            r1 = run_window(
                runtime,
                store,
                radio,
                w1,
                _DummyInput(lambda _r, plan, _rules: _fake_measured(plan, monitor_quality=2.7)),
            )
            self.assertEqual(r1.decision, "monitored")
            self.assertEqual(r1.public_record["monitor_pilot_symbols"], 16 * 8 * 4)
            self.assertEqual(r1.public_record["shadow_bits"], 0)
            # 确认 request_probe 未在零配额窗口暴露
            exposed_w1 = {t["function"]["name"] for t in model.seen_requests[0][1]}
            self.assertNotIn("request_probe", exposed_w1)
            self.assertIn("request_monitor", exposed_w1)

            # 窗口 2 同区域无外部告警，但因监测结算 monitor_ready 独立唤醒
            w2 = self._sched(2, region="r1")
            r2 = run_window(
                runtime,
                store,
                radio,
                w2,
                _DummyInput(lambda _r, plan, _rules: _fake_measured(plan)),
            )
            self.assertEqual(model.calls, 2)
            self.assertEqual(r2.decision, "hold")
            snap_w2 = json.loads(model.seen_requests[1][0][-1]["content"])
            self.assertIn("monitor_ready", snap_w2["wake_reasons"])
            self.assertEqual(snap_w2["projection"]["latest_monitor"]["service_quality"], 2.7)

    def test_postcheck_reservation_released_on_drop_ack_and_region_change(self):
        # probe_windows=3：w1 validate->prepare(spent=1, reserved=1)，w2 drop_ack 释放 reserved->0，
        # 因此 w3 切换新区域时 remaining_probe_windows == 2，仍允许再次 request_probe！
        rules = Rules(probe_windows=3, cooldown=2)
        with self._new_store(":memory:", rules=rules) as store:
            model = ScriptedModel(
                [
                    _tool_reply([("p1", "request_probe", {"candidate_ref": "c1"})]),
                    _tool_reply([("p2", "request_probe", {"candidate_ref": "c1"})]),
                ]
            )
            runtime = AgentRuntime(store, model, self.tools, LiveClock())
            radio = _DummyRadio()

            # w1: validate -> prepare
            r1 = run_window(
                runtime,
                store,
                radio,
                self._sched(1, region="r1"),
                _DummyInput(lambda _r, plan, _rules: _fake_measured(plan, low=0.08, high=0.15)),
            )
            self.assertEqual(r1.decision, "prepare")
            sess1 = store.load_session_snapshot("s1")
            self.assertEqual((sess1.spent_probes, sess1.reserved_probe_windows), (1, 1))

            # w2: drop_ack -> 票据过期，立刻释放 reserved_probe_windows，且更新 w1 证据终态
            r2 = run_window(
                runtime,
                store,
                radio,
                self._sched(2, region="r1", drop_ack=True),
                _DummyInput(lambda _r, plan, _rules: _fake_measured(plan)),
            )
            self.assertEqual(r2.decision, "hold")
            sess2 = store.load_session_snapshot("s1")
            self.assertEqual((sess2.spent_probes, sess2.reserved_probe_windows), (1, 0))
            ev_w1 = store.query_thread_evidence("t1", purpose="validate")[0]
            self.assertEqual(ev_w1["final_status"], "ack_expired")
            self.assertFalse(ev_w1["positive_valid"])
            # 原始首测区间必须完整保留
            self.assertEqual((ev_w1["gain_low"], ev_w1["gain_high"]), (0.08, 0.15))
            self.assertEqual(store.load_thread("t1").invalidation_seq, 1)

            # w3: 进入新区域 r2，remaining_probe_windows 应为 2（若泄漏则只剩 1 而被误拒）
            r3 = run_window(
                runtime,
                store,
                radio,
                self._sched(3, region="r2"),
                _DummyInput(lambda _r, plan, _rules: _fake_measured(plan, low=0.06, high=0.11)),
            )
            self.assertEqual(r3.decision, "prepare")
            sess3 = store.load_session_snapshot("s1")
            self.assertEqual((sess3.spent_probes, sess3.reserved_probe_windows), (2, 1))

            # w4: 再次切区域 r3（未 ACK 情况下切区），同样必须释放 reserved_probe_windows
            snap4 = store.restore_or_open(self._sched(4, region="r3"))
            self.assertIsInstance(snap4, Snapshot)
            self.assertEqual(snap4.remaining_probe_windows, 1)
            self.assertEqual(store.load_session_snapshot("s1").reserved_probe_windows, 0)

    def test_crash_before_submit_commit_rolls_back_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.sqlite"
            armed = {"boom": True}

            def hook(point):
                if point == "before_submit_commit" and armed["boom"]:
                    armed["boom"] = False
                    raise SimulatedCrash("crash before SQLite commit")

            with self._new_store(db, mon_budget=1024, fault_hook=hook) as store:
                sched = self._sched(1)
                snap = store.restore_or_open(sched)
                runtime = AgentRuntime(
                    store,
                    ScriptedModel([_tool_reply([("m1", "request_monitor", {})])]),
                    self.tools,
                    LiveClock(),
                )
                with self.assertRaises(SimulatedCrash):
                    runtime.advance("t1", sched.decision_event(snap))
                # 事务已回滚：无占位、无预留、无计划
                self.assertEqual(store.accepted_count("s1"), 0)
                self.assertEqual(store.load_session_snapshot("s1").reserved_monitor_pilots, 0)
                self.assertIsNone(store.current_view(sched.key).plan)

            # 重启全新 RuntimeStore：从已有 reply 恢复并一次性成功提交，不重复调用模型
            with RuntimeStore(
                db,
                profiles=self.profiles,
                fallback=FALLBACK,
                supported=self.profiles.keys(),
                rules=Rules(),
            ) as restarted:
                empty_model = ScriptedModel([])
                runtime2 = AgentRuntime(restarted, empty_model, self.tools, LiveClock())
                r1 = run_window(
                    runtime2,
                    restarted,
                    _DummyRadio(),
                    self._sched(1),
                    _DummyInput(lambda _r, plan, _rules: _fake_measured(plan, monitor_quality=3.0)),
                )
                self.assertEqual(empty_model.calls, 0)
                self.assertEqual(r1.decision, "monitored")
                self.assertEqual(restarted.accepted_count("s1"), 1)
                self.assertEqual(restarted.load_session_snapshot("s1").spent_monitor_pilots, 512)

    def test_four_crash_boundaries_idempotency_and_delayed_report_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "crash4.sqlite"
            # 先构建真实小模型库与合成 CSI 以验证 ReplayRadio.last_packet 跨崩溃恢复
            torch.manual_seed(3)
            models = {}
            for name, card in self.profiles.items():
                m = FeedbackModel(card.config).eval()
                m.profile_name = name
                m.profile_identity = card.identity
                models[name] = m
            grid = ((np.arange(64) - 32) * 312500.0).tolist()
            bank = SimpleNamespace(
                profiles=self.profiles, frequency_grid_hz=grid, load=models.__getitem__
            )
            rng = np.random.default_rng(7)
            clean1 = rng.normal(size=(16, 2, 32, 64)).astype(np.float32)
            clean2 = rng.normal(size=(16, 2, 32, 64)).astype(np.float32)
            pos = np.array([[i * 15.0, (i % 4) * 30.0, 1.5] for i in range(16)])
            delays = np.zeros(16, dtype=np.float64)

            in1 = WindowInputAdapter(
                parcel="parcel-0001",
                delayed=False,
                cap_bits=9000,
                pair_cap_bits=18000,
                rows=np.arange(0, 16),
                clean=clean1,
                delays=delays,
                positions=pos,
            )
            in2 = WindowInputAdapter(
                parcel="parcel-0001",
                delayed=True,
                cap_bits=9000,
                pair_cap_bits=18000,
                rows=np.arange(16, 32),
                clean=clean2,
                delays=delays,
                positions=pos,
            )

            # 崩溃点 1：after_model_reply（模型回复刚落盘即崩溃）
            def crash_at(target):
                def _hook(pt):
                    if pt == target:
                        raise SimulatedCrash(target)

                return _hook

            with self._new_store(
                db, mon_budget=1024, fault_hook=crash_at("after_model_reply")
            ) as st:
                rt = AgentRuntime(
                    st,
                    ScriptedModel([_tool_reply([("m1", "request_monitor", {})])]),
                    self.tools,
                    LiveClock(),
                )
                with self.assertRaises(SimulatedCrash):
                    run_window(rt, st, ReplayRadio(bank, 11, 0.01, 0.1), self._sched(1), in1)

            # 崩溃点 2：after_submit_commit（已原子受理并写入工具结果，测量前崩溃）
            with RuntimeStore(
                db,
                profiles=self.profiles,
                fallback=FALLBACK,
                supported=self.profiles.keys(),
                rules=Rules(),
                fault_hook=crash_at("after_submit_commit"),
            ) as st:
                no_call_model = ScriptedModel([])
                rt = AgentRuntime(st, no_call_model, self.tools, LiveClock())
                with self.assertRaises(SimulatedCrash):
                    run_window(rt, st, ReplayRadio(bank, 11, 0.01, 0.1), self._sched(1), in1)
                self.assertEqual(no_call_model.calls, 0)
                # 此时 restore_or_open 必须直接返回 WindowPlan，且 model_steps 已闭合 tool_results
                self.assertIsInstance(st.restore_or_open(self._sched(1)), WindowPlan)
                step1 = st.model_step("t1", 1, 1)
                self.assertTrue(step1.completed)
                # 重复以同一 op_id 提交不会二次扣费：从 operations 表取出原 op_id 并验证幂等返回
                ops = st.list_operations("s1")
                self.assertEqual(len(ops), 1)
                orig_op = ops[0]["operation_id"]
                replayed = st.submit(
                    orig_op,
                    Intent(DecisionKey("s1", 1, ops[0]["revision"]), "request_monitor", {}),
                    TraceClock(),
                    call_key=("t1", 1, 1, "m1"),
                )
                self.assertEqual(replayed.status, "accepted")
                self.assertEqual(st.load_session_snapshot("s1").reserved_monitor_pilots, 512)

            # 崩溃点 3：after_settle_before_event（结算刚提交，公共事件投递前崩溃）
            with RuntimeStore(
                db,
                profiles=self.profiles,
                fallback=FALLBACK,
                supported=self.profiles.keys(),
                rules=Rules(),
                fault_hook=crash_at("after_settle_before_event"),
            ) as st:
                # 在 settle 返回后、advance 投递前模拟崩溃：通过包装 runtime.advance 实现
                rt = AgentRuntime(st, ScriptedModel([]), self.tools, LiveClock())
                orig_advance = rt.advance

                def boom_on_settled(tid, ev):
                    if ev.kind == "measurement_settled":
                        raise SimulatedCrash("after_settle_before_event")
                    return orig_advance(tid, ev)

                rt.advance = boom_on_settled
                with self.assertRaises(SimulatedCrash):
                    run_window(rt, st, ReplayRadio(bank, 11, 0.01, 0.1), self._sched(1), in1)

            # 重启恢复窗口 1（补投公共事件、幂等返回）并运行窗口 2（先在测量后/结算前崩溃）
            with RuntimeStore(
                db,
                profiles=self.profiles,
                fallback=FALLBACK,
                supported=self.profiles.keys(),
                rules=Rules(),
                fault_hook=crash_at("before_settle_commit"),
            ) as st:
                rt = AgentRuntime(
                    st,
                    ScriptedModel([_tool_reply([("h2", "hold", {"reason": "done"})])]),
                    self.tools,
                    LiveClock(),
                )
                res1 = run_window(rt, st, ReplayRadio(bank, 11, 0.01, 0.1), self._sched(1), in1)
                self.assertEqual(res1.decision, "monitored")
                # 窗口 2 带着 delayed=True，在 before_settle_commit 崩溃
                with self.assertRaises(SimulatedCrash):
                    run_window(
                        rt, st, ReplayRadio(bank, 11, 0.01, 0.1), self._sched(2, delayed=True), in2
                    )

            # 崩溃点 4 后重启：用全新空 ReplayRadio(last_packet=None) 恢复窗口 2，仍丢弃迟到报告
            with RuntimeStore(
                db,
                profiles=self.profiles,
                fallback=FALLBACK,
                supported=self.profiles.keys(),
                rules=Rules(),
            ) as st:
                fresh_radio = ReplayRadio(bank, 11, 0.01, 0.1)
                self.assertIsNone(fresh_radio.last_packet)
                no_model = ScriptedModel([])
                rt = AgentRuntime(st, no_model, self.tools, LiveClock())
                res2 = run_window(rt, st, fresh_radio, self._sched(2, delayed=True), in2)
                self.assertEqual(no_model.calls, 0)
                self.assertEqual(res2.public_record["stale_reports_dropped"], 16)
                # 再次重跑窗口 2 完全幂等，不新增事件
                events_before = len(st.read_events("t1", limit=100))
                res2_again = run_window(rt, st, fresh_radio, self._sched(2, delayed=True), in2)
                self.assertEqual(res2_again.settlement_id, res2.settlement_id)
                self.assertEqual(len(st.read_events("t1", limit=100)), events_before)

    def test_frozen_schedule_and_case_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.sqlite"
            with self._new_store(db) as store:
                schedule = self._sched(1)
                store.restore_or_open(schedule)
                with self.assertRaisesRegex(ValueError, "frozen window"):
                    store.restore_or_open(replace(schedule, row_count=schedule.row_count + 1))
                with self.assertRaisesRegex(RuntimeError, "already open"):
                    self._new_store(db).close()
            with self._new_store(db) as store:
                self.assertIsInstance(store.restore_or_open(schedule), Snapshot)

    def test_stale_revision_and_admission_deadline_rejection(self):
        with self._new_store(":memory:") as store:
            sched = self._sched(1)
            snap = store.restore_or_open(sched)
            # 过期 revision
            bad_rev = store.submit(
                "op-stale-rev",
                Intent(DecisionKey("s1", 1, snap.key.revision - 1), "hold", {"reason": "old"}),
                TraceClock({(1, 1): 10}),
                call_key=("t1", 1, 1, "c1"),
            )
            self.assertEqual(bad_rev.status, "stale")
            self.assertEqual(bad_rev.reason, "revision_mismatch")
            # 超出窗口时限
            late = store.submit(
                "op-late",
                Intent(snap.key, "hold", {"reason": "late"}),
                TraceClock({(1, 1): snap.deadline_ms + 50}),
                call_key=("t1", 1, 1, "c2"),
            )
            self.assertEqual(late.status, "stale")
            self.assertEqual(late.reason, "deadline_exceeded")
            self.assertEqual(store.accepted_count("s1"), 0)

    def test_expired_window_after_restart_has_replayable_terminal_step(self):
        model = ScriptedModel([])
        schedule = self._sched(1)
        input_ = _DummyInput(lambda _r, p, _ru: _fake_measured(p))
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "expired.sqlite"
            with self._new_store(db) as store:
                with patch("src.LCMAgent.agent.storage.time.time", return_value=0):
                    store.restore_or_open(schedule)
            with self._new_store(db) as store:
                result = run_window(
                    AgentRuntime(store, model, self.tools, LiveClock()),
                    store, _DummyRadio(), schedule, input_,
                )
                steps = export_step_records(store.all_model_steps("t1"))
        self.assertEqual(model.calls, 0)
        self.assertEqual(steps[0]["status"], "window_deadline_exceeded")
        reader = TraceReader(steps)
        with self._new_store(":memory:") as store:
            repeated = run_window(
                AgentRuntime(store, TraceModel(reader), self.tools, TraceClock()),
                store, _DummyRadio(), schedule, input_,
            )
            reader.verify_fully_consumed()
            self.assertEqual(result, repeated)

    def test_per_case_transport_isolation_and_late_reply_fence(self):
        cfg = AgentEndpointConfig(
            endpoint="http://127.0.0.1:9999/v1/chat/completions",
            model="mock-gpt",
            key="secret-token",
            timeout=5.0,
            token_field="max_completion_tokens",
        )
        req = build_request(
            cfg.model,
            [{"role": "user", "content": "hi"}],
            [],
            max_output_tokens=256,
            token_field=cfg.token_field,
        )
        self.assertEqual(req["max_completion_tokens"], 256)
        self.assertNotIn("max_tokens", req)
        with self.assertRaises(ValueError):
            build_request(cfg.model, [], [], max_output_tokens=64, token_field="bad_field")
        with self.assertRaises(ValueError):
            parse_tool_reply(
                {
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "tool_calls": [
                                    {"id": "dup", "function": {"name": "hold", "arguments": "{}"}},
                                    {"id": "dup", "function": {"name": "hold", "arguments": "{}"}},
                                ],
                            },
                        }
                    ]
                }
            )

        release_a = threading.Event()
        entered_a = threading.Event()

        def slow_a(_body, _timeout_s, _cancel):
            entered_a.set()
            release_a.wait(timeout=2.0)
            return {
                "model": "mock-gpt",
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {"id": "late", "function": {"name": "hold", "arguments": "{}"}}
                            ],
                        },
                    }
                ],
            }

        def fast_b(_body, _timeout_s, _cancel):
            return {
                "model": "mock-gpt",
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {"id": "ok_b", "function": {"name": "hold", "arguments": "{}"}}
                            ],
                        },
                    }
                ],
            }

        client_a = NativeClient(cfg, case_id="case-A", transport=slow_a)
        client_b = NativeClient(cfg, case_id="case-B", transport=fast_b)
        try:
            r_a1 = client_a.generate([], [], timeout_ms=40, max_output_tokens=64)
            self.assertEqual(r_a1.status, "call_timeout")
            self.assertTrue(entered_a.is_set())

            # case-A 立即重调得到 transport_busy_timeout，不阻塞且隔离
            r_a2 = client_a.generate([], [], timeout_ms=40, max_output_tokens=64)
            self.assertEqual(r_a2.status, "transport_busy_timeout")

            # case-B 完全不受 case-A 堵塞影响
            r_b = client_b.generate([], [], timeout_ms=500, max_output_tokens=64)
            self.assertEqual(r_b.status, "ok")
            self.assertEqual(r_b.calls[0].id, "ok_b")

            # 释放 case-A 迟到线程：迟到结果被丢弃计数，不污染状态
            release_a.set()
            # 等待后台线程完成丢弃
            for _ in range(50):
                if client_a.late_replies_dropped >= 1 and not client_a._busy:
                    break
                threading.Event().wait(0.01)
            self.assertEqual(client_a.late_replies_dropped, 1)
            r_a3 = client_a.generate([], [], timeout_ms=500, max_output_tokens=64)
            self.assertEqual(r_a3.status, "ok")
        finally:
            release_a.set()
            client_a.close()
            client_b.close()

    def test_context_budget_compaction_and_rollback_invalidation_preserves_raw(self):
        with self._new_store(":memory:") as store:
            sched1 = self._sched(1, region="r1")
            snap1 = store.restore_or_open(sched1)
            exposed = self.tools.definitions_for(snap1)

            # 硬预算极小时必须抛出 ContextBudgetExceeded，且 runtime 安全降级为 default_service
            tiny_budget = BudgetConfig(model_tokens=300, output_reserve=200, safety_margin=50)
            with self.assertRaises(ContextBudgetExceeded):
                build_context(
                    store.load_thread("t1"),
                    snap1,
                    [],
                    [],
                    [],
                    exposed,
                    tiny_budget,
                )

            rt = AgentRuntime(store, ScriptedModel([]), self.tools, LiveClock(), tiny_budget)
            wait = rt.advance("t1", sched1.decision_event(snap1))
            self.assertEqual(wait.reason, "context_budget_exceeded")
            self.assertEqual(
                store.current_view(sched1.key).plan.window.reason, "context_budget_exceeded"
            )

        # 验证回退保留原始首测区间、区分 reject/inconclusive/rolled_back 且按协议顺序装配
        evidence_rows = [
            {
                "evidence_id": "e1",
                "window_id": 1,
                "region": "r1",
                "purpose": "validate",
                "active": WEAK,
                "active_version": WEAK + "-v1",
                "peer": STRONG,
                "peer_version": STRONG + "-v1",
                "initial_status": "reject",
                "final_status": "settled",
                "positive_valid": False,
                "gain_low": -0.05,
                "gain_high": 0.01,
                "monitor_quality": None,
                "monitor_requested": False,
            },
            {
                "evidence_id": "e2",
                "window_id": 2,
                "region": "r1",
                "purpose": "validate",
                "active": WEAK,
                "active_version": WEAK + "-v1",
                "peer": EG4,
                "peer_version": EG4 + "-v1",
                "initial_status": "inconclusive",
                "final_status": "settled",
                "positive_valid": False,
                "gain_low": -0.01,
                "gain_high": 0.05,
                "monitor_quality": None,
                "monitor_requested": False,
            },
            {
                "evidence_id": "e3",
                "window_id": 3,
                "region": "r1",
                "purpose": "validate",
                "active": WEAK,
                "active_version": WEAK + "-v1",
                "peer": EG4,
                "peer_version": EG4 + "-v1",
                "initial_status": "prepare",
                "final_status": "rolled_back",
                "positive_valid": False,
                "gain_low": 0.06,
                "gain_high": 0.14,
                "monitor_quality": None,
                "monitor_requested": False,
            },
        ]
        summary = compact_history(
            evidence_rows, through_window=3, invalidation_seq=1, skill_digest=None
        )
        self.assertEqual(summary["counts"]["rejected"], 1)
        self.assertEqual(summary["counts"]["inconclusive"], 1)
        self.assertEqual(summary["counts"]["rolled_back"], 1)
        self.assertEqual(summary["counts"]["confirmed"], 0)
        e3 = next(e for e in summary["entries"] if e["evidence_id"] == "e3")
        self.assertEqual(e3["gain_interval"], [0.06, 0.14])
        self.assertEqual(e3["final_status"], "rolled_back")
        self.assertFalse(e3["positive_valid"])

        with self._new_store(":memory:") as store:
            snap = store.restore_or_open(self._sched(1))
            # 保存一份旧 invalidation_seq=0 的缓存摘要，再把 invalidation_seq 视为 1 验证自动重算
            store.save_summary(
                "t1",
                {
                    "through_window": 3,
                    "invalidation_seq": 0,
                    "skill_digest": None,
                    "counts": {},
                    "omitted_entries": 0,
                    "entries": [],
                },
            )
            state_old = store.load_thread("t1")
            state_invalidated = SimpleNamespace(**{**asdict(state_old), "invalidation_seq": 1})
            built = build_context(
                state_invalidated,
                snap,
                [{"seq": 1, "kind": "decision_opened", "payload": {"window_id": 1}}],
                evidence_rows,
                [],
                self.tools.definitions_for(snap),
                BudgetConfig(),
            )
            self.assertTrue(built.summary_rebuilt)
            # 验证顺序：system -> history_summary -> recent_events -> decision_snapshot
            kinds = [
                json.loads(m["content"])["kind"] for m in built.messages if m["role"] == "user"
            ]
            self.assertEqual(kinds, ["history_summary", "recent_events", "decision_snapshot"])

    def test_skill_loading_next_step_and_memory_promotion_and_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            # 1) Skill 发现、下步生效、防篡改校验
            skills_copy = tmp_root / "skills"
            shutil.copytree(DEFAULT_SKILLS_ROOT, skills_copy)
            manifest = SkillManifest.discover(skills_copy)
            self.assertIn("csi-feedback-lcm", manifest.names())

            with self._new_store(":memory:") as store:
                model = ScriptedModel(
                    [
                        _tool_reply([("sk1", "load_skill", {"name": "csi-feedback-lcm"})]),
                        _tool_reply([("h1", "hold", {"reason": "followed_skill"})]),
                    ]
                )
                rt = AgentRuntime(store, model, self.tools, LiveClock(), skills=manifest)
                run_window(
                    rt,
                    store,
                    _DummyRadio(),
                    self._sched(1),
                    _DummyInput(lambda _r, plan, _rules: _fake_measured(plan)),
                )
                sys_step1 = model.seen_requests[0][0][0]["content"]
                sys_step2 = model.seen_requests[1][0][0]["content"]
                self.assertNotIn("Active skill (csi-feedback-lcm", sys_step1)
                self.assertIn("Active skill (csi-feedback-lcm", sys_step2)

            # 篡改 SKILL.md 内容后再次加载必须报哈希不一致
            skill_md = skills_copy / "csi-feedback-lcm" / "SKILL.md"
            skill_md.write_text(
                skill_md.read_text(encoding="utf-8") + "\ntampered", encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                manifest.load("csi-feedback-lcm")

            # 2) 离线晋升区分确认和回退，同一地块的重复记录按一份计算。
            rules = Rules(probe_windows=8)
            proto_sha = measurement_protocol_digest(rules)
            rows = []
            for idx, reg in enumerate(("rA", "rB"), 1):
                db_p = tmp_root / f"dev_{idx}.sqlite"
                with self._new_store(db_p, rules=rules) as st:
                    st.init_meta(
                        {
                            "schema_version": 1,
                            "suite": "dev",
                            "case_id": f"dev-{idx}",
                            "frequency_grid_sha256": self.grid_sha,
                            "measurement_protocol_sha256": proto_sha,
                        }
                    )
                    # w1 validate STRONG -> prepare, w2 postcheck -> confirm
                    # w3 (new region) validate EG4 -> prepare, w4 postcheck -> rollback
                    m = ScriptedModel(
                        [
                            _tool_reply([("p1", "request_probe", {"candidate_ref": STRONG})]),
                            _tool_reply([("p2", "request_probe", {"candidate_ref": EG4})]),
                        ]
                    )
                    rt = AgentRuntime(st, m, self.tools, LiveClock())
                    rd = _DummyRadio()
                    run_window(
                        rt,
                        st,
                        rd,
                        self._sched(1, region=f"{reg}-1"),
                        _DummyInput(
                            lambda _r, p, _ru: _fake_measured(p, low=0.09, high=0.14, blocks=5)
                        ),
                    )
                    run_window(
                        rt,
                        st,
                        rd,
                        self._sched(2, region=f"{reg}-1"),
                        _DummyInput(
                            lambda _r, p, _ru: _fake_measured(p, low=0.01, high=0.08, blocks=5)
                        ),
                    )
                    run_window(
                        rt,
                        st,
                        rd,
                        self._sched(3, region=f"{reg}-2"),
                        _DummyInput(
                            lambda _r, p, _ru: _fake_measured(p, low=0.07, high=0.12, blocks=5)
                        ),
                    )
                    run_window(
                        rt,
                        st,
                        rd,
                        self._sched(4, region=f"{reg}-2"),
                        _DummyInput(
                            lambda _r, p, _ru: _fake_measured(p, low=-0.09, high=-0.03, blocks=5)
                        ),
                    )

                    for row in st.all_thread_evidence("t1"):
                        if row["purpose"] == "validate":
                            rows.append(dict(
                                **row, parcel=reg, source_id=row["evidence_id"],
                                measurement_protocol_sha256=proto_sha,
                                budget_tier=make_budget_tier(9000, 18000),
                            ))

            out_snap = tmp_root / "memory.json"
            promoted = promote_memory(
                rows * 2,
                namespace="ns-dev",
                frequency_grid_sha256=self.grid_sha,
                out_path=out_snap,
                min_regions=2,
                min_blocks=8,
                expires_at="2027-01-01",
            )
            loaded = MemorySnapshot.load(out_snap)
            self.assertEqual(loaded.snapshot_id, promoted.snapshot_id)

            # STRONG (from WEAK) 晋升为 confirmed；EG4 (from STRONG) 只晋升为 rolled_back
            scope_weak = MemoryScope(
                namespace="ns-dev",
                frequency_grid_sha256=self.grid_sha,
                measurement_protocol_sha256=proto_sha,
                active_version=WEAK + "-v1",
                admissible_versions=frozenset({STRONG + "-v1", EG4 + "-v1"}),
                budget_tier=make_budget_tier(9000, 18000),
                as_of="2026-12-04",
            )
            hits_weak = loaded.search(scope_weak)
            self.assertEqual(len(hits_weak), 1)
            self.assertEqual(hits_weak[0]["outcome"], "confirmed")
            self.assertEqual(hits_weak[0]["candidate_version"], STRONG + "-v1")

            scope_strong = MemoryScope(
                namespace="ns-dev",
                frequency_grid_sha256=self.grid_sha,
                measurement_protocol_sha256=proto_sha,
                active_version=STRONG + "-v1",
                admissible_versions=frozenset({EG4 + "-v1"}),
                budget_tier=make_budget_tier(9000, 18000),
                as_of="2026-12-04",
            )
            hits_strong = loaded.search(scope_strong)
            self.assertEqual(len(hits_strong), 1)
            self.assertEqual(hits_strong[0]["outcome"], "rolled_back")
            self.assertEqual(loaded.search(scope_strong, outcome="confirmed"), [])

            # 作用域失配（不同预算档 / 过期 / 不在 admissible_versions / revoked）一律返回空
            bad_tier = MemoryScope(**{**asdict(scope_weak), "budget_tier": "cap16_pair32"})
            expired = MemoryScope(**{**asdict(scope_weak), "as_of": "2028-01-01"})
            self.assertEqual(loaded.search(bad_tier), [])
            self.assertEqual(loaded.search(expired), [])

            self.assertTrue(all(entry.source_parcels == ("rA", "rB") for entry in loaded.entries))
            self.assertTrue(all(entry.total_blocks == 10 for entry in loaded.entries))
            single_region = [row for row in rows if row["parcel"] == "rA"]
            self.assertFalse(promote_memory(
                single_region * 3, namespace="ns-dev", frequency_grid_sha256=self.grid_sha,
            ).entries)
            positive = next(row for row in rows if row["final_status"] == "confirmed")
            contradictory = dict(positive, final_status="rolled_back", positive_valid=False)
            mixed = promote_memory(
                [*rows, contradictory], namespace="ns-dev", frequency_grid_sha256=self.grid_sha,
            )
            self.assertEqual(mixed.search(scope_weak, outcome="confirmed"), [])


class TestAgentEndToEndCLIAndBenchmark(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.manual_seed(17)
        torch.set_num_threads(1)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmp.name)
        cls.grid = ((np.arange(64) - 32) * 312500.0).tolist()
        np.savez(cls.base / "association.npz", frequencies_hz=cls.grid)
        cls.side = cls.base / "parcels" / "parcel-0015"
        cls.side.mkdir(parents=True)
        xy = np.array(
            [
                [x * 25 + i * 5, y * 25 + 2, 1.5]
                for x in range(8)
                for y in range(8)
                for i in range(4)
            ]
        )
        n = len(xy)
        np.savez(
            cls.side / "ue.npz",
            ue_indices=np.arange(n),
            feedback_usable=np.ones(n, dtype=bool),
            ue_positions_m=xy,
            tau_ref_s=np.zeros(n),
        )
        np.save(
            cls.side / "csi.npy",
            np.random.default_rng(99).normal(size=(n, 2, 32, 64)).astype(np.float32),
        )
        profiles = _make_mock_profiles()
        models = {}
        for name, card in profiles.items():
            model = FeedbackModel(card.config).eval()
            model.profile_name = name
            model.profile_identity = card.identity
            models[name] = model
        cls.bank = SimpleNamespace(
            profiles=profiles, frequency_grid_hz=cls.grid, load=models.__getitem__
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_cli_bank_replay_rule_agent_and_resume(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            scenario = {
                "fallback": FALLBACK,
                "window_size": 16,
                "seed": 42,
                "rules": {"probe_windows": 4},
                "segments": [
                    {
                        "csi": str(self.side / "csi.npy"),
                        "windows": 3,
                        "cap_bits": 9000,
                        "pair_cap_bits": 18000,
                        "ack": True,
                        "deliver_delayed_report": True,
                    }
                ],
            }
            scen_path = root / "scenario.json"
            scen_path.write_text(json.dumps(scenario), encoding="utf-8")
            state_path = root / "cli.sqlite"
            out1 = root / "out1.json"
            out2 = root / "out2.json"
            with patch("src.LCMAgent.__main__.Bank.discover", return_value=self.bank):
                rc1 = cli_main(
                    [
                        "bank-replay",
                        "--bank",
                        "-",
                        "--scenario",
                        str(scen_path),
                        "--output",
                        str(out1),
                        "--policy",
                        "rule-agent",
                        "--agent-state",
                        str(state_path),
                    ]
                )
                self.assertEqual(rc1, 0)
                rc2 = cli_main(
                    [
                        "bank-replay",
                        "--bank",
                        "-",
                        "--scenario",
                        str(scen_path),
                        "--output",
                        str(out2),
                        "--policy",
                        "rule-agent",
                        "--agent-state",
                        str(state_path),
                        "--resume-agent",
                    ]
                )
                self.assertEqual(rc2, 0)
            r1 = json.loads(out1.read_text(encoding="utf-8"))
            r2 = json.loads(out2.read_text(encoding="utf-8"))
            self.assertEqual(r1["agent_trace_schema"], 1)
            self.assertEqual(r1["events"], r2["events"])
            self.assertEqual(r1["model_steps"], r2["model_steps"])
            # 第 2、3 窗应准确丢弃迟到报告
            self.assertEqual(r1["events"][1]["stale_reports_dropped"], 16)

    def test_benchmark_agent_e2e_offline_audit_without_db_or_memory_and_tamper_rejection(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            plan_dir = root / "plan"
            prepare(self.base, "dev", plan_dir, parcels=[15])

            # 构建一份冻结只读记忆快照（之后会被删除以验证零外部文件离线审计！）
            grid_sha = frequency_grid_digest(self.grid)
            proto_sha = measurement_protocol_digest(Rules(probe_windows=8))
            mem_entry = MemoryEntry(
                entry_id="mem-entry-001",
                namespace="dev-bench",
                frequency_grid_sha256=grid_sha,
                measurement_protocol_sha256=proto_sha,
                active_version=FALLBACK + "-v1",
                candidate_version=EG4 + "-v1",
                budget_tier=make_budget_tier(9000, 18000),
                outcome="confirmed",
                regions_count=2,
                total_blocks=10,
                mean_gain_low=0.05,
                mean_gain_high=0.12,
                source_evidence_ids=("ev-a", "ev-b"),
            )
            mem_snap = MemorySnapshot("mem-bench-v1", "dev-bench", (mem_entry,))
            mem_path = root / "memory_snapshot.json"
            write_json(mem_path, mem_snap.to_dict())

            # 1) rule-agent 同工具对照运行
            rule_out = root / "rule-agent.json"
            rule_state = root / "rule-state"
            rule_res = benchmark_run(
                plan_dir,
                self.bank,
                "rule-agent",
                rule_out,
                label="rule-agent",
                agent_state=rule_state,
            )
            self.assertEqual(rule_res["agent_trace_schema"], 1)
            self.assertEqual(len(list(rule_state.glob("*.sqlite"))), len(rule_res["cases"]))

            # 2) llm-agent-live 演练 list_candidates/load_skill/search_memory -> monitor -> probe
            def mock_client_factory(case_id):
                class _ToolAgentClient:
                    def __init__(self):
                        self.loaded_skill = False

                    def generate(self, messages, tools, *, timeout_ms, max_output_tokens):
                        snap = next(
                            json.loads(m["content"])
                            for m in reversed(messages)
                            if m["role"] == "user"
                            and json.loads(m["content"]).get("kind") == "decision_snapshot"
                        )
                        exposed = {t["function"]["name"] for t in tools}
                        wid = snap["window_id"]
                        # 检查本窗已经调用过哪些工具
                        called_in_win = []
                        for m in messages:
                            if m["role"] == "assistant" and m.get("tool_calls"):
                                called_in_win.extend(
                                    tc["function"]["name"] for tc in m["tool_calls"]
                                )
                        if not called_in_win and "list_candidates" in exposed:
                            calls = [
                                (f"{case_id}_w{wid}_lc", "list_candidates", {"limit": 4}),
                                (f"{case_id}_w{wid}_sm", "search_memory", {"limit": 3}),
                            ]
                            if not self.loaded_skill and "load_skill" in exposed:
                                calls.append(
                                    (
                                        f"{case_id}_w{wid}_sk",
                                        "load_skill",
                                        {"name": "csi-feedback-lcm"},
                                    )
                                )
                                self.loaded_skill = True
                            return _tool_reply(calls)

                        latest_mon = snap["projection"]["latest_monitor"]
                        if latest_mon is None and "request_monitor" in exposed:
                            return _tool_reply([(f"{case_id}_w{wid}_mon", "request_monitor", {})])
                        if "request_probe" in exposed and snap["candidate_count"] > 0:
                            return _tool_reply(
                                [
                                    (
                                        f"{case_id}_w{wid}_prb",
                                        "request_probe",
                                        {"candidate_ref": "c1"},
                                    )
                                ]
                            )
                        return _tool_reply(
                            [(f"{case_id}_w{wid}_hld", "hold", {"reason": "agent_done"})]
                        )

                    def close(self):
                        return None

                return _ToolAgentClient()

            live_out = root / "llm-agent-live.json"
            live_trace = root / "llm-agent.trace.json"
            live_state = root / "live-state"
            live_res = benchmark_run(
                plan_dir,
                self.bank,
                "llm-agent-live",
                live_out,
                label="llm-agent-live",
                trace=live_trace,
                agent_state=live_state,
                memory_snapshot=mem_path,
                client_factory=mock_client_factory,
            )
            # 确认至少发生了在役监测窗口且计费为 N * 8 * 4
            mon_events = [
                e
                for c in live_res["cases"]
                for st in c["stations"]
                for e in st["events"]
                if e["monitor_requested"]
            ]
            self.assertTrue(mon_events)
            self.assertTrue(all(e["monitor_pilot_symbols"] == 16 * 8 * 4 for e in mon_events))
            self.assertTrue(all(e["shadow_bits"] == 0 for e in mon_events))

            # 3) 删除 SQLite 状态目录与外部 memory_snapshot.json，验证断网零外部文件回放与评分！
            shutil.rmtree(live_state)
            shutil.rmtree(rule_state)
            mem_path.unlink()

            replay_out = root / "llm-agent-replay.json"
            replay_state = root / "replay-state"
            replay_res = benchmark_run(
                plan_dir,
                self.bank,
                "llm-agent-replay",
                replay_out,
                label="llm-agent-replay",
                trace=live_trace,
                agent_state=replay_state,
            )
            self.assertEqual(live_res["cases"], replay_res["cases"])
            resumed = benchmark_run(
                plan_dir, self.bank, "llm-agent-replay", root / "resumed.json",
                trace=live_trace, agent_state=replay_state, resume_agent=True,
            )
            self.assertEqual(live_res["cases"], resumed["cases"])

            scores_dir = root / "scores"
            scored = benchmark_score(
                plan_dir,
                self.bank,
                [rule_out, live_out, replay_out],
                scores_dir,
            )
            live_run_score = scored["runs"]["llm-agent-live"]
            self.assertGreater(
                sum(v["monitor_pilot_symbols"] for v in live_run_score["by_condition"].values()),
                0,
            )
            self.assertGreater(
                sum(v["monitor_windows"] for v in live_run_score["by_condition"].values()),
                0,
            )

            cmp_out = root / "compare.json"
            cmp_res = compare(scores_dir, "llm-agent-live", "rule-agent", cmp_out)
            self.assertIn("monitor_pilot_symbols", cmp_res["cost_intervals"])
            self.assertIn("monitor_pilot_diff", cmp_res["paired"][0])

            # 4) 1-bit 篡改拒绝检验：监测导频篡改、非配对窗影子比特篡改、trace 散列篡改
            tampered_mon = deepcopy(live_res)
            for c in tampered_mon["cases"]:
                for st in c["stations"]:
                    for e in st["events"]:
                        if e["monitor_requested"]:
                            e["monitor_pilot_symbols"] -= 1
                            break
                    else:
                        continue
                    break
                else:
                    continue
                break
            bad_mon_path = root / "bad_mon.json"
            write_json(bad_mon_path, tampered_mon)
            with self.assertRaises(ValueError):
                benchmark_score(plan_dir, self.bank, [bad_mon_path], root / "bad_mon_score")

            tampered_shadow = deepcopy(rule_res)
            for c in tampered_shadow["cases"]:
                for st in c["stations"]:
                    for e in st["events"]:
                        if e["peer"] is None:
                            e["shadow_bits"] = 1
                            break
                    else:
                        continue
                    break
                else:
                    continue
                break
            bad_shadow_path = root / "bad_shadow.json"
            write_json(bad_shadow_path, tampered_shadow)
            with self.assertRaises(ValueError):
                benchmark_score(plan_dir, self.bank, [bad_shadow_path], root / "bad_shadow_score")

            # 篡改 trace 中的 1 位 request_sha256
            trace_obj = read_json(live_trace)
            first_case_id = live_res["cases"][0]["id"]
            old_sha = trace_obj["cases"][first_case_id][0]["request_sha256"]
            flipped = ("0" if old_sha[0] != "0" else "1") + old_sha[1:]
            trace_obj["cases"][first_case_id][0]["request_sha256"] = flipped
            bad_trace_path = root / "bad_trace.json"
            write_json(bad_trace_path, trace_obj)
            tampered_live = deepcopy(live_res)
            tampered_live["trace_path"] = bad_trace_path.name
            from ..benchmark.artifacts import digest

            tampered_live["trace_digest"] = digest(trace_obj)
            bad_live_path = root / "bad_live.json"
            write_json(bad_live_path, tampered_live)
            with self.assertRaisesRegex(ValueError, "request digest mismatch"):
                benchmark_score(plan_dir, self.bank, [bad_live_path], root / "bad_live_score")

            # 校验录制查询值本身。重新计算外层摘要也不能绕过工具结果复验。
            forged = read_json(live_trace)
            first_read = next(
                read for steps in forged["cases"].values() for step in steps
                for read in step["tool_reads"].values() if read["name"] == "list_candidates"
            )
            first_read["result"]["forged"] = True
            forged_trace = root / "forged.trace.json"
            write_json(forged_trace, forged)
            with self.assertRaisesRegex(ValueError, "offline recomputation"):
                benchmark_run(plan_dir, self.bank, "llm-agent-replay", root / "forged.json",
                              trace=forged_trace)

    def test_native_client_real_http_and_cli_llm_agent_live_replay(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        received_bodies = []

        class _NativeToolHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received_bodies.append(body)
                reply = {
                    "model": "local-mock-tools",
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": f"http_call_{len(received_bodies)}",
                                        "type": "function",
                                        "function": {
                                            "name": "hold",
                                            "arguments": json.dumps({"reason": "http_hold"}),
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                }
                raw = json.dumps(reply).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                return None

        server = ThreadingHTTPServer(("127.0.0.1", 0), _NativeToolHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            with tempfile.TemporaryDirectory() as d:
                root = Path(d)
                env_file = root / ".env"
                env_file.write_text(
                    f"base_url=http://127.0.0.1:{port}\n"
                    f"api_key=test-secret\n"
                    f"model=local-mock-tools\n"
                    f"token_field=max_completion_tokens\n",
                    encoding="utf-8",
                )
                scenario = {
                    "fallback": FALLBACK,
                    "window_size": 16,
                    "seed": 42,
                    "segments": [
                        {
                            "csi": str(self.side / "csi.npy"),
                            "windows": 2,
                            "cap_bits": 9000,
                            "pair_cap_bits": 18000,
                            "ack": True,
                        }
                    ],
                }
                scen_path = root / "scen.json"
                scen_path.write_text(json.dumps(scenario), encoding="utf-8")
                trace_path = root / "agent.trace.json"
                live_out = root / "live.json"
                rep_out = root / "replay.json"
                with patch("src.LCMAgent.__main__.Bank.discover", return_value=self.bank):
                    rc_live = cli_main(
                        [
                            "bank-replay",
                            "--bank",
                            "-",
                            "--scenario",
                            str(scen_path),
                            "--output",
                            str(live_out),
                            "--policy",
                            "llm-agent-live",
                            "--env-file",
                            str(env_file),
                            "--policy-trace",
                            str(trace_path),
                        ]
                    )
                    self.assertEqual(rc_live, 0)
                    rc_rep = cli_main(
                        [
                            "bank-replay",
                            "--bank",
                            "-",
                            "--scenario",
                            str(scen_path),
                            "--output",
                            str(rep_out),
                            "--policy",
                            "llm-agent-replay",
                            "--policy-trace",
                            str(trace_path),
                        ]
                    )
                    self.assertEqual(rc_rep, 0)

                self.assertEqual(len(received_bodies), 1)
                self.assertIn("max_completion_tokens", received_bodies[0])
                self.assertNotIn("max_tokens", received_bodies[0])
                self.assertEqual(received_bodies[0]["tool_choice"], "auto")
                live_doc = json.loads(live_out.read_text(encoding="utf-8"))
                rep_doc = json.loads(rep_out.read_text(encoding="utf-8"))
                self.assertEqual(live_doc["events"], rep_doc["events"])
                self.assertEqual(live_doc["model_steps"], rep_doc["model_steps"])
                self.assertNotIn("test-secret", trace_path.read_text(encoding="utf-8"))
        finally:
            server.shutdown()
            server.server_close()

    def test_benchmark_cli_agent_flags_validation_and_resume(self):
        from ..benchmark.__main__ import main as bench_main

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            plan_dir = root / "plan"
            prepare(self.base, "dev", plan_dir, parcels=[15])
            state_dir = root / "state"
            out1 = root / "run1.json"
            out2 = root / "run2.json"
            with patch("src.LCMAgent.benchmark.__main__.Bank.discover", return_value=self.bank):
                # 旧策略禁止传 --agent-state
                self.assertEqual(
                    bench_main(
                        [
                            "run",
                            "--plan",
                            str(plan_dir),
                            "--bank",
                            "-",
                            "--policy",
                            "hold",
                            "--agent-state",
                            str(state_dir),
                            "--out",
                            str(root / "bad.json"),
                        ]
                    ),
                    2,
                )
                # --resume-agent 缺少 --agent-state 拒绝
                self.assertEqual(
                    bench_main(
                        [
                            "run",
                            "--plan",
                            str(plan_dir),
                            "--bank",
                            "-",
                            "--policy",
                            "rule-agent",
                            "--resume-agent",
                            "--out",
                            str(root / "bad2.json"),
                        ]
                    ),
                    2,
                )
                # 正常跑 rule-agent + --resume-agent
                self.assertEqual(
                    bench_main(
                        [
                            "run",
                            "--plan",
                            str(plan_dir),
                            "--bank",
                            "-",
                            "--policy",
                            "rule-agent",
                            "--agent-state",
                            str(state_dir),
                            "--out",
                            str(out1),
                        ]
                    ),
                    0,
                )
                self.assertEqual(
                    bench_main(
                        [
                            "run",
                            "--plan",
                            str(plan_dir),
                            "--bank",
                            "-",
                            "--policy",
                            "rule-agent",
                            "--agent-state",
                            str(state_dir),
                            "--resume-agent",
                            "--out",
                            str(out2),
                        ]
                    ),
                    0,
                )
                memory = root / "memory.json"
                self.assertEqual(bench_main([
                    "promote-memory", "--plan", str(plan_dir), "--bank", "-",
                    "--runs", str(out1), "--out", str(memory),
                    "--min-regions", "1", "--min-blocks", "1",
                ]), 0)
                for entry in MemorySnapshot.load(memory).entries:
                    self.assertEqual(entry.source_parcels, ("parcel-0015",))
            self.assertEqual(read_json(out1)["cases"], read_json(out2)["cases"])


if __name__ == "__main__":
    unittest.main()
