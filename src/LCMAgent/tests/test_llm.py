"""验证真实 HTTP 格式、公私字段隔离、离线重现和有界重询。"""

import io
import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ..engine.session import Evidence, Session
from ..policies.base import Candidate, PolicyUnavailable, SelectionContext
from ..policies.llm import Config
from ..policies.transcript import LLMPolicy


@contextmanager
def endpoint():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(
                (
                    self.path,
                    self.headers['Authorization'],
                    json.loads(self.rfile.read(int(self.headers['Content-Length']))),
                )
            )
            content = json.dumps({'candidates': ['a']})
            response = json.dumps({'choices': [{'message': {'content': content}}]}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server.server_port, received
        finally:
            server.shutdown()
            thread.join()


class LLMTests(unittest.TestCase):
    def test_http_and_recorded_replay(self):
        bank = SimpleNamespace(profiles={'a': SimpleNamespace(name='a', identity='id')})
        cards = (Candidate('a', 'crnet', 'eg', 2, 500, -11),)
        ctx = SelectionContext(1, 'private-parcel', 'region_entry', 'safe', 1000, 2000, 1)
        trace = io.StringIO()
        with endpoint() as (port, requests), tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / '.env'
            path.write_text(
                f'base_url="http://127.0.0.1:{port}"\nmodel=mock\napi_key=test-secret\n'
            )
            online = LLMPolicy(trace, bank, {}, config=Config.read(path))
            self.assertEqual(online.shortlist(ctx, cards), ('a',))
            self.assertEqual(requests[0][:2], ('/v1/chat/completions', 'Bearer test-secret'))
            self.assertEqual(requests[0][2]['model'], 'mock')
        for hidden in ('test-secret', 'private-parcel', 'ue_indices', 'private_scores'):
            self.assertNotIn(hidden, trace.getvalue())
        trace.seek(0)
        offline = LLMPolicy(trace, bank, {})
        with patch('src.LCMAgent.policies.transcript.call_model', side_effect=AssertionError):
            self.assertEqual(offline.shortlist(ctx, cards), ('a',))
            with self.assertRaisesRegex(PolicyUnavailable, 'trace_miss'):
                offline.shortlist(replace(ctx, window=2), cards)
        trace.seek(0)
        with self.assertRaisesRegex(ValueError, 'incompatible'):
            LLMPolicy(trace, bank, {'seed': 5})

    def test_followup_only_after_settlement_and_without_replacement(self):
        profiles = {
            n: SimpleNamespace(
                name=n,
                identity=n,
                config=SimpleNamespace(architecture='crnet', mode='plain', quant_bits=1),
                max_bits=10,
                val_nmse_db=-5,
                val_source='val',
            )
            for n in ('safe', 'a', 'b', 'c')
        }
        seen = []

        class First:
            def shortlist(self, ctx, cards):
                seen.append((ctx, cards))
                return (cards[0].name,)

        session = Session(profiles, 'safe', profiles, adaptive=True, policy=First())
        w = session.begin('p', 20, 30)
        self.assertEqual(w.peer, 'a')
        self.assertEqual(session.finish(Evidence(w, 16, -0.1, 0.0), spatial_blocks=8), 'reject')
        w = session.begin('p', 20, 30)
        self.assertEqual((w.peer, w.trigger), ('b', 'probe_followup'))
        ctx, cards = seen[-1]
        self.assertEqual(
            (ctx.limit, ctx.remaining_probes, ctx.history[-1].decision), (1, 7, 'reject')
        )
        self.assertEqual(ctx.history[-1].spatial_blocks, 8)
        self.assertNotIn('a', [c.name for c in cards])
        self.assertEqual(session.finish(), 'inconclusive')
        self.assertIsNone(session.begin('p', 20, 30).peer)
        self.assertEqual(len(seen), 2)
