"""审计与监测测试：配对与残差、复测替换、冲突/过期/非有限标签、连续窗口告警。"""

import unittest
from dataclasses import replace
from types import SimpleNamespace

import numpy as np

from src.manager.core.constants import TRANSFORM_ID
from src.manager.core.types import FeedbackBatch, ManagerError, ReferenceBatch
from src.manager.env.simulator import Simulator
from src.manager.env.transforms import to_physical
from src.manager.tests.fixtures import Store, plan
from src.manager.tools.audit import (
    audit_training_batch,
    compute_residuals,
    make_training_batch,
    replace_references,
    select_repair_rows,
    validate_pairs,
)
from src.manager.tools.monitoring import (
    AlarmState,
    monitor_window,
    should_emergency_hold,
    update_alarm,
)


class AuditMonitorTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.plan = plan()
        self.sim = Simulator(
            self.store,
            self.plan,
            {},
            dict(reference_power=1.0, measurement_variance=0.0, probe_noise_power=0.1, seed=4),
        )
        self.x = self.sim.input_for(self.plan.train, 'train')
        self.ax = self.sim.input_for(self.plan.audit, 'audit')
        self.refs = self.sim.reference_for(self.x.batch_id, 'A', 'train', 'refs')
        self.arefs = self.sim.reference_for(self.ax.batch_id, 'B', 'audit', 'refs')
        self.fb = FeedbackBatch(
            'fb',
            self.x.rows,
            np.ones((32, 256), np.float32),
            self.x.scales,
            'encoder',
            TRANSFORM_ID,
            self.x.batch_id,
        )

    def test_pairs_and_residuals(self):
        self.assertTrue(validate_pairs(self.fb, self.refs).valid)
        np.testing.assert_array_equal(compute_residuals(self.x, self.refs), np.zeros(32))
        with self.assertRaises(ManagerError):
            validate_pairs(self.fb, replace(self.refs, rows=self.refs.rows[::-1]))
        with self.assertRaises(ManagerError):
            validate_pairs(replace(self.fb, input_id='wrong'), self.refs)

    def test_audit_weights_repair_and_independence(self):
        target = self.refs.target.copy()
        target[0] *= 10
        damaged = replace(self.refs, target=target)
        report = audit_training_batch(self.x, damaged, self.ax, self.arefs, {})
        self.assertTrue(report.sufficient)
        self.assertFalse(report.valid_mask[0])
        self.assertEqual(select_repair_rows(report).tolist(), [0])
        training = make_training_batch(self.fb, damaged, report, 'screened_mse')
        self.assertEqual(training.weights[0], 0)
        self.assertAlmostEqual(float(training.weights.sum()), 1.0)
        repair = ReferenceBatch(
            'repair', self.refs.rows[:1], self.refs.target[:1], 'B', 'repair', self.refs.input_id, 0
        )
        fixed = replace_references(damaged, repair)
        self.assertEqual(len(fixed.rows), len(damaged.rows))
        self.assertIn(self.refs.reference_id, fixed.reference_id)
        np.testing.assert_array_equal(fixed.target, self.refs.target)
        self.assertTrue(audit_training_batch(self.x, fixed, self.ax, self.arefs, {}).sufficient)
        with self.assertRaises(ManagerError):
            replace_references(damaged, replace(repair, rows=np.array([999])))
        with self.assertRaises(ManagerError):
            audit_training_batch(self.x, self.refs, self.x, replace(self.refs, purpose='audit'), {})

    def test_conflict_expiry_nonfinite(self):
        bad = replace(self.refs, target=self.refs.target * 4)
        report = audit_training_batch(self.x, bad, self.ax, self.arefs, {})
        self.assertTrue(report.conflict)
        self.assertFalse(report.sufficient)
        self.assertEqual(len(select_repair_rows(report)), 16)
        self.assertEqual(len(select_repair_rows(report, 100)), 32)
        report = audit_training_batch(self.x, self.refs, self.ax, self.arefs, {'current_window': 3})
        self.assertFalse(report.sufficient)
        with self.assertRaises(ManagerError):
            make_training_batch(self.fb, self.refs, report, 'screened_mse')
        target = self.refs.target.copy()
        target[0] = np.nan
        refs = replace(self.refs, target=target)
        report = audit_training_batch(self.x, refs, self.ax, self.arefs, {})
        self.assertFalse(report.valid_mask[0])
        batch = make_training_batch(self.fb, refs, report, 'residual_weighted')
        self.assertTrue(np.isfinite(batch.target).all())

    def test_monitor_and_distinct_windows(self):
        physical = to_physical(self.x.x, self.x.scales)
        model = SimpleNamespace(model_id='base', decode_feedback=lambda _: physical)
        report = monitor_window(model, self.x, self.fb, {'monitor_threshold': 1.0})
        self.assertLess(report['median'], 1e-10)
        self.assertFalse(should_emergency_hold(report, {}))
        report.update(bad=True, window=1)
        state = update_alarm(AlarmState(), report)
        self.assertFalse(state.alarm)
        self.assertFalse(update_alarm(state, report).alarm)
        state = update_alarm(state, {**report, 'window': 2})
        self.assertTrue(state.alarm)
        self.assertFalse(
            update_alarm(state, {**report, 'window': 3, 'model_id': 'candidate'}).alarm
        )
        self.assertFalse(update_alarm(state, {**report, 'window': 3, 'missing_count': 1}).alarm)
        failed = monitor_window(model, self.x, replace(self.fb, input_id='wrong'), {})
        self.assertTrue(should_emergency_hold(failed, {}))
