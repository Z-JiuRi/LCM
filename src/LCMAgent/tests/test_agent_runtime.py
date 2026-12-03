"""合成会话的工具批次、故障恢复与轨迹复算。"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from ..agent.engine import AgentSession, monitor_pilots
from ..agent.model import NativeClient, RecordedClient, failure, parse_reply, success
from ..agent.runtime import Runtime, Schedule
from ..agent.storage import Journal
from ..engine.session import Evidence, Rules
from ..policies.llm import Config


def profile(name, bits, score):
    return SimpleNamespace(
        identity=name + "-version", max_bits=bits, val_source="dev", val_nmse_db=score,
        config=SimpleNamespace(mode="plain", architecture="crnet", quant_bits=1),
    )


class Script:
    def complete(self, req, window, step):
        tools = {
            1: [
                ("list_candidates", {}),
                ("request_monitor", {}),
            ],
            2: [("hold", {})],
        }
        selected = tools[window]
        if window == 1 and step:
            selected = [("request_monitor", {})]
        return success([dict(name=name, arguments=args, id=f"{window}-{step}-{i}")
                        for i, (name, args) in enumerate(selected)])


class Radio:
    def __init__(self, fail=False):
        self.fail = fail
        self.last = None

    def restore_packet(self, saved):
        self.last = saved

    def packet_checkpoint(self):
        return self.last

    def measure(self, window, rows, rules, *, delayed, monitor_requested):
        if self.fail:
            raise RuntimeError("measurement interrupted")
        dropped = self.last["rows"] if delayed and self.last else 0
        self.last = {"rows": len(rows)}
        pair = Evidence(window, len(rows), 0.1, 0.2) if window.peer else None
        return pair, dict(
            service_bits=128, shadow_bits=128 if pair else 0, pilot_symbols=0,
            max_service_bits=128, max_pair_bits=256 if pair else 0, stale_reports_dropped=dropped,
            **(dict(monitor_pilot_symbols=monitor_pilots(len(rows)), service_quality=7.0)
               if monitor_requested else {}),
        ), 0.5


class AgentRuntimeTests(TestCase):
    def session(self, **rules):
        profiles = {"base": profile("base", 128, -6), "other": profile("other", 128, -10)}
        return AgentSession(profiles, "base", profiles, Rules(**rules), monitor_pilots(16))

    def create(self, journal, radio, model):
        return Runtime(journal, lambda: self.session(probe_windows=0), radio, model,
                       {}, {"entries": []}, "test")

    def test_monitor_after_resume_and_offline(self):
        s1 = Schedule(1, "region-1", 128, 256, 16)
        s2 = Schedule(2, "region-1", 128, 256, 16, delayed=True)
        rows = list(range(16))
        with TemporaryDirectory() as path:
            file = Path(path) / "state.sqlite"
            journal = Journal(file, {"input": 1})
            self.addCleanup(journal.close)
            runtime = self.create(journal, Radio(fail=True), Script())
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                runtime.run(s1, "parcel-0015", (rows,))
            self.assertEqual(journal.window(1)["phase"], "admitted")
            self.assertEqual(json.loads(journal.steps(1)[0]["tools"][1]["content"])["reason"],
                             "submit_alone")
            with self.assertRaisesRegex(ValueError, "使用"):
                Journal(file, {"input": 1}, resume=True)
            journal.close()
            resumed = Journal(file, {"input": 1}, resume=True)
            self.addCleanup(resumed.close)
            runtime = self.create(resumed, Radio(), Script())
            first = runtime.run(s1, "parcel-0015", (rows,))
            self.assertEqual(runtime.run(s1, "parcel-0015", (rows,)), first)
            second = runtime.run(s2, "parcel-0015", (rows,))
            self.assertEqual(first["event"]["monitor_pilot_symbols"], 512)
            self.assertEqual(second["event"]["trigger"], "monitor_ready")
            self.assertEqual(second["event"]["stale_reports_dropped"], 16)
            self.assertEqual(resumed.window(2)["state"]["spent_pilots"], 512)
            tape = runtime.trace()

            replay = Journal(":memory:", {"input": 1})
            self.addCleanup(replay.close)
            offline = self.create(replay, Radio(), RecordedClient({}, tape))
            self.assertEqual(offline.run(s1, "parcel-0015", (rows,)), first)
            self.assertEqual(offline.run(s2, "parcel-0015", (rows,)), second)
            self.assertEqual(offline.trace(), tape)

    def test_crash_after_tool_reply_reuses_recorded_model_output(self):
        calls = []

        def monitor_only(request, window, step):
            calls.append((window, step))
            return success([dict(id="m", name="request_monitor", arguments={})])

        schedule = Schedule(1, "region-1", 128, 256, 16)
        rows = list(range(16))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite"
            journal = Journal(path, {"input": 1})
            model = SimpleNamespace(complete=monitor_only)
            runtime = self.create(journal, Radio(), model)
            try:
                with patch.object(journal, "set_tools", side_effect=RuntimeError("crash")):
                    with self.assertRaisesRegex(RuntimeError, "crash"):
                        runtime.run(schedule, "parcel-0015", (rows,))
                self.assertEqual(journal.window(1)["phase"], "deciding")
                self.assertIsNone(journal.decision(1))
                self.assertIsNotNone(journal.steps(1)[0]["reply"])
            finally:
                journal.close()
            resumed = Journal(path, {"input": 1}, resume=True)
            try:
                result = self.create(resumed, Radio(), model).run(schedule, "parcel-0015", (rows,))
                self.assertEqual(calls, [(1, 0)])
                self.assertEqual(result["event"]["monitor_pilot_symbols"], 512)
                self.assertEqual(resumed.window(1)["state"]["spent_pilots"], 512)
            finally:
                resumed.close()

    def test_release_postcheck_on_ack_loss_and_budget_change(self):
        for changed in (False, True):
            session = self.session(probe_windows=3)
            snap = session.open(region="r1", cap=128, pair_cap=256, ack=True,
                                link_bad=False, rows=16, allow_probe=True)
            self.assertEqual(session.apply(snap, "request_probe", {"candidate": "c1"})["status"],
                             "accepted")
            cost = dict(service_bits=128, shadow_bits=128, max_service_bits=128, max_pair_bits=256)
            self.assertEqual(session.settle(Evidence(session.open_window, 16, 0.1, 0.2), cost)[0],
                             "prepare")
            self.assertTrue(session.postcheck_reserved)
            session.open(region="r2" if changed else "r1", cap=128, pair_cap=256,
                         ack=changed, link_bad=False, rows=16, allow_probe=True)
            self.assertFalse(session.postcheck_reserved)
            self.assertEqual(session.spent_probes, 1)

    def test_model_timeout_is_replayed_as_terminal(self):
        journal = Journal(":memory:", {})
        self.addCleanup(journal.close)
        model = SimpleNamespace(complete=lambda *args: failure("model_timeout", 60000))
        schedule = Schedule(1, "region-1", 128, 256, 16)
        runtime = self.create(journal, Radio(), model)
        result = runtime.run(schedule, "parcel-0015", (list(range(16)),))
        self.assertEqual(result["event"]["policy_status"], "model_timeout")
        replay = Journal(":memory:", {})
        self.addCleanup(replay.close)
        recorded = self.create(replay, Radio(), RecordedClient({}, runtime.trace()))
        self.assertEqual(recorded.run(schedule, "parcel-0015", (list(range(16)),)), result)

    def test_native_tool_round_trip_and_null_calls(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append(body)
                reply = {"choices": [{"message": {"tool_calls": [
                    {"id": "op", "type": "function",
                     "function": {"name": "request_monitor", "arguments": "{}"}},
                ]}, "finish_reason": "tool_calls"}]}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(reply).encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                endpoint = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
                journal = Journal(":memory:", {})
                self.addCleanup(journal.close)
                runtime = self.create(journal, Radio(), NativeClient(Config(endpoint, "mock", "mock")))
                one = runtime.run(Schedule(1, "region-1", 128, 256, 16), "parcel-0015", (list(range(16)),))
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(one["event"]["monitor_pilot_symbols"], 512)
        self.assertIn("tools", received[0])
        self.assertNotIn("response_format", received[0])
        self.assertEqual(parse_reply({"choices": [
            {"finish_reason": "stop", "message": {"tool_calls": None}}
        ]}), ([], {}))
