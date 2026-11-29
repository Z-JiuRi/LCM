"""替换候选策略后，预算、配对验证、ACK 与回退仍由 Session 管理。"""

import unittest
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import Mock

from ..engine.session import Evidence, Rules, Session
from ..policies.base import Candidate, SelectionContext
from ..policies.rule import RulePolicy


class PolicyBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.policy = Mock()
        self.cards = {
            name: SimpleNamespace(
                name=name,
                val_source="val",
                identity=name,
                max_bits=bits,
                val_nmse_db=-6.0,
                config=SimpleNamespace(mode="plain", architecture="crnet", quant_bits=q),
            )
            for name, bits, q in (("safe", 256, 1), ("a", 512, 2), ("b", 768, 3), ("fp", None, 0))
        }

    def session(self):
        return Session(self.cards, "safe", self.cards, policy=self.policy)

    def test_policy_sees_only_feasible_public_cards(self):
        self.policy.shortlist.return_value = ("a",)
        session = self.session()
        w = session.begin("parcel", 800, 900)
        context, candidates = self.policy.shortlist.call_args.args
        self.assertEqual([c.name for c in candidates], ["a"])
        self.assertEqual(context.active, "safe")
        with self.assertRaises(FrozenInstanceError):
            candidates[0].name = "fp"
        self.assertEqual((w.active, w.peer, w.purpose), ("safe", "a", "validate"))
        self.assertEqual(session.finish(Evidence(w, 16, 0.04, 0.08)), "prepare")
        self.assertEqual(session.begin("parcel", 800, 900).active, "safe")

    def test_invalid_proposals_cannot_spend_or_activate(self):
        for proposal in (("fp",), ("b",), ("a", "a"), ["a"], "a", None):
            with self.subTest(proposal=proposal):
                session = self.session()
                self.policy.shortlist.return_value = proposal
                w = session.begin("parcel", 800, 900)
                self.assertEqual((w.active, w.peer, w.reason), ("safe", None, "invalid_proposal"))
                self.assertEqual(session.spent_probes, 0)
                self.assertIsNone(session.pending)

    def test_exhausted_budget_skips_strategy(self):
        session = Session(
            self.cards, "safe", self.cards, Rules(probe_windows=1), policy=self.policy
        )
        w = session.begin("parcel", 800, 900)
        self.policy.shortlist.assert_not_called()
        self.assertIsNone(w.peer)
        self.assertEqual(session.spent_probes, 0)

    def test_policy_timeout_retains_service(self):
        self.policy.shortlist.side_effect = TimeoutError
        session = self.session()
        w = session.begin("parcel", 800, 900)
        self.assertEqual((w.active, w.peer, w.reason), ("safe", None, "policy_timeout"))
        self.assertEqual(session.finish(), "hold")

    def test_rule_shortlist_prefers_distinct_architectures(self):
        cards = (
            Candidate("a", "crnet", "plain", 4, 1024, -7.0),
            Candidate("b", "crnet", "eg", 2, 4219, -10.0),
            Candidate("c", "transnet", "plain", 4, 1024, -6.0),
        )
        context = SelectionContext(1, "new", "region_entry", "safe", 5000, 9000, 2)
        self.assertEqual(RulePolicy().shortlist(context, cards), ("b", "c"))
