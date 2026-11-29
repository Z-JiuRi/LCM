import unittest

import numpy as np

from ..env.measurement import (
    beam_from_csi,
    bootstrap_interval,
    estimate_probe_quality,
    sample_noise,
    simulate_probe,
)


class MeasurementTests(unittest.TestCase):
    def test_noise_and_zero_channel_beam(self):
        noise = sample_noise((200000,), 2.0, 10)
        self.assertAlmostEqual(float(np.mean(abs(noise) ** 2)), 2.0, delta=0.02)
        np.testing.assert_array_equal(sample_noise((4,), 0.0, 10), np.zeros(4))
        with self.assertRaises(ValueError):
            sample_noise((4,), -1, 10)
        beam = beam_from_csi(np.zeros((1, 32, 64), np.complex64))
        np.testing.assert_array_equal(beam[:, 0], np.ones((1, 64)))
        self.assertFalse(beam[:, 1:].any())

    def test_paired_measurements_reproduce_and_reject_bad_beams(self):
        h = sample_noise((2, 32, 64), 1.0, 1)
        beams = np.stack([beam_from_csi(h)] * 2, axis=1)
        args = np.array([0, 8]), 4, 0.1, "paired"
        received = simulate_probe(h, beams, *args)
        self.assertEqual(received.shape, (2, 2, 2, 4))
        np.testing.assert_array_equal(received, simulate_probe(h, beams, *args))
        self.assertFalse(np.array_equal(received[:, 0], received[:, 1]))
        with self.assertRaises(ValueError):
            simulate_probe(h, 2 * beams, *args)

    def test_pilot_estimator_uses_coherent_mean(self):
        y = np.ones((2, 2, 3, 8), np.complex64)
        y[..., ::2] = -1
        np.testing.assert_array_equal(estimate_probe_quality(y, 0.1), np.zeros((2, 2)))
        y[:] = 2
        np.testing.assert_allclose(estimate_probe_quality(y, 0.1), np.log2(1 + (4 - 0.1 / 8) / 0.1))

    def test_spatial_blocks_stay_paired(self):
        base = np.arange(1.0, 9.0)
        q = np.column_stack((base, 1.25 * base))

        def interval(values):
            return bootstrap_interval(values, 31, min_blocks=4, level=0.95)

        np.testing.assert_allclose(interval(q), (0.25, 0.25))
        self.assertEqual(interval(q[:3]), (None, None))
        self.assertEqual(interval(q * 0), (None, None))
