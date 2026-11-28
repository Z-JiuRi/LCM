"""账本测试：预算上限、请求幂等、过期/未知结果不能上线、真实切换与回退、用户用途冲突。"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from src.manager.core.types import (
    Action,
    Cost,
    EffectEstimate,
    ManagerError,
    ModelRef,
    ToolResult,
    ValidationReport,
)
from src.manager.engine.ledger import Runtime


class FakeModel:
    def eval(self):
        return self


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = SimpleNamespace(
            reference_limit=64,
            probe_limit=96,
            candidate_limit=2,
            update_steps=50,
            call_limit=16,
            management_seconds=600.0,
            train_users=32,
            audit_users=16,
            validation_users=8,
            repair_users=16,
            post_users=8,
        )
        self.ref = ModelRef(
            'base',
            'base.pt',
            {
                'encoder': 'transnet',
                'decoder': 'transnet',
                'channel': 2,
                'nt': 32,
                'nc': 64,
                'cr': 16,
                'd_model': 64,
                'dim_feedforward': 64,
                'hidden': 16,
                'num_blocks': 2,
            },
            'enc',
            'dec',
        )
        self.rt = Runtime(self.ref, None, self.cfg, Path(self.tmp.name))
        self.rt.models['base'] = FakeModel()

    def test_budget_96_records(self):
        for i in range(3):
            a = Action(str(i), 'validate', {})
            reservation = self.rt.reserve(str(i), a, Cost(probes=32, calls=1))
            self.rt.settle(reservation, Cost(probes=32, calls=1), 'ok')
        with self.assertRaises(ManagerError):
            self.rt.reserve('four', Action('four', 'validate'), Cost(probes=1, calls=1))
        self.assertEqual(self.rt.budget.probes_used, 96)

    def test_idempotent_request(self):
        a = Action('one', 'audit')
        r = self.rt.reserve('one', a, Cost(calls=1))
        self.rt.settle(r, Cost(calls=1), 'ok')
        self.rt.results['one'] = ToolResult('ok')
        self.assertIsInstance(self.rt.reserve('one', a, Cost(calls=1)), ToolResult)
        self.assertEqual(self.rt.budget.calls_used, 1)
        with self.assertRaises(ManagerError):
            self.rt.reserve('one', Action('one', 'fit'), Cost(calls=1))

    def test_stale_unknown_and_actual_apply_rollback(self):
        candidate = ModelRef(
            'candidate', 'candidate.pt', self.ref.model_config, 'enc', 'new', parent_id='base'
        )
        self.rt.candidates['candidate'] = candidate
        self.rt.models['candidate'] = FakeModel()
        from unittest.mock import Mock

        self.rt.verify_live_model = Mock()
        effect = EffectEstimate(0.1, 0.05, 0.15, 8)
        for outcome, expiry in [('unknown', 2), ('pass', -1)]:
            report = ValidationReport('v', 'new', 'dec', effect, effect, outcome, {}, 0, expiry)
            self.rt.validations['v'] = report
            with self.assertRaises(ManagerError):
                self.rt.activate('candidate', 'v', 'base')
        self.rt.validations['v'] = ValidationReport(
            'v', 'new', 'dec', effect, effect, 'pass', {}, 0, 2
        )
        self.rt.activate('candidate', 'v', 'base')
        self.assertEqual(self.rt.active_ref.id, 'candidate')
        self.rt.rollback('candidate', 'degraded')
        self.assertEqual(self.rt.active_ref.id, 'base')

    def test_role_overlap_rejected(self):
        self.rt.claim_rows([1, 2], 'train', 'a')
        self.rt.claim_rows([1], 'repair', 'b')
        with self.assertRaises(ManagerError):
            self.rt.claim_rows([2], 'validate', 'c')

    def test_settlement_atomic_and_nonfinite_cost_rejected(self):
        r = self.rt.reserve('atomic', Action('atomic', 'audit'), Cost(references=1, calls=1))
        with self.assertRaises(ManagerError):
            self.rt.settle(r, Cost(references=1, probes=1, calls=1), 'failed')
        self.assertEqual(self.rt.budget.references_used, 0)
        self.rt.settle(r, Cost(references=1, calls=1), 'ok')
        with self.assertRaises(ManagerError):
            self.rt.reserve('nan', Action('nan', 'audit'), Cost(seconds=float('nan')))
        with self.assertRaises(ManagerError):
            self.rt.claim_rows([1, 1], 'train', 'duplicate')
