"""阶段转移规则与 PublicState 序列化的测试。"""

import json
import unittest

from src.manager.core.state import Evidence, Phase, PublicState, check_transition
from src.manager.core.types import ManagerError


class StateTests(unittest.TestCase):
    def test_legal_and_illegal_transitions(self):
        self.assertEqual(
            check_transition(Phase.OBSERVE, Phase.AWAIT_POSTCHECK), Phase.AWAIT_POSTCHECK
        )
        self.assertEqual(check_transition('await_postcheck', 'done'), Phase.DONE)
        for current, new in (
            (Phase.OBSERVE, Phase.DONE),
            (Phase.DONE, Phase.OBSERVE),
            (Phase.POSTCHECKED, Phase.AWAIT_POSTCHECK),
        ):
            with self.subTest(current=current, new=new):
                with self.assertRaises(ManagerError):
                    check_transition(current, new)

    def test_public_state_serializes_for_future_llm_prompt(self):
        state = PublicState(
            'base',
            'base',
            3,
            False,
            Phase.OBSERVE,
            {'calls': 16},
            Evidence(train_id='ref-1', audit={'conflict': False}),
        )
        data = json.loads(json.dumps(state.to_dict()))
        self.assertEqual(data['phase'], 'observe')
        self.assertEqual(data['evidence']['train_id'], 'ref-1')
        self.assertIsNone(data['evidence']['candidate'])


if __name__ == '__main__':
    unittest.main()
