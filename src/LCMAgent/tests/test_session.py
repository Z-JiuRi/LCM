import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

from ..engine.session import Evidence, Rules, Session
from ..env.replay import ReportTag, receive


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        def card(name, bits, prior):
            return SimpleNamespace(
                name=name,
                identity=name + "-v1",
                val_source="val",
                max_bits=bits,
                val_nmse_db=prior,
                config=SimpleNamespace(mode="plain", architecture=name, quant_bits=1),
            )

        self.cards = {
            k: card(k, *v)
            for k, v in {
                "safe": (256, -4),
                "a": (512, -8),
                "b": (768, -7),
                "float": (None, -10),
            }.items()
        }
        self.s = Session(self.cards, "safe", self.cards, Rules())

    def start(self, *args, **kw):
        return self.s.begin(*(args or ("A", 1024, 2048)), **kw)

    def finish(self, w, low=0.03, high=0.08, users=16):
        return self.s.finish(Evidence(w, users, low, high))

    def prepare(self):
        w = self.start()
        self.assertEqual((w.active, w.peer), ("safe", "a"))
        self.assertEqual(self.finish(w), "prepare")
        self.assertEqual(self.s.active, "safe")
        return self.s.pending

    def test_switch_and_confirm(self):
        w = self.start(ack=self.prepare())
        self.assertEqual((w.active, w.peer, w.purpose), ("a", "safe", "postcheck"))
        self.assertEqual(self.finish(w, -0.01, 0.02), "confirm")
        self.assertEqual(self.start().active, "a")

    def test_uncertain_or_worse_postcheck_rolls_back(self):
        for bounds in ((-0.04, -0.03), (-0.03, 0.01), (None, None)):
            with self.subTest(bounds=bounds):
                self.setUp()
                w = self.start(ack=self.prepare())
                self.assertEqual(self.finish(w, *bounds), "rollback")
                self.assertEqual(self.s.active, "safe")

    def test_unknown_next_candidate_and_hysteresis(self):
        self.assertEqual(self.finish(self.start(), users=2), "inconclusive")
        w = self.start()
        self.assertEqual(w.peer, "b")
        self.assertEqual(self.finish(w, -0.1, -0.05), "reject")
        for _ in range(2):
            self.assertIsNone(self.start(link_bad=True).peer)
            self.s.finish()
        self.assertIsNotNone(self.start(link_bad=True).peer)

    def test_wrong_ack_or_context_expires_proposal(self):
        ticket = self.prepare()
        w = self.start(ack=replace(ticket, number=ticket.number + 1))
        self.assertEqual((w.active, w.reason), ("safe", "ack_missing_or_stale"))
        self.s.finish()
        w = self.start("B", 256, 256, ack=ticket)
        self.assertEqual((w.active, w.peer), ("safe", None))

    def test_budget_collapse_during_activation_and_recovery(self):
        ticket = self.prepare()
        w = self.start("A", 100, 4096, ack=ticket)
        self.assertIsNone(w.active)
        self.s.finish()
        w = self.start("A", 512, 640)
        self.assertEqual((w.active, w.peer), ("safe", None))

    def test_capability_filter_and_old_evidence(self):
        self.s = Session(self.cards, "safe", {"safe", "float", "b"})
        w = self.start()
        self.assertEqual(w.peer, "b")
        with self.assertRaises(ValueError):
            self.finish(replace(w, generation=w.generation - 1))
        self.assertEqual(self.s.finish(), "inconclusive")

    def test_budget_reserves_postcheck_before_testing(self):
        self.s = Session(self.cards, "safe", self.cards, Rules(probe_windows=2))
        self.assertEqual(self.finish(self.start(), -0.1, 0.01), "reject")
        self.assertEqual(self.start().reason, "probe_budget_reserved_for_postcheck")

    def test_failed_trial_rotates_to_other_candidate(self):
        w = self.start(ack=self.prepare())
        self.assertEqual(self.finish(w, -0.04, -0.03), "rollback")
        for _ in range(2):
            self.start(link_bad=True)
            self.s.finish()
        self.assertEqual(self.start(link_bad=True).peer, "b")

    def test_report_version_checked_before_decode(self):
        tag = ReportTag("a", "id-a", 5, 2)
        model = Mock(profile_name="a", profile_identity="id-a")
        for other in (
            replace(tag, profile="b"),
            replace(tag, generation=1),
            replace(tag, version="old"),
        ):
            with self.assertRaises(ValueError):
                receive(model, tag, other, object())
        model.decode_feedback.assert_not_called()
