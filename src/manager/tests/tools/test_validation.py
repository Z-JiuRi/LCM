"""有噪验证测试：配对 bootstrap、pass/fail/unknown 判定、两域报告绑定、验证用户不可复用。"""

import unittest
from dataclasses import replace

import numpy as np

from src.manager.core.types import (
    EffectEstimate,
    ManagerError,
    ModelRef,
    ProbeBatch,
    ValidationReport,
)
from src.manager.tests.fixtures import CONFIG
from src.manager.tools import validation


def refs():
    old = ModelRef('base', '', dict(CONFIG), 'encoder', 'old')
    new = ModelRef('candidate', '', dict(CONFIG), 'encoder', 'new', parent_id='base')
    return old, new


def probe_fixture():
    old, new = refs()
    request = validation.make_probe_request(
        new, old, {'target': np.arange(8), 'retained': np.arange(8, 16)}, {}, 'fixed-opportunity'
    )
    batches = {}
    for domain, req in request.items():
        received = np.ones((8, 2, 8, 8), np.complex64)
        received[:, 1] = 1.3 if domain == 'target' else 1.0
        batches[domain] = ProbeBatch(
            received, req.rows, req.tones, ('old', 'new'), 0.1, domain + '-receipt'
        )
    return request, batches


class ValidationTests(unittest.TestCase):
    def test_paired_bootstrap_and_insufficient_users(self):
        q = np.column_stack([np.arange(1, 9), np.arange(1, 9) * 1.1])
        effect = validation.paired_effect(q)
        self.assertAlmostEqual(effect.mean, 0.1)
        low, high = validation.bootstrap_interval(q, 12, 30, 0.95)
        self.assertAlmostEqual(low, 0.1)
        self.assertAlmostEqual(high, 0.1)
        self.assertEqual(validation.bootstrap_interval(q[:7], 12, 30, 0.95), (None, None))
        self.assertIsNone(validation.paired_effect(np.zeros((8, 2))).mean)
        with self.assertRaises(ManagerError):
            validation.paired_effect(np.ones((8, 1)))

    def test_validation_decisions_and_severe_upper_bound(self):
        good = EffectEstimate(0.1, 0.08, 0.12, 8)
        stable = EffectEstimate(0.0, -0.01, 0.01, 8)
        bad = EffectEstimate(-0.1, -0.12, -0.08, 8)
        uncertain = EffectEstimate(-0.04, -0.09, 0.01, 8)
        self.assertEqual(validation.decide_validation(good, stable, {}), 'pass')
        self.assertEqual(validation.decide_validation(good, bad, {}), 'fail')
        self.assertEqual(validation.decide_validation(good, uncertain, {}), 'unknown')
        self.assertEqual(
            validation.decide_validation(replace(good, users=2), stable, {}), 'unknown'
        )
        report = ValidationReport('report', 'new', 'old', good, bad, 'fail', {}, 1, 3)
        self.assertEqual(validation.decide_postcheck(report), 'rollback')
        self.assertEqual(validation.decide_postcheck(report, 0.05), 'rollback')
        self.assertEqual(
            validation.decide_postcheck(replace(report, retained=uncertain)), 'unknown'
        )
        self.assertEqual(validation.decide_postcheck(replace(report, retained=stable)), 'keep')

    def test_two_domain_validation_hash_binding_and_missing(self):
        requests, batches = probe_fixture()
        cfg = {'bootstrap_repeats': 30}
        report = validation.validate_candidate(requests, batches, cfg, 4)
        self.assertEqual(
            (report.outcome, report.candidate_hash, report.parent_hash, report.expires_window),
            ('pass', 'new', 'old', 6),
        )
        missing = validation.validate_candidate(requests, {'target': batches['target']}, cfg, 4)
        self.assertEqual(missing.outcome, 'unknown')
        outside = validation.validate_candidate(
            requests, batches, {**cfg, 'calibrated_noise_range': [1.0, 2.0]}, 4
        )
        self.assertEqual(outside.outcome, 'unknown')
        for bad in (
            replace(batches['target'], model_hashes=('new', 'old')),
            replace(batches['target'], received=batches['target'].received[:1]),
            replace(batches['target'], rows=batches['target'].rows[::-1]),
        ):
            with self.assertRaises(ManagerError):
                validation.validate_candidate(requests, {**batches, 'target': bad}, cfg, 4)

    def test_probe_rejects_reused_users(self):
        old, new = refs()
        with self.assertRaises(ManagerError):
            validation.make_probe_request(
                new, old, {'target': np.arange(8), 'retained': np.arange(8)}, {}, 'op'
            )
        with self.assertRaises(ManagerError):
            validation.make_probe_request(
                new,
                old,
                {'target': np.arange(8), 'retained': np.arange(8, 16)},
                {'excluded_rows': [2]},
                'op',
            )
