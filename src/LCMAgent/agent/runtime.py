"""窗内多步工具调用，跨窗口由结算结果唤醒。"""

from dataclasses import asdict, dataclass, replace

from ..policies.llm import canonical
from .context import active_skill, build
from .storage import Journal
from .tools import dispatch


DEFAULT_LIMITS = dict(steps=4, window_ms=60000, output_tokens=512,
                      context_tokens=16384, safety_tokens=256)


@dataclass(frozen=True)
class Schedule:
    index: int
    region: str
    cap: int
    pair_cap: int
    rows: int
    ack: bool = True
    link_bad: bool = False
    delayed: bool = False
    allow_probe: bool = True


class Runtime:
    def __init__(self, journal: Journal, make_session, radio, model, skills, memory, scope,
                 limits=None):
        self.journal, self.make_session, self.radio, self.model = journal, make_session, radio, model
        self.skills, self.memory, self.scope = skills, memory, scope
        self.limits = dict(DEFAULT_LIMITS if limits is None else limits)

    def open(self, schedule):
        j, index = self.journal, schedule.index
        with j.transaction():
            saved = j.window(index)
            if saved is not None:
                if saved["schedule"] != asdict(schedule):
                    raise ValueError("冻结窗口与数据库不同")
                return saved
            previous = j.previous(index)
            session = self.make_session()
            if previous is not None:
                session.load(previous["state"])
            pending = session.pending if schedule.ack else None
            snapshot = session.open(
                region=schedule.region, cap=schedule.cap, pair_cap=schedule.pair_cap,
                ack=schedule.ack, link_bad=schedule.link_bad, rows=schedule.rows,
                allow_probe=schedule.allow_probe,
            )
            if session.index != index:
                raise ValueError("窗口序号不一致")
            phase = "deciding" if snapshot is not None else "admitted"
            j.db.execute("INSERT INTO windows VALUES (?,?,?,?,?,NULL,NULL)",
                         (index, canonical(asdict(schedule)), phase, canonical(session.dump()),
                          canonical(snapshot) if snapshot is not None else None))
            # 票据在前置变换中消费，保留实际提交给会话的 ACK。
            if snapshot is not None:
                snapshot["ack"] = asdict(pending) if pending else None
                j.db.execute("UPDATE windows SET snapshot=? WHERE id=?", (canonical(snapshot), index))
            else:
                j.db.execute("UPDATE windows SET result=? WHERE id=?",
                             (canonical(dict(ack=asdict(pending) if pending else None)), index))
            return j.window(index)

    def close_default(self, index, reason):
        j = self.journal
        with j.transaction():
            current = j.window(index)
            if current["phase"] != "deciding":
                return
            session = self.make_session().load(current["state"])
            if session.open_window.reason == "hold":
                session.open_window = replace(session.open_window, reason=reason)
            receipt = dict(status=reason, window=index)
            j.db.execute("INSERT INTO decisions VALUES (?,NULL,NULL,?)", (index, canonical(receipt)))
            j.db.execute("UPDATE windows SET phase='admitted', state=? WHERE id=?",
                         (canonical(session.dump()), index))

    def decide(self, index, current):
        j, snapshot = self.journal, current["snapshot"]
        if current["phase"] != "deciding":
            return
        for step in range(self.limits["steps"]):
            stored = j.steps(index)
            previous = stored[:step]
            elapsed = sum(s["reply"]["elapsed_ms"] for s in previous if s["reply"])
            if elapsed >= self.limits["window_ms"]:
                self.close_default(index, "model_timeout")
                return
            if len(stored) == step:
                request = build(snapshot, j.evidence(index), previous, self.skills,
                                active_skill(j, index), self.limits, elapsed)
                if request is None:
                    self.close_default(index, "context_budget_exceeded")
                    return
                with j.transaction():
                    j.reserve_step(index, step, request)
                stored = j.steps(index)
            record = stored[step]
            reply = record["reply"]
            if reply is None:
                reply = self.model.complete(record["request"], index, step)
                with j.transaction():
                    j.set_reply(index, step, reply)
            if reply["status"] != "ok" or not reply["calls"]:
                self.close_default(index, reply["status"] if reply["status"] != "ok" else "invalid_proposal")
                return
            if record["tools"] is not None:
                continue
            with j.transaction():
                fresh = j.window(index)
                if fresh["phase"] != "deciding":
                    return
                # 在加写锁后重新核对子步，以便重复恢复不能推进两次。
                if j.steps(index)[step]["tools"] is not None:
                    continue
                session = self.make_session().load(fresh["state"])
                results, receipt = dispatch(reply["calls"], session, snapshot, j.evidence(index),
                                            self.skills, self.memory, self.scope)
                j.set_tools(index, step, results)
                if receipt is not None:
                    j.db.execute("INSERT INTO decisions VALUES (?,?,?,?)",
                                 (index, step, reply["calls"][0]["id"], canonical(receipt)))
                    j.db.execute("UPDATE windows SET phase='admitted', state=? WHERE id=?",
                                 (canonical(session.dump()), index))
                    return
        self.close_default(index, "step_limit")

    def run(self, schedule, parcel, samples):
        j, index = self.journal, schedule.index
        current = self.open(schedule)
        if current["phase"] == "settled":
            return current["result"]
        self.decide(index, current)
        with j.transaction():
            current = j.window(index)
            if current["phase"] == "settled":
                return current["result"]
            if current["phase"] != "admitted":
                raise ValueError("未关闭的窗口")
        session = self.make_session().load(current["state"])
        window = session.open_window
        previous = j.previous(index)
        self.radio.restore_packet(previous["packet"] if previous else None)
        costs = dict(service_bits=0, shadow_bits=0, pilot_symbols=0,
                     max_service_bits=0, max_pair_bits=0, stale_reports_dropped=0)
        evidence = None
        ratio = None
        if window.active is not None:
            evidence, costs, ratio = self.radio.measure(
                replace(window, region=parcel), *samples, session.rules, delayed=schedule.delayed,
                monitor_requested=bool(session.reserved_pilots),
            )
            if evidence is not None:
                evidence = replace(evidence, window=window)
        with j.transaction():
            latest = j.window(index)
            if latest["phase"] == "settled":
                return latest["result"]
            if latest != current:
                raise ValueError("窗口在测量期间已改变")
            costs.setdefault("monitor_pilot_symbols", 0)
            decision, updates = session.settle(evidence, costs)
            rec = current["snapshot"] or current["result"]
            receipt = j.decision(index)
            public = dict(
                window=index, region=window.region, purpose=window.purpose, decision=decision,
                active_version=session.profiles[window.active].identity if window.active else None,
                peer_version=session.profiles[window.peer].identity if window.peer else None,
                low=evidence.low if evidence else None, high=evidence.high if evidence else None,
                **costs,
            )
            record = dict(
                event=dict(**asdict(window), **costs, ack=rec["ack"],
                           decision=decision, next_active=session.active,
                           confirmed=session.previous or session.active,
                           prepared=asdict(session.pending) if session.pending else None,
                           low=public["low"], high=public["high"],
                           probe_windows_used=session.spent_probes,
                           policy_status=(receipt["status"] if receipt else "locked"),
                           policy_action=(receipt.get("action") if receipt else None)),
                public=public, evidence_updates=updates, private_nmse=ratio,
            )
            j.db.execute(
                "UPDATE windows SET phase='settled', state=?, result=?, packet=? WHERE id=?",
                (canonical(session.dump()), canonical(record), canonical(self.radio.packet_checkpoint()), index),
            )
        return record

    def trace(self):
        records = []
        for (index,) in self.journal.db.execute("SELECT id FROM windows ORDER BY id"):
            records.extend(dict(window=index, **step) for step in self.journal.steps(index))
        return records
