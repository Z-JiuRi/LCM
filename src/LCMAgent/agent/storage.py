"""SQLite 持久化窗口、模型子步和结算。每题使用一个独立存储。"""

from contextlib import contextmanager
from pathlib import Path
import json
import sqlite3

from ..policies.llm import canonical


class Journal:
    def __init__(self, path, signature, *, resume=False):
        self.lock = None
        if str(path) != ":memory:":
            import fcntl

            self.lock = Path(str(path) + ".lock").open("a+b")
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                self.lock.close()
                raise ValueError("该 Agent 状态已在使用") from exc
        try:
            self.db = sqlite3.connect(path)
        except BaseException:
            if self.lock is not None:
                self.lock.close()
            raise
        try:
            self.db.execute("PRAGMA journal_mode = WAL")
            self.db.execute("PRAGMA synchronous = FULL")
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS signature(value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS windows(
                    id INTEGER PRIMARY KEY, schedule TEXT NOT NULL, phase TEXT NOT NULL,
                    state TEXT NOT NULL, snapshot TEXT, result TEXT, packet TEXT
                );
                CREATE TABLE IF NOT EXISTS steps(
                    window INTEGER NOT NULL, step INTEGER NOT NULL,
                    request TEXT NOT NULL, reply TEXT, tools TEXT,
                    PRIMARY KEY(window, step)
                );
                CREATE TABLE IF NOT EXISTS decisions(
                    window INTEGER PRIMARY KEY, step INTEGER, call_id TEXT, receipt TEXT NOT NULL
                );
            """)
            with self.transaction():
                row = self.db.execute("SELECT value FROM signature").fetchone()
                if row is None:
                    self.db.execute("INSERT INTO signature VALUES (?)", (canonical(signature),))
                elif not resume or row[0] != canonical(signature):
                    raise ValueError("已有 Agent 状态需要匹配的 --resume-agent 配置")
        except BaseException:
            self.close()
            raise

    def close(self):
        self.db.close()
        if self.lock is not None:
            self.lock.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    @staticmethod
    def decode(text):
        return json.loads(text) if text is not None else None

    def window(self, index):
        row = self.db.execute(
            "SELECT schedule, phase, state, snapshot, result, packet FROM windows WHERE id=?",
            (index,),
        ).fetchone()
        if row is None:
            return None
        schedule, phase, state, snapshot, result, packet = row
        return dict(schedule=self.decode(schedule), phase=phase, state=self.decode(state),
                    snapshot=self.decode(snapshot), result=self.decode(result), packet=self.decode(packet))

    def previous(self, index):
        if index == 1:
            return None
        previous = self.window(index - 1)
        if previous is None or previous["phase"] != "settled":
            raise ValueError("前一窗口尚未结算")
        return previous

    def steps(self, window):
        rows = self.db.execute(
            "SELECT step, request, reply, tools FROM steps WHERE window=? ORDER BY step", (window,)
        )
        return [
            dict(step=i, request=self.decode(req), reply=self.decode(reply), tools=self.decode(tools))
            for i, req, reply, tools in rows
        ]

    def reserve_step(self, window, step, request):
        self.db.execute("INSERT INTO steps VALUES (?, ?, ?, NULL, NULL)",
                        (window, step, canonical(request)))

    def set_reply(self, window, step, reply):
        count = self.db.execute(
            "UPDATE steps SET reply=? WHERE window=? AND step=? AND reply IS NULL",
            (canonical(reply), window, step),
        ).rowcount
        if count != 1:
            raise ValueError("子步回复重复提交")

    def set_tools(self, window, step, tools):
        count = self.db.execute(
            "UPDATE steps SET tools=? WHERE window=? AND step=? AND tools IS NULL",
            (canonical(tools), window, step),
        ).rowcount
        if count != 1:
            raise ValueError("工具结果重复提交")

    def decision(self, window):
        row = self.db.execute("SELECT receipt FROM decisions WHERE window=?", (window,)).fetchone()
        return self.decode(row[0]) if row else None

    def evidence(self, window):
        records = [
            self.decode(row[0]) for row in self.db.execute(
                "SELECT result FROM windows WHERE id<? AND phase='settled' ORDER BY id",
                (window,),
            )
        ]
        final = {
            update["window"]: update["status"] for record in records
            for update in record["evidence_updates"]
        }
        return [
            dict(record["public"], final_status=final.get(record["public"]["window"],
                                                          record["public"]["decision"]))
            for record in records
        ]
