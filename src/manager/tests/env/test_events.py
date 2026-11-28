"""P5 边界行为测试：事件起点可配置、repair 子批次绑定父输入、模拟器不暴露输入登记表。"""

import unittest

import numpy as np

from src.manager.core.types import ManagerError
from src.manager.env.simulator import Simulator
from src.manager.tests.fixtures import Store, plan
from src.manager.tools.audit import replace_references

NOISE = dict(reference_power=1.0, measurement_variance=0.01, probe_noise_power=0.1, seed=5)


class EventAndSubsetTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.plan = plan()

    def test_event_start_window_is_configurable(self):
        clean = Simulator(self.store, self.plan, {}, NOISE)
        noisy = Simulator(
            self.store,
            self.plan,
            {'kind': 'label_noise', 'label_noise_multiplier': 100.0, 'start_window': 3},
            NOISE,
        )
        for window, should_differ in ((2, False), (3, True)):
            with self.subTest(window=window):
                a = clean.input_for(self.plan.train, 'k', window=window)
                b = noisy.input_for(self.plan.train, 'k', window=window)
                ra = clean.reference_for(a.batch_id, 'A', 'train', 'r', window=window)
                rb = noisy.reference_for(b.batch_id, 'A', 'train', 'r', window=window)
                self.assertEqual(not np.array_equal(ra.target, rb.target), should_differ)

    def test_default_onset_matches_design_window_11(self):
        sim = Simulator(self.store, self.plan, {'kind': 'shared_bias'}, NOISE)
        early = sim.input_for(self.plan.train, 'k', window=10)
        late = sim.input_for(self.plan.train, 'k', window=11)
        self.assertFalse(np.allclose(early.x, late.x))

    def test_subset_keeps_parent_input_and_binds_repair(self):
        sim = Simulator(self.store, self.plan, {}, NOISE)
        self.assertFalse(hasattr(sim, 'inputs'))
        parent = sim.input_for(self.plan.train, 'train')
        train_refs = sim.reference_for(parent.batch_id, 'A', 'train', 'train')
        rows = parent.rows[[3, 1]]
        subset = sim.subset_input(parent.batch_id, rows, 'repair')
        self.assertEqual(subset.batch_id, parent.batch_id + ':repair')
        np.testing.assert_array_equal(subset.x, parent.x[[1, 3]])
        repair = sim.reference_for(subset.batch_id, 'B', 'repair', 'repair')
        merged = replace_references(train_refs, repair)
        self.assertEqual(merged.input_id, parent.batch_id)
        np.testing.assert_array_equal(merged.target[[1, 3]], repair.target)
        with self.assertRaises(ManagerError):
            sim.subset_input(parent.batch_id, np.array([999]), 'repair')
        with self.assertRaises(ManagerError):
            sim.subset_input('unknown', rows, 'repair')


if __name__ == '__main__':
    unittest.main()
