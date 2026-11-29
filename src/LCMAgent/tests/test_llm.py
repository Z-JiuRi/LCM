"""LLM 候选策略：重询循环、假端点在线调用、录制与回放、门控和密钥隔离。不访问外部网络。"""

import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from ..engine.session import Evidence, Rules, Session
from ..policies import llm
from ..policies.base import PolicyUnavailable

FAKE_KEY = "sk-test-not-a-real-key"


def cards():
    return {
        name: SimpleNamespace(
            name=name, val_source="val", identity=name + "-v1", max_bits=bits,
            val_nmse_db=prior,
            config=SimpleNamespace(mode="plain", architecture=arch, quant_bits=q),
        )
        for name, arch, bits, q, prior in (
            ("safe", "crnet", 256, 1, -4.0),
            ("a", "crnet", 512, 2, -8.0),
            ("b", "transnet", 512, 2, -7.0),
            ("c", "csinet_plus", 512, 2, -6.0),
        )
    }


class FakeEndpoint:
    """本地 OpenAI 兼容端点：按 reply(request_json) 的返回值作答；可设延迟或状态码。"""

    def __init__(self, reply, *, delay=0.0, status=200):
        outer = self
        self.requests, self.headers = [], []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                outer.headers.append(dict(self.headers))
                time.sleep(delay)
                if status != 200:
                    self.send_response(status)
                    self.end_headers()
                    return
                content = reply(body)
                data = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.settings = dict(base_url=f"http://127.0.0.1:{self.server.server_port}/v1",
                             api_key=FAKE_KEY, model="fake-model")

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def first_listed(body):
    """按提示中的候选顺序选第一个，模拟一个确定的 LLM。"""
    payload = json.loads(body["messages"][1]["content"])
    names = [c["name"] for c in payload["candidates"]][: payload["limit"]]
    return "```json\n" + json.dumps({"candidates": names, "rationale": "first"}) + "\n```"


class RequeryLoopTests(unittest.TestCase):
    def session(self, policy, **rules):
        return Session(cards(), "safe", cards(), Rules(selection="requery", **rules), policy=policy)

    def test_reject_requeries_with_settled_history_and_fixed_attempts(self):
        policy = Mock()
        policy.shortlist.side_effect = [("a",), ("b",), ("c",)]
        s = self.session(policy)
        w = s.begin("p1", 1024, 2048)
        context, offered = policy.shortlist.call_args.args
        self.assertEqual((context.limit, context.attempt, context.history), (1, 1, ()))
        self.assertEqual({c.name for c in offered}, {"a", "b", "c"})
        self.assertEqual(s.finish(Evidence(w, 16, -0.1, -0.05)), "reject")
        w = s.begin("p1", 1024, 2048)
        context, offered = policy.shortlist.call_args.args
        self.assertEqual((w.trigger, w.peer, context.attempt), ("requery", "b", 2))
        self.assertNotIn("a", {c.name for c in offered})
        self.assertEqual(len(context.history), 1)
        self.assertEqual((context.history[0].peer, context.history[0].decision), ("a", "reject"))
        self.assertEqual(s.finish(Evidence(w, 2, 0.1, 0.2)), "inconclusive")
        # 每次触发至多试 shortlist=2 个候选，用完进入冷却，不再询问策略
        for _ in range(3):
            self.assertIsNone(s.begin("p1", 1024, 2048).peer)
            s.finish()
        self.assertEqual(policy.shortlist.call_count, 2)

    def test_prepare_ends_round_and_postcheck_comes_first(self):
        policy = Mock()
        policy.shortlist.return_value = ("b",)
        s = self.session(policy)
        w = s.begin("p1", 1024, 2048)
        self.assertEqual(s.finish(Evidence(w, 16, 0.05, 0.1)), "prepare")
        w = s.begin("p1", 1024, 2048, ack=s.pending)
        self.assertEqual((w.active, w.peer, w.purpose), ("b", "safe", "postcheck"))
        self.assertEqual(s.finish(Evidence(w, 16, -0.01, 0.03)), "confirm")
        self.assertEqual([o.purpose for o in s.history], ["validate", "postcheck"])
        self.assertEqual(policy.shortlist.call_count, 1)

    def test_unavailable_policy_keeps_service_without_spending(self):
        for error, reason in ((PolicyUnavailable("cache_miss"), "policy_cache_miss"),
                              (TimeoutError(), "policy_timeout")):
            policy = Mock()
            policy.shortlist.side_effect = error
            s = self.session(policy)
            w = s.begin("p1", 1024, 2048)
            self.assertEqual((w.active, w.peer, w.reason), ("safe", None, reason))
            self.assertEqual((s.finish(), s.spent_probes), ("hold", 0))

    def test_queue_mode_is_unchanged(self):
        policy = Mock()
        policy.shortlist.return_value = ("a", "b")
        s = Session(cards(), "safe", cards(), Rules(), policy=policy)
        w = s.begin("p1", 1024, 2048)
        self.assertEqual(policy.shortlist.call_args.args[0].limit, 2)
        s.finish(Evidence(w, 16, -0.1, -0.05))
        self.assertEqual(s.begin("p1", 1024, 2048).peer, "b")
        self.assertEqual(policy.shortlist.call_count, 1)


class LivePolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def endpoint(self, reply=first_listed, **kw):
        server = FakeEndpoint(reply, **kw)
        self.addCleanup(server.close)
        return server

    def drive(self, policy):
        """固定的窗口序列：首个候选被拒、重询、第二个通过并上线复核。"""
        s = Session(cards(), "safe", cards(), Rules(selection="requery"), policy=policy)
        trace = []
        for low in (-0.1, 0.05, -0.01):
            w = s.begin("parcel-0007", 1024, 2048, ack=s.pending)
            decision = s.finish(Evidence(w, 16, low, low + 0.05) if w.peer else None)
            trace.append((w.purpose, w.active, w.peer, w.reason, decision))
        return trace

    def test_env_file_parsing_never_echoes_values(self):
        path = self.root / ".env"
        path.write_text("# comment\nbase_url='http://x'\nAPI_KEY=upper\nmodel=m\n")
        with self.assertRaises(ValueError) as caught:
            llm.load_env(path)
        self.assertIn("api_key", str(caught.exception))
        self.assertNotIn("upper", str(caught.exception))
        path.write_text(f'base_url="http://x"\napi_key={FAKE_KEY}\nmodel=m\n')
        self.assertEqual(llm.load_env(path)["base_url"], "http://x")

    def test_live_call_record_and_replay_reproduce_the_session(self):
        server = self.endpoint()
        record = self.root / "calls.jsonl"
        live = llm.LivePolicy(server.settings, timeout=5, record=record)
        trace = self.drive(live)
        live.close()
        self.assertEqual([t[4] for t in trace], ["reject", "prepare", "confirm"])
        self.assertEqual(server.headers[0]["Authorization"], "Bearer " + FAKE_KEY)
        self.assertEqual(server.requests[0]["model"], "fake-model")
        prompt = json.loads(server.requests[1]["messages"][1]["content"])
        self.assertEqual(prompt["region"], "R1")
        self.assertEqual(prompt["history"][0]["decision"], "reject")
        text = record.read_text()
        for secret in (FAKE_KEY, "127.0.0.1", "parcel-0007", "ue_indices", "nmse_linear"):
            self.assertNotIn(secret, text)
        self.assertEqual(live.describe()["calls"], 2)
        replayed = llm.ReplayPolicy(record)
        self.assertEqual(self.drive(replayed), trace)
        self.assertEqual(replayed.describe()["cache_misses"], 0)
        # 上下文不同（预算变了）时不复用旧回复
        s = Session(cards(), "safe", cards(), Rules(selection="requery"),
                    policy=llm.ReplayPolicy(record))
        self.assertEqual(s.begin("parcel-0007", 1024, 1600).reason, "policy_cache_miss")
        with self.assertRaises(FileExistsError):
            llm.LivePolicy(server.settings, record=record)

    def test_endpoint_failures_hold_service_and_are_replayed(self):
        cases = (
            (dict(delay=1.0), "policy_timeout"),
            (dict(status=500), "policy_http_500"),
            (dict(reply=lambda body: "no json here"), "policy_malformed_response"),
            (dict(reply=lambda body: '{"candidates": "a"}'), "policy_malformed_response"),
        )
        for options, reason in cases:
            with self.subTest(reason=reason, options=list(options)):
                server = self.endpoint(**options)
                record = self.root / f"{reason}-{len(server.requests)}-{id(options)}.jsonl"
                live = llm.LivePolicy(server.settings, timeout=0.3, record=record)
                s = Session(cards(), "safe", cards(), Rules(selection="requery"), policy=live)
                w = s.begin("p", 1024, 2048)
                live.close()
                self.assertEqual((w.active, w.peer, w.reason), ("safe", None, reason))
                s = Session(cards(), "safe", cards(), Rules(selection="requery"),
                            policy=llm.ReplayPolicy(record))
                self.assertEqual(s.begin("p", 1024, 2048).reason, reason)

    def test_out_of_set_or_overlong_replies_are_blocked_by_the_session(self):
        for names in (["float"], ["a", "b"], ["safe"]):
            with self.subTest(names=names):
                server = self.endpoint(reply=lambda body, n=names: json.dumps({"candidates": n}))
                live = llm.LivePolicy(server.settings, timeout=5)
                s = Session(cards(), "safe", cards(), Rules(selection="requery"), policy=live)
                w = s.begin("p", 1024, 2048)
                self.assertEqual((w.peer, w.reason, s.spent_probes), (None, "invalid_proposal", 0))


if __name__ == "__main__":
    unittest.main()
