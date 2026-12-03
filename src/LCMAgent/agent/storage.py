"""SQLite 事务状态存储、短期 checkpoint、操作幂等表与线程证据表。"""

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from ..engine.session import Session
from .contracts import (
    DecisionKey,
    Event,
    Intent,
    MeasuredWindow,
    ModelReply,
    Receipt,
    ScheduledWindow,
    SettlementResult,
    Snapshot,
    ToolCall,
    WindowKey,
    WindowPlan,
)


def canonical_json(obj: Any) -> str:
    """确定性紧凑 JSON 编码，供请求摘要、回执校验和轨迹落盘共用。"""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def canonical_sha256(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def serialize_model_reply(reply: ModelReply) -> dict[str, Any]:
    return {
        "status": reply.status,
        "assistant_message": dict(reply.assistant_message),
        "calls": [
            {"id": c.id, "name": c.name, "arguments": dict(c.arguments)} for c in reply.calls
        ],
        "usage": dict(reply.usage),
        "latency_ms": int(reply.latency_ms),
        "served_model": reply.served_model,
        "error_detail": reply.error_detail,
    }


def deserialize_model_reply(data: dict[str, Any]) -> ModelReply:
    calls = tuple(
        ToolCall(id=c["id"], name=c["name"], arguments=dict(c["arguments"]))
        for c in data.get("calls", [])
    )
    return ModelReply(
        status=data["status"],
        assistant_message=dict(data.get("assistant_message", {})),
        calls=calls,
        usage=dict(data.get("usage", {})),
        latency_ms=int(data.get("latency_ms", 0)),
        served_model=data.get("served_model"),
        error_detail=data.get("error_detail"),
    )


def serialize_receipt(receipt: Receipt) -> dict[str, Any]:
    return {
        "operation_id": receipt.operation_id,
        "status": receipt.status,
        "reason": receipt.reason,
        "public": dict(receipt.public),
    }


def deserialize_receipt(data: dict[str, Any]) -> Receipt:
    return Receipt(
        operation_id=data["operation_id"],
        status=data["status"],
        reason=data["reason"],
        public=dict(data.get("public", {})),
    )


def serialize_settlement(result: SettlementResult) -> dict[str, Any]:
    return {
        "settlement_id": result.settlement_id,
        "evidence_id": result.evidence_id,
        "key": asdict(result.key),
        "revision": result.revision,
        "region_key": result.region_key,
        "purpose": result.purpose,
        "active": result.active,
        "active_version": result.active_version,
        "peer": result.peer,
        "peer_version": result.peer_version,
        "decision": result.decision,
        "final_status": result.final_status,
        "confirmed_active": result.confirmed_active,
        "ticket": result.ticket,
        "public_record": dict(result.public_record),
        "public_event": {
            "event_id": result.public_event.event_id,
            "seq": result.public_event.seq,
            "thread_id": result.public_event.thread_id,
            "kind": result.public_event.kind,
            "payload": dict(result.public_event.payload),
            "window_key": (
                asdict(result.public_event.window_key)
                if result.public_event.window_key is not None
                else None
            ),
        },
        "invalidated_prepare_window": result.invalidated_prepare_window,
        "confirmed_prepare_window": result.confirmed_prepare_window,
    }


def deserialize_settlement(data: dict[str, Any]) -> SettlementResult:
    ev = data["public_event"]
    wk = DecisionKey(**ev["window_key"]) if ev.get("window_key") is not None else None
    event = Event(
        event_id=ev["event_id"],
        seq=int(ev["seq"]),
        thread_id=ev["thread_id"],
        kind=ev["kind"],
        payload=dict(ev["payload"]),
        window_key=wk,
    )
    return SettlementResult(
        settlement_id=data["settlement_id"],
        evidence_id=data["evidence_id"],
        key=WindowKey(**data["key"]),
        revision=int(data["revision"]),
        region_key=data["region_key"],
        purpose=data["purpose"],
        active=data["active"],
        active_version=data["active_version"],
        peer=data["peer"],
        peer_version=data["peer_version"],
        decision=data["decision"],
        final_status=data["final_status"],
        confirmed_active=data["confirmed_active"],
        ticket=data.get("ticket"),
        public_record=dict(data["public_record"]),
        public_event=event,
        invalidated_prepare_window=data.get("invalidated_prepare_window"),
        confirmed_prepare_window=data.get("confirmed_prepare_window"),
    )


@dataclass(frozen=True)
class StepRecord:
    thread_id: str
    window_id: int
    step: int
    revision: int
    request_sha256: str
    request: dict[str, Any]
    reply: ModelReply | None
    tool_results: list[dict[str, Any]] | dict[str, dict[str, Any]] | None
    tool_reads: dict[str, Any] | None
    admission_ms: int | None
    context_refs: tuple[str, ...]

    @property
    def completed(self) -> bool:
        if self.reply is None:
            return False
        if not self.reply.calls:
            return isinstance(self.tool_results, list)
        return isinstance(self.tool_results, list) and len(self.tool_results) == len(
            self.reply.calls
        )


@dataclass(frozen=True)
class WindowView:
    key: WindowKey
    snapshot: Snapshot | None
    plan: WindowPlan | None
    accepted_operation_id: str | None

    @property
    def locked(self) -> bool:
        return self.plan is not None or self.snapshot is None


@dataclass(frozen=True)
class ThreadState:
    thread_id: str
    last_event_seq: int
    invalidation_seq: int
    active_skill: dict[str, Any] | None
    pending_skill: dict[str, Any] | None
    summary: dict[str, Any] | None
    payload: dict[str, Any]


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS session_state (
    session_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    state_json TEXT NOT NULL,
    radio_checkpoint BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS windows (
    session_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    open_event_id TEXT NOT NULL UNIQUE,
    opened_at REAL NOT NULL,
    thread_id TEXT NOT NULL,
    scheduled_json TEXT NOT NULL,
    snapshot_json TEXT,
    plan_json TEXT,
    radio_before BLOB NOT NULL,
    PRIMARY KEY (session_id, window_id)
);
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    window_key_json TEXT,
    public_json TEXT NOT NULL,
    UNIQUE (thread_id, seq)
);
CREATE TABLE IF NOT EXISTS model_steps (
    thread_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    step INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    request_sha256 TEXT NOT NULL,
    request_json TEXT NOT NULL,
    reply_json TEXT,
    tool_results_json TEXT,
    tool_reads_json TEXT,
    admission_ms INTEGER,
    context_refs_json TEXT,
    PRIMARY KEY (thread_id, window_id, step)
);
CREATE TABLE IF NOT EXISTS thread_evidence (
    thread_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    evidence_id TEXT NOT NULL,
    region TEXT NOT NULL,
    purpose TEXT NOT NULL,
    initial_status TEXT NOT NULL,
    final_status TEXT NOT NULL,
    positive_valid INTEGER NOT NULL,
    public_json TEXT NOT NULL,
    PRIMARY KEY (thread_id, evidence_id)
);
CREATE TABLE IF NOT EXISTS operations (
    operation_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    thread_id TEXT NOT NULL,
    step INTEGER NOT NULL,
    call_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    admission_ms INTEGER,
    receipt_json TEXT,
    plan_json TEXT
);
CREATE TABLE IF NOT EXISTS decisions (
    session_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    operation_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY (session_id, window_id)
);
CREATE TABLE IF NOT EXISTS settlements (
    settlement_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    window_id INTEGER NOT NULL,
    payload_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    UNIQUE (session_id, window_id)
);
CREATE TABLE IF NOT EXISTS thread_checkpoints (
    thread_id TEXT PRIMARY KEY,
    last_event_seq INTEGER NOT NULL,
    invalidation_seq INTEGER NOT NULL,
    active_skill_json TEXT,
    pending_skill_json TEXT,
    summary_json TEXT,
    payload_json TEXT NOT NULL
);
"""


class RuntimeStore:
    """进程内 SQLite 事务存储。所有会话变更都在 BEGIN IMMEDIATE 事务内针对私有副本执行。"""

    def __init__(
        self,
        db_path: Path | str,
        *,
        profiles,
        fallback: str,
        supported,
        rules,
        fault_hook: Callable[[str], None] | None = None,
    ):
        self.db_path = str(db_path)
        self.profiles = profiles
        self.fallback = fallback
        self.supported = frozenset(supported)
        self.rules = rules
        self._fault_hook = fault_hook
        self._lock_file = None
        if self.db_path != ":memory:":
            import fcntl

            path = Path(self.db_path).resolve()
            path.parent.mkdir(parents=True, exist_ok=True)
            self._lock_file = path.with_name(path.name + ".lock").open("a")
            try:
                fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self._lock_file.close()
                raise RuntimeError(f"runtime state is already open: {path}") from None
        self._conn = None
        try:
            self._conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=30.0)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON")
            if self.db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL")
                self._conn.execute("PRAGMA synchronous = FULL")
            self._conn.executescript(SCHEMA_SQL)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        try:
            if self._conn is not None:
                self._conn.close()
        finally:
            if self._lock_file is not None:
                self._lock_file.close()

    def __enter__(self) -> "RuntimeStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @contextmanager
    def immediate(self):
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def _trigger_fault(self, point: str) -> None:
        if self._fault_hook is not None:
            self._fault_hook(point)

    def init_meta(self, meta: dict[str, Any], *, resume: bool = False) -> None:
        encoded = canonical_json(meta)
        with self.immediate() as conn:
            row = conn.execute("SELECT value_json FROM meta WHERE key = 'run_meta'").fetchone()
            if row is None:
                if resume and conn.execute("SELECT 1 FROM session_state LIMIT 1").fetchone():
                    raise ValueError("cannot resume: runtime state database has no run metadata")
                conn.execute(
                    "INSERT INTO meta (key, value_json) VALUES ('run_meta', ?)",
                    (encoded,),
                )
            else:
                if row["value_json"] != encoded:
                    raise ValueError("runtime state metadata mismatch on resume")

    def read_meta(self) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT value_json FROM meta WHERE key = 'run_meta'").fetchone()
        return None if row is None else json.loads(row["value_json"])

    def init_session(self, session: Session, *, radio_checkpoint: bytes = b"") -> None:
        state_json = canonical_json(session.export_state())
        with self.immediate() as conn:
            row = conn.execute(
                "SELECT session_id FROM session_state WHERE session_id = ?",
                (session.session_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """INSERT INTO session_state
                       (session_id, revision, state_json, radio_checkpoint)
                       VALUES (?, ?, ?, ?)""",
                    (session.session_id, session.revision, state_json, radio_checkpoint),
                )

    def _load_session_tx(self, conn: sqlite3.Connection, session_id: str) -> tuple[Session, bytes]:
        row = conn.execute(
            "SELECT state_json, radio_checkpoint FROM session_state WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown session_id: {session_id}")
        state = json.loads(row["state_json"])
        session = Session.from_state(
            self.profiles, self.fallback, self.supported, self.rules, state
        )
        return session, bytes(row["radio_checkpoint"])

    def _save_session_tx(
        self,
        conn: sqlite3.Connection,
        session: Session,
        *,
        radio_checkpoint: bytes | None = None,
    ) -> None:
        state_json = canonical_json(session.export_state())
        if radio_checkpoint is None:
            conn.execute(
                "UPDATE session_state SET revision = ?, state_json = ? WHERE session_id = ?",
                (session.revision, state_json, session.session_id),
            )
        else:
            conn.execute(
                """UPDATE session_state
                   SET revision = ?, state_json = ?, radio_checkpoint = ?
                   WHERE session_id = ?""",
                (session.revision, state_json, radio_checkpoint, session.session_id),
            )

    def _ensure_thread_tx(self, conn: sqlite3.Connection, thread_id: str) -> None:
        conn.execute(
            """INSERT OR IGNORE INTO thread_checkpoints
               (thread_id, last_event_seq, invalidation_seq, active_skill_json,
                pending_skill_json, summary_json, payload_json)
               VALUES (?, 0, 0, NULL, NULL, NULL, '{}')""",
            (thread_id,),
        )

    def _update_prepare_status_tx(
        self,
        conn: sqlite3.Connection,
        thread_id: str,
        prepare_window: int,
        *,
        final_status: str,
        positive_valid: int,
        bump_invalidation: bool,
    ) -> None:
        rows = conn.execute(
            """SELECT evidence_id, public_json FROM thread_evidence
               WHERE thread_id = ? AND window_id = ? AND purpose = 'validate'
                 AND initial_status = 'prepare'""",
            (thread_id, prepare_window),
        ).fetchall()
        for row in rows:
            pub = json.loads(row["public_json"])
            pub["final_status"] = final_status
            pub["positive_valid"] = bool(positive_valid)
            conn.execute(
                """UPDATE thread_evidence
                   SET final_status = ?, positive_valid = ?, public_json = ?
                   WHERE thread_id = ? AND evidence_id = ?""",
                (final_status, positive_valid, canonical_json(pub), thread_id, row["evidence_id"]),
            )
        if bump_invalidation and rows:
            self._ensure_thread_tx(conn, thread_id)
            conn.execute(
                """UPDATE thread_checkpoints
                   SET invalidation_seq = invalidation_seq + 1
                   WHERE thread_id = ?""",
                (thread_id,),
            )

    def load_session_snapshot(self, session_id: str) -> Session:
        """只读读取当前持久化会话的独立副本（用于诊断或结束导出）。"""
        session, _ = self._load_session_tx(self._conn, session_id)
        return session

    def restore_or_open(self, scheduled: ScheduledWindow) -> Snapshot | WindowPlan:
        """幂等打开或恢复窗口。若计划已锁定则直接返回 WindowPlan，不再返回旧 Snapshot。"""
        with self.immediate() as conn:
            existing = conn.execute(
                """SELECT session_id, window_id, scheduled_json, snapshot_json, plan_json
                   FROM windows WHERE open_event_id = ?""",
                (scheduled.open_event_id,),
            ).fetchone()
            if existing is not None:
                if (existing["session_id"], int(existing["window_id"])) != (
                    scheduled.session_id,
                    scheduled.key.window_id,
                ):
                    raise ValueError("open_event_id already bound to another window")
                if existing["scheduled_json"] != canonical_json(asdict(scheduled)):
                    raise ValueError("frozen window differs from stored schedule")
                if existing["plan_json"] is not None:
                    return Session.deserialize_plan(json.loads(existing["plan_json"]))
                if existing["snapshot_json"] is not None:
                    return Session._deserialize_snapshot(json.loads(existing["snapshot_json"]))
                raise RuntimeError("corrupt window row without snapshot or plan")

            session, radio_before = self._load_session_tx(conn, scheduled.session_id)
            ack = None if scheduled.drop_ack else session.pending
            args = scheduled.decision_arguments(ack=ack)
            outcome = session.begin_decision(**args)
            if session.index != scheduled.key.window_id:
                raise ValueError(
                    f"window index mismatch: expected {scheduled.key.window_id}, "
                    f"got {session.index}"
                )

            if outcome.ack_expired_prepare_window is not None:
                self._update_prepare_status_tx(
                    conn,
                    scheduled.thread_id,
                    outcome.ack_expired_prepare_window,
                    final_status="ack_expired",
                    positive_valid=0,
                    bump_invalidation=True,
                )
            if outcome.context_rollback_prepare_window is not None:
                self._update_prepare_status_tx(
                    conn,
                    scheduled.thread_id,
                    outcome.context_rollback_prepare_window,
                    final_status="rolled_back",
                    positive_valid=0,
                    bump_invalidation=True,
                )

            self._save_session_tx(conn, session)
            snap_json = (
                canonical_json(session._serialize_snapshot(outcome))
                if isinstance(outcome, Snapshot)
                else None
            )
            plan_json = (
                canonical_json(Session.serialize_plan(outcome))
                if isinstance(outcome, WindowPlan)
                else None
            )
            conn.execute(
                """INSERT INTO windows
                   (session_id, window_id, open_event_id, opened_at, thread_id,
                    scheduled_json, snapshot_json, plan_json, radio_before)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    scheduled.session_id,
                    scheduled.key.window_id,
                    scheduled.open_event_id,
                    time.time(),
                    scheduled.thread_id,
                    canonical_json(asdict(scheduled)),
                    snap_json,
                    plan_json,
                    radio_before,
                ),
            )
            return outcome

    def window_opened_at(self, key: WindowKey) -> float:
        return self._conn.execute(
            "SELECT opened_at FROM windows WHERE session_id = ? AND window_id = ?",
            (key.session_id, key.window_id),
        ).fetchone()[0]

    def current_view(self, key: WindowKey) -> WindowView:
        row = self._conn.execute(
            "SELECT snapshot_json, plan_json FROM windows WHERE session_id = ? AND window_id = ?",
            (key.session_id, key.window_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"window not opened: {key}")
        dec = self._conn.execute(
            "SELECT operation_id FROM decisions WHERE session_id = ? AND window_id = ?",
            (key.session_id, key.window_id),
        ).fetchone()
        snap = (
            Session._deserialize_snapshot(json.loads(row["snapshot_json"]))
            if row["snapshot_json"] is not None
            else None
        )
        plan = (
            Session.deserialize_plan(json.loads(row["plan_json"]))
            if row["plan_json"] is not None
            else None
        )
        return WindowView(
            key=key,
            snapshot=snap,
            plan=plan,
            accepted_operation_id=None if dec is None else str(dec["operation_id"]),
        )

    def previous_committed_radio(self, key: WindowKey) -> bytes:
        row = self._conn.execute(
            "SELECT radio_before FROM windows WHERE session_id = ? AND window_id = ?",
            (key.session_id, key.window_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"window not opened: {key}")
        return bytes(row["radio_before"])

    def ingest_once(self, thread_id: str, event: Event) -> ThreadState:
        """按 event_id 幂等写入事件并推进线程游标。"""
        with self.immediate() as conn:
            self._ensure_thread_tx(conn, thread_id)
            exists = conn.execute(
                "SELECT seq FROM events WHERE event_id = ?", (event.event_id,)
            ).fetchone()
            if exists is None:
                row = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE thread_id = ?",
                    (thread_id,),
                ).fetchone()
                next_seq = int(row["max_seq"]) + 1
                wk_json = (
                    canonical_json(asdict(event.window_key))
                    if event.window_key is not None
                    else None
                )
                conn.execute(
                    """INSERT INTO events
                       (event_id, thread_id, seq, kind, window_key_json, public_json)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        event.event_id,
                        thread_id,
                        next_seq,
                        event.kind,
                        wk_json,
                        canonical_json(dict(event.payload)),
                    ),
                )
                conn.execute(
                    """UPDATE thread_checkpoints
                       SET last_event_seq = MAX(last_event_seq, ?)
                       WHERE thread_id = ?""",
                    (next_seq, thread_id),
                )
        return self.load_thread(thread_id)

    def load_thread(self, thread_id: str) -> ThreadState:
        row = self._conn.execute(
            """SELECT last_event_seq, invalidation_seq, active_skill_json,
                      pending_skill_json, summary_json, payload_json
               FROM thread_checkpoints WHERE thread_id = ?""",
            (thread_id,),
        ).fetchone()
        if row is None:
            return ThreadState(
                thread_id=thread_id,
                last_event_seq=0,
                invalidation_seq=0,
                active_skill=None,
                pending_skill=None,
                summary=None,
                payload={},
            )
        return ThreadState(
            thread_id=thread_id,
            last_event_seq=int(row["last_event_seq"]),
            invalidation_seq=int(row["invalidation_seq"]),
            active_skill=json.loads(row["active_skill_json"]) if row["active_skill_json"] else None,
            pending_skill=(
                json.loads(row["pending_skill_json"]) if row["pending_skill_json"] else None
            ),
            summary=json.loads(row["summary_json"]) if row["summary_json"] else None,
            payload=json.loads(row["payload_json"]),
        )

    def save_pending_skill(self, thread_id: str, skill_record: dict[str, Any]) -> None:
        with self.immediate() as conn:
            self._ensure_thread_tx(conn, thread_id)
            conn.execute(
                "UPDATE thread_checkpoints SET pending_skill_json = ? WHERE thread_id = ?",
                (canonical_json(skill_record), thread_id),
            )

    def activate_pending_skill(self, thread_id: str) -> ThreadState:
        with self.immediate() as conn:
            self._ensure_thread_tx(conn, thread_id)
            row = conn.execute(
                "SELECT pending_skill_json FROM thread_checkpoints WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            if row is not None and row["pending_skill_json"] is not None:
                conn.execute(
                    """UPDATE thread_checkpoints
                       SET active_skill_json = pending_skill_json, pending_skill_json = NULL
                       WHERE thread_id = ?""",
                    (thread_id,),
                )
        return self.load_thread(thread_id)

    def save_summary(self, thread_id: str, summary: dict[str, Any]) -> None:
        with self.immediate() as conn:
            self._ensure_thread_tx(conn, thread_id)
            conn.execute(
                "UPDATE thread_checkpoints SET summary_json = ? WHERE thread_id = ?",
                (canonical_json(summary), thread_id),
            )

    def read_events(
        self, thread_id: str, *, after_seq: int = 0, limit: int = 50
    ) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """SELECT event_id, seq, kind, window_key_json, public_json
               FROM events
               WHERE thread_id = ? AND seq > ?
               ORDER BY seq ASC LIMIT ?""",
            (thread_id, after_seq, limit),
        ).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "seq": int(r["seq"]),
                "kind": r["kind"],
                "window_key": json.loads(r["window_key_json"]) if r["window_key_json"] else None,
                "payload": json.loads(r["public_json"]),
            }
            for r in rows
        ]

    def _row_to_step(self, row: sqlite3.Row) -> StepRecord:
        return StepRecord(
            thread_id=row["thread_id"],
            window_id=int(row["window_id"]),
            step=int(row["step"]),
            revision=int(row["revision"]),
            request_sha256=row["request_sha256"],
            request=json.loads(row["request_json"]),
            reply=deserialize_model_reply(json.loads(row["reply_json"]))
            if row["reply_json"] is not None
            else None,
            tool_results=json.loads(row["tool_results_json"])
            if row["tool_results_json"] is not None
            else None,
            tool_reads=json.loads(row["tool_reads_json"])
            if row["tool_reads_json"] is not None
            else None,
            admission_ms=row["admission_ms"],
            context_refs=tuple(json.loads(row["context_refs_json"]))
            if row["context_refs_json"] is not None
            else (),
        )

    def model_step(self, thread_id: str, window_id: int, step: int) -> StepRecord | None:
        row = self._conn.execute(
            """SELECT * FROM model_steps
               WHERE thread_id = ? AND window_id = ? AND step = ?""",
            (thread_id, window_id, step),
        ).fetchone()
        return None if row is None else self._row_to_step(row)

    def window_steps(self, thread_id: str, window_id: int) -> list[StepRecord]:
        rows = self._conn.execute(
            """SELECT * FROM model_steps
               WHERE thread_id = ? AND window_id = ?
               ORDER BY step ASC""",
            (thread_id, window_id),
        ).fetchall()
        return [self._row_to_step(r) for r in rows]

    def all_model_steps(self, thread_id: str) -> list[StepRecord]:
        rows = self._conn.execute(
            """SELECT * FROM model_steps
               WHERE thread_id = ?
               ORDER BY window_id ASC, step ASC""",
            (thread_id,),
        ).fetchall()
        return [self._row_to_step(r) for r in rows]

    def get_or_start_step(
        self,
        thread_id: str,
        key: DecisionKey,
        step: int,
        request_payload: dict[str, Any],
        request_sha256: str,
        *,
        context_refs: tuple[str, ...] = (),
    ) -> StepRecord:
        with self.immediate() as conn:
            row = conn.execute(
                """SELECT * FROM model_steps
                   WHERE thread_id = ? AND window_id = ? AND step = ?""",
                (thread_id, key.window_id, step),
            ).fetchone()
            if row is not None:
                if int(row["revision"]) != key.revision:
                    raise ValueError("saved step belongs to a different revision")
                return self._row_to_step(row)
            conn.execute(
                """INSERT INTO model_steps
                   (thread_id, window_id, step, revision, request_sha256, request_json,
                    reply_json, tool_results_json, tool_reads_json, admission_ms, context_refs_json)
                   VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, ?)""",
                (
                    thread_id,
                    key.window_id,
                    step,
                    key.revision,
                    request_sha256,
                    canonical_json(request_payload),
                    canonical_json(list(context_refs)),
                ),
            )
            saved = conn.execute(
                """SELECT * FROM model_steps
                   WHERE thread_id = ? AND window_id = ? AND step = ?""",
                (thread_id, key.window_id, step),
            ).fetchone()
            return self._row_to_step(saved)

    def record_model_reply(
        self, thread_id: str, key: DecisionKey, step: int, reply: ModelReply
    ) -> None:
        with self.immediate() as conn:
            conn.execute(
                """UPDATE model_steps
                   SET reply_json = ?
                   WHERE thread_id = ? AND window_id = ? AND step = ? AND revision = ?""",
                (
                    canonical_json(serialize_model_reply(reply)),
                    thread_id,
                    key.window_id,
                    step,
                    key.revision,
                ),
            )
        self._trigger_fault("after_model_reply")

    def checkpoint_tool_step(
        self,
        thread_id: str,
        window_id: int,
        step: int,
        tool_messages: list[dict[str, Any]],
        *,
        read_records: dict[str, Any] | None = None,
    ) -> None:
        with self.immediate() as conn:
            existing = conn.execute(
                """SELECT tool_results_json, tool_reads_json FROM model_steps
                   WHERE thread_id = ? AND window_id = ? AND step = ?""",
                (thread_id, window_id, step),
            ).fetchone()
            merged_reads = {}
            if existing is not None and existing["tool_reads_json"]:
                merged_reads.update(json.loads(existing["tool_reads_json"]))
            if read_records:
                merged_reads.update(read_records)
            conn.execute(
                """UPDATE model_steps
                   SET tool_results_json = ?, tool_reads_json = ?
                   WHERE thread_id = ? AND window_id = ? AND step = ?""",
                (
                    canonical_json(tool_messages),
                    canonical_json(merged_reads) if merged_reads else None,
                    thread_id,
                    window_id,
                    step,
                ),
            )

    def _save_action_tool_result_tx(
        self,
        conn: sqlite3.Connection,
        call_key: tuple[str, int, int, str],
        receipt: Receipt,
        admission_ms: int | None,
    ) -> None:
        thread_id, window_id, step, call_id = call_key
        row = conn.execute(
            """SELECT reply_json, tool_results_json FROM model_steps
               WHERE thread_id = ? AND window_id = ? AND step = ?""",
            (thread_id, window_id, step),
        ).fetchone()
        if row is None:
            return
        msg = {
            "role": "tool",
            "tool_call_id": call_id,
            "content": canonical_json(serialize_receipt(receipt)),
        }
        calls_count = 1
        if row["reply_json"]:
            calls_count = len(json.loads(row["reply_json"]).get("calls", []))
        current = json.loads(row["tool_results_json"]) if row["tool_results_json"] else None
        if calls_count == 1:
            updated: Any = [msg]
        elif isinstance(current, list):
            updated = [msg if m.get("tool_call_id") == call_id else m for m in current]
            if not any(m.get("tool_call_id") == call_id for m in updated):
                updated.append(msg)
        else:
            partial = dict(current) if isinstance(current, dict) else {}
            partial[call_id] = msg
            updated = partial
        conn.execute(
            """UPDATE model_steps
               SET tool_results_json = ?, admission_ms = COALESCE(admission_ms, ?)
               WHERE thread_id = ? AND window_id = ? AND step = ?""",
            (canonical_json(updated), admission_ms, thread_id, window_id, step),
        )

    def operation_receipt(self, operation_id: str) -> Receipt | None:
        row = self._conn.execute(
            "SELECT receipt_json FROM operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        if row is None or row["receipt_json"] is None:
            return None
        return deserialize_receipt(json.loads(row["receipt_json"]))

    def accepted_for(self, key: WindowKey) -> Receipt | None:
        row = self._conn.execute(
            """SELECT o.receipt_json
               FROM decisions d
               JOIN operations o ON o.operation_id = d.operation_id
               WHERE d.session_id = ? AND d.window_id = ?""",
            (key.session_id, key.window_id),
        ).fetchone()
        if row is None or row["receipt_json"] is None:
            return None
        return deserialize_receipt(json.loads(row["receipt_json"]))

    def record_intent(
        self,
        operation_id: str,
        intent: Intent,
        *,
        call_key: tuple[str, int, int, str],
    ) -> str:
        """独立短事务预登记操作 ID、调用位置与参数摘要，先于准入边界落盘。"""
        thread_id, window_id, step, call_id = call_key
        payload_hash = canonical_sha256(
            {
                "key": asdict(intent.key),
                "action": intent.action,
                "arguments": dict(intent.arguments),
            }
        )
        with self.immediate() as conn:
            row = conn.execute(
                "SELECT payload_hash FROM operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is not None:
                if row["payload_hash"] != payload_hash:
                    raise ValueError(f"operation_id {operation_id} reused with different payload")
                return payload_hash
            conn.execute(
                """INSERT INTO operations
                   (operation_id, session_id, window_id, revision, thread_id,
                    step, call_id, payload_hash, admission_ms, receipt_json, plan_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)""",
                (
                    operation_id,
                    intent.key.session_id,
                    intent.key.window_id,
                    intent.key.revision,
                    thread_id,
                    step,
                    call_id,
                    payload_hash,
                ),
            )
        return payload_hash

    def submit(
        self,
        operation_id: str,
        intent: Intent,
        clock,
        *,
        call_key: tuple[str, int, int, str],
    ) -> Receipt:
        """原子校验决策槽、revision、时钟与配额，并同步闭合协议工具消息。"""
        payload_hash = self.record_intent(operation_id, intent, call_key=call_key)
        with self.immediate() as conn:
            op = conn.execute(
                """SELECT payload_hash, receipt_json, admission_ms
                   FROM operations WHERE operation_id = ?""",
                (operation_id,),
            ).fetchone()
            if op is not None and op["receipt_json"] is not None:
                if op["payload_hash"] != payload_hash:
                    raise ValueError(f"operation_id {operation_id} payload mismatch")
                receipt = deserialize_receipt(json.loads(op["receipt_json"]))
                self._save_action_tool_result_tx(conn, call_key, receipt, op["admission_ms"])
                return receipt

            now_ms = int(clock.recorded_admission_time(call_key))
            dec = conn.execute(
                "SELECT operation_id FROM decisions WHERE session_id = ? AND window_id = ?",
                (intent.key.session_id, intent.key.window_id),
            ).fetchone()
            if dec is not None:
                receipt = Receipt(
                    operation_id=operation_id,
                    status="stale",
                    reason="window_already_decided",
                    public={"existing_operation_id": dec["operation_id"]},
                )
                conn.execute(
                    """UPDATE operations
                       SET admission_ms = ?, receipt_json = ?
                       WHERE operation_id = ?""",
                    (now_ms, canonical_json(serialize_receipt(receipt)), operation_id),
                )
                self._save_action_tool_result_tx(conn, call_key, receipt, now_ms)
                return receipt

            session, _ = self._load_session_tx(conn, intent.key.session_id)
            receipt, plan = session.apply_intent(intent, operation_id, now_ms=now_ms)
            plan_json = None
            if plan is not None:
                plan_json = canonical_json(Session.serialize_plan(plan))
                conn.execute(
                    "INSERT INTO decisions (session_id, window_id, operation_id) VALUES (?, ?, ?)",
                    (intent.key.session_id, intent.key.window_id, operation_id),
                )
                conn.execute(
                    "UPDATE windows SET plan_json = ? WHERE session_id = ? AND window_id = ?",
                    (plan_json, intent.key.session_id, intent.key.window_id),
                )
                self._save_session_tx(conn, session)

            conn.execute(
                """UPDATE operations
                   SET admission_ms = ?, receipt_json = ?, plan_json = ?
                   WHERE operation_id = ?""",
                (now_ms, canonical_json(serialize_receipt(receipt)), plan_json, operation_id),
            )
            self._save_action_tool_result_tx(conn, call_key, receipt, now_ms)
            self._trigger_fault("before_submit_commit")

        self._trigger_fault("after_submit_commit")
        return receipt

    def selected_or_service(self, key: WindowKey, *, reason: str = "default_service") -> WindowPlan:
        """若窗口已有锁定计划则直接返回，否则原子关闭决策槽并按默认服务窗推进。"""
        with self.immediate() as conn:
            row = conn.execute(
                "SELECT plan_json FROM windows WHERE session_id = ? AND window_id = ?",
                (key.session_id, key.window_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"window not opened: {key}")
            if row["plan_json"] is not None:
                return Session.deserialize_plan(json.loads(row["plan_json"]))
            session, _ = self._load_session_tx(conn, key.session_id)
            plan = session.close_default_service(reason)
            plan_json = canonical_json(Session.serialize_plan(plan))
            conn.execute(
                "UPDATE windows SET plan_json = ? WHERE session_id = ? AND window_id = ?",
                (plan_json, key.session_id, key.window_id),
            )
            self._save_session_tx(conn, session)
            return plan

    def settlement_for(self, key: WindowKey) -> SettlementResult | None:
        row = self._conn.execute(
            "SELECT result_json FROM settlements WHERE session_id = ? AND window_id = ?",
            (key.session_id, key.window_id),
        ).fetchone()
        return None if row is None else deserialize_settlement(json.loads(row["result_json"]))

    def settle(
        self,
        key: WindowKey,
        settlement_id: str,
        measured: MeasuredWindow,
    ) -> SettlementResult:
        """按 settlement_id 与载荷摘要幂等结算，更新会话状态、线程证据与环境 checkpoint。"""
        pair = measured.pair
        payload_hash = canonical_sha256(
            {
                "users": measured.users,
                "spatial_blocks": measured.spatial_blocks,
                "monitor_quality": measured.monitor_quality,
                "costs": dict(measured.costs),
                "pair": (
                    None
                    if pair is None
                    else {
                        "window": asdict(pair.window),
                        "users": pair.users,
                        "low": pair.low,
                        "high": pair.high,
                    }
                ),
            }
        )
        with self.immediate() as conn:
            prev = conn.execute(
                """SELECT settlement_id, session_id, window_id, payload_hash, result_json
                   FROM settlements
                   WHERE settlement_id = ? OR (session_id = ? AND window_id = ?)""",
                (settlement_id, key.session_id, key.window_id),
            ).fetchone()
            if prev is not None:
                if (
                    prev["settlement_id"] != settlement_id or prev["payload_hash"] != payload_hash
                    or (prev["session_id"], prev["window_id"]) != (key.session_id, key.window_id)
                ):
                    raise ValueError(
                        f"conflicting settlement for window {key} / settlement_id {settlement_id}"
                    )
                return deserialize_settlement(json.loads(prev["result_json"]))

            win_row = conn.execute(
                """SELECT thread_id, plan_json, scheduled_json FROM windows
                   WHERE session_id = ? AND window_id = ?""",
                (key.session_id, key.window_id),
            ).fetchone()
            if win_row is None or win_row["plan_json"] is None:
                raise ValueError(f"cannot settle unlocked window: {key}")
            if json.loads(win_row["scheduled_json"])["settlement_id"] != settlement_id:
                raise ValueError(f"settlement ID differs from frozen schedule for {key}")
            thread_id = str(win_row["thread_id"])
            plan = Session.deserialize_plan(json.loads(win_row["plan_json"]))
            session, _ = self._load_session_tx(conn, key.session_id)
            result = session.settle_decision(
                plan, measured, settlement_id=settlement_id, thread_id=thread_id
            )
            self._save_session_tx(conn, session, radio_checkpoint=measured.radio_checkpoint)

            conn.execute(
                """INSERT INTO settlements
                   (settlement_id, session_id, window_id, payload_hash, result_json)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    settlement_id,
                    key.session_id,
                    key.window_id,
                    payload_hash,
                    canonical_json(serialize_settlement(result)),
                ),
            )
            positive_valid = (
                1 if (result.purpose == "validate" and result.decision == "prepare") else 0
            )
            pub = dict(result.public_record)
            pub["positive_valid"] = bool(positive_valid)
            conn.execute(
                """INSERT INTO thread_evidence
                   (thread_id, window_id, evidence_id, region, purpose,
                    initial_status, final_status, positive_valid, public_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    thread_id,
                    key.window_id,
                    result.evidence_id,
                    result.region_key,
                    result.purpose,
                    result.decision,
                    result.final_status,
                    positive_valid,
                    canonical_json(pub),
                ),
            )
            if result.confirmed_prepare_window is not None:
                self._update_prepare_status_tx(
                    conn,
                    thread_id,
                    result.confirmed_prepare_window,
                    final_status="confirmed",
                    positive_valid=1,
                    bump_invalidation=False,
                )
            if result.invalidated_prepare_window is not None:
                self._update_prepare_status_tx(
                    conn,
                    thread_id,
                    result.invalidated_prepare_window,
                    final_status="rolled_back",
                    positive_valid=0,
                    bump_invalidation=True,
                )
            self._trigger_fault("before_settle_commit")

        self._trigger_fault("after_settle_commit")
        return result

    def query_thread_evidence(
        self,
        thread_id: str,
        *,
        region: str | None = None,
        purpose: str | None = None,
        evidence_id: str | None = None,
        after_window: int = 0,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("invalid evidence page size")
        if type(after_window) is not int or after_window < 0:
            raise ValueError("after_window must be a nonnegative integer")
        rows = self._conn.execute(
            """SELECT public_json FROM thread_evidence
               WHERE thread_id = ? AND window_id > ?
                 AND (? IS NULL OR region = ?)
                 AND (? IS NULL OR purpose = ?)
                 AND (? IS NULL OR evidence_id = ?)
               ORDER BY window_id ASC, evidence_id ASC LIMIT ?""",
            (
                thread_id,
                after_window,
                region,
                region,
                purpose,
                purpose,
                evidence_id,
                evidence_id,
                limit,
            ),
        ).fetchall()
        return [json.loads(r["public_json"]) for r in rows]

    def all_thread_evidence(self, thread_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """SELECT public_json FROM thread_evidence
               WHERE thread_id = ?
               ORDER BY window_id ASC, evidence_id ASC""",
            (thread_id,),
        ).fetchall()
        return [json.loads(r["public_json"]) for r in rows]

    def list_settlements(self, session_id: str) -> list[SettlementResult]:
        rows = self._conn.execute(
            """SELECT result_json FROM settlements
               WHERE session_id = ?
               ORDER BY window_id ASC""",
            (session_id,),
        ).fetchall()
        return [deserialize_settlement(json.loads(r["result_json"])) for r in rows]

    def list_operations(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """SELECT operation_id, window_id, revision, thread_id, step, call_id,
                      payload_hash, admission_ms, receipt_json
               FROM operations
               WHERE session_id = ?
               ORDER BY window_id ASC, step ASC, operation_id ASC""",
            (session_id,),
        ).fetchall()
        return [
            {
                "operation_id": r["operation_id"],
                "window_id": int(r["window_id"]),
                "revision": int(r["revision"]),
                "thread_id": r["thread_id"],
                "step": int(r["step"]),
                "call_id": r["call_id"],
                "payload_hash": r["payload_hash"],
                "admission_ms": r["admission_ms"],
                "receipt": json.loads(r["receipt_json"]) if r["receipt_json"] else None,
            }
            for r in rows
        ]

    def accepted_count(self, session_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM decisions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row["cnt"])
