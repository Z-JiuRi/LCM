"""测量模型测试：可逆变换、尺度只来自测量、噪声与调用顺序无关、共同偏差、探测不含真值字段。"""

import unittest
from dataclasses import fields, replace

import numpy as np

from src.manager.core.types import ManagerError, ProbeRequest
from src.manager.env.measurement import (
    beam_from_csi,
    derive_seed,
    estimate_probe_quality,
    fit_noise_reference,
    make_input,
    make_reference,
    sample_noise,
)
from src.manager.env.simulator import Simulator
from src.manager.env.transforms import observed_scale, to_network, to_physical
from src.manager.tests.fixtures import Store, plan


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.h = sample_noise((8, 32, 64), 1e-14, 5)
        self.store = Store()
        self.plan = plan()
        self.noise = dict(
            reference_power=1.0, measurement_variance=0.01, probe_noise_power=0.1, seed=37
        )

    def test_transform_roundtrip(self):
        scale = observed_scale(self.h)
        x = to_network(self.h, scale)
        restored = to_physical(x, scale)
        self.assertEqual(x.dtype, np.float32)
        self.assertTrue(x.flags.c_contiguous)
        np.testing.assert_allclose(restored, self.h, atol=1e-13, rtol=2e-5)
        self.assertLess(abs(np.mean(x.astype(float) ** 2) - 0.5), 1e-6)
        with self.assertRaises(ManagerError):
            observed_scale(np.zeros_like(self.h))

    def test_scale_from_input_only(self):
        rows = np.arange(8)
        measured = make_input(self.h, rows, 'A', 'key', variance=1e-14)
        reference = make_reference(self.h * 3, measured, 'B', 'train', 'reference')
        np.testing.assert_allclose(
            to_physical(reference.target, measured.scales), self.h * 3, rtol=1e-5, atol=1e-13
        )
        self.assertFalse(np.allclose(measured.scales / observed_scale(self.h), 1))
        self.assertGreater(float(np.mean(reference.target**2)), 1.0)

    def test_noise_key_order_invariant(self):
        sim = Simulator(self.store, self.plan, {}, self.noise)
        one = sim.input_for(self.plan.train, 'train')
        sim.input_for(self.plan.audit, 'audit')
        two = sim.input_for(self.plan.train, 'train')
        np.testing.assert_array_equal(one.x, two.x)
        reversed_batch = sim.input_for(self.plan.train.rows[::-1], 'train')
        np.testing.assert_array_equal(one.x, reversed_batch.x[::-1])
        self.assertEqual(
            derive_seed(1, 'e', 3, 'p', 'A', 'o'), derive_seed(1, 'e', 3, 'p', 'A', 'o')
        )
        self.assertNotEqual(
            derive_seed(1, 'e', 3, 'p', 'A', 'o'), derive_seed(1, 'e', 3, 'p', 'B', 'o')
        )

    def test_policy_run_id_does_not_change_noise(self):
        first = Simulator(self.store, self.plan, {}, self.noise)
        second = Simulator(
            self.store, replace(self.plan, episode_id='different-policy-run'), {}, self.noise
        )
        a = first.input_for(self.plan.train, 'paired-input')
        b = second.input_for(self.plan.train, 'paired-input')
        np.testing.assert_array_equal(a.x, b.x)

    def test_shared_bias_not_independent(self):
        sim = Simulator(
            self.store,
            self.plan,
            {'kind': 'shared_bias', 'phase_std_deg': 65},
            {**self.noise, 'measurement_variance': 0.0},
        )
        measured = sim.input_for(self.plan.train, 'input', window=11)
        reference = sim.reference_for(measured.batch_id, 'B', 'train', 'reference', window=11)
        np.testing.assert_allclose(reference.target, measured.x, atol=1e-6)
        self.assertGreater(
            float(np.mean(abs(to_physical(measured.x, measured.scales) - self.store.h[:32]) ** 2)),
            0.1,
        )
        self.assertFalse(hasattr(measured, 'event_spec'))

    def test_probe_no_truth_fields(self):
        sim = Simulator(self.store, self.plan, {}, self.noise)
        rows = self.plan.target_validation[0].rows
        h = self.store.h[rows]
        beams = np.stack([beam_from_csi(h), beam_from_csi(h)], axis=1)
        request = ProbeRequest(
            ('old', 'new'), 'target', rows, np.arange(0, 64, 8), 8, 'validate', 'once'
        )
        batch = sim.probe_for(request, beams)
        self.assertEqual(
            {f.name for f in fields(batch)},
            {'received', 'rows', 'tones', 'model_hashes', 'noise_power', 'receipt_id'},
        )
        self.assertEqual(batch.received.shape, (8, 2, 8, 8))
        self.assertEqual(estimate_probe_quality(batch.received, batch.noise_power).shape, (8, 2))
        self.assertFalse(np.array_equal(batch.received[:, 0], batch.received[:, 1]))
        np.testing.assert_array_equal(sim.probe_for(request, beams).received, batch.received)

    def test_mean_received_quality(self):
        # Zero sample mean despite large sample energy: mean-power estimator would
        # report a spurious positive signal. The specified estimator reports zero.
        received = np.ones((2, 2, 3, 8), np.complex64)
        received[..., ::2] = -1
        np.testing.assert_array_equal(estimate_probe_quality(received, 0.1), np.zeros((2, 2)))
        received[:] = 2
        np.testing.assert_allclose(
            estimate_probe_quality(received, 0.1), np.log2(1 + (4 - 0.1 / 8) / 0.1)
        )

    def test_noise_and_beam_edges(self):
        noise = sample_noise((200000,), 2.0, 10)
        self.assertAlmostEqual(float(np.mean(abs(noise) ** 2)), 2.0, delta=0.02)
        self.assertAlmostEqual(float(np.var(noise.real)), 1.0, delta=0.02)
        np.testing.assert_array_equal(sample_noise((4,), 0.0, 10), np.zeros(4))
        with self.assertRaises(ManagerError):
            sample_noise((4,), -1.0, 10)
        beams = beam_from_csi(np.zeros((1, 32, 64), np.complex64))
        np.testing.assert_array_equal(beams[:, 0], np.ones((1, 64)))
        self.assertEqual(float(np.sum(abs(beams[:, 1:]))), 0.0)
        self.assertAlmostEqual(fit_noise_reference(np.ones((2, 32, 64), np.complex64) * 2), 4.0)

    def test_unavailable_and_purpose_authorization(self):
        sim = Simulator(self.store, self.plan, {'kind': 'unavailable'}, self.noise)
        batch = sim.input_for(self.plan.train, 'input')
        reads = self.store.reads
        with self.assertRaises(ManagerError):
            sim.reference_for(batch.batch_id, 'B', 'train', 'ref')
        self.assertEqual(self.store.reads, reads)
        with self.assertRaises(ManagerError):
            sim.reference_for(batch.batch_id, 'A', 'audit', 'ref')
        with self.assertRaises(ManagerError):
            sim.input_for(np.array([999]), 'bad')
