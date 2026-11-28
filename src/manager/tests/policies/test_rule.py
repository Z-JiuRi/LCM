"""规则策略测试：相同状态得到相同动作，第二个候选验证失败后停止。"""

import unittest

from src.manager.core.state import Evidence, Phase, PublicState
from src.manager.core.types import Control
from src.manager.policies.rule import RulePolicy


class PolicyTests(unittest.TestCase):
    def make_state(self, **evidence):
        return PublicState(
            'base',
            'base',
            11,
            True,
            Phase.OBSERVE,
            dict(seconds=500, calls=16, candidates=2, references=64, probes=96),
            Evidence(**evidence),
        )

    def test_same_state_same_decision_and_second_candidate_stops(self):
        options = dict(management_start=11, validation_users=8, post_users=8, repair_users=16)
        a = RulePolicy({}, options)
        b = RulePolicy({}, options)
        self.assertEqual(a.decide(self.make_state()), b.decide(self.make_state()))
        s = self.make_state(
            candidate={'id': 'c', 'decoder_hash': 'h'},
            validation={'candidate_hash': 'h', 'outcome': 'unknown'},
        )
        from dataclasses import replace

        s = replace(s, remaining={**s.remaining, 'candidates': 0})
        self.assertIsInstance(a.decide(s), Control)
        self.assertEqual(a.decide(s).name, 'stop')
