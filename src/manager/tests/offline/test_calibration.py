"""离线校准测试：小样本的 unknown/误判统计、伪造 validated 状态被拒绝、原始真值不进阈值文件。"""

import json
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import numpy as np

from src.manager.core import thresholds
from src.manager.core.constants import TRANSFORM_ID
from src.manager.core.types import ManagerError, RowSet
from src.manager.env.measurement import make_input, make_reference
from src.manager.offline import calibration


def study(replicates=3, users=8):
    records = []
    old = np.arange(1, users + 1, dtype=float)
    truth = np.column_stack([old, old * 1.1])
    for replicate in range(replicates):
        records.append(
            dict(
                parcel_id='dev-1',
                replicate=replicate,
                rows=list(range(users)),
                quality=truth.tolist(),
                true_quality=truth.tolist(),
                noise_power=0.1,
            )
        )
    return {'probe_calibration': {'schema': 1, 'records': records}}


class CalibrationTests(unittest.TestCase):
    def test_empirical_study_reports_small_n_unknown_and_no_guarantee(self):
        report = calibration.check_probe_calibration(study(), {'bootstrap_repeats': 20})
        self.assertEqual(report['mode'], 'empirical')
        self.assertEqual(report['status'], 'not_validated')
        self.assertFalse(report['statistical_guarantee'])
        self.assertEqual(report['independent_users'], 8)
        self.assertEqual(report['replicates_by_parcel'], {'dev-1': 3})
        self.assertEqual(report['by_user_count']['4']['unknown_rate'], 1.0)
        self.assertEqual(report['by_user_count']['8']['unknown_rate'], 0.0)
        self.assertEqual(report['by_user_count']['8']['false_decision_rate'], 0.0)
        self.assertFalse(report['adequacy']['met'])
        self.assertEqual(report['adequacy']['criteria'], thresholds.ADEQUACY_CRITERIA)

    def test_biased_measurements_and_failures_are_reported(self):
        samples = study(2)
        for row in samples['probe_calibration']['records'][0]['quality']:
            row[1] = row[0] * 0.8
        samples['probe_calibration']['records'][1]['quality'][0][0] = float('nan')
        report = calibration.check_probe_calibration(samples, {'bootstrap_repeats': 20})
        group = report['by_user_count']['8']
        self.assertEqual(group['coverage_rate'], 0.0)
        self.assertEqual(group['failure_rate'], 0.5)
        self.assertEqual(group['false_decision_rate'], 0.5)
        self.assertEqual(group['unknown_rate'], 0.5)
        self.assertEqual(report['status'], 'not_validated')

    def test_duplicate_trials_and_misaligned_shapes_rejected(self):
        samples = study()
        samples['probe_calibration']['records'].append(samples['probe_calibration']['records'][0])
        with self.assertRaises(ManagerError):
            calibration.check_probe_calibration(samples, {'bootstrap_repeats': 5})
        samples = study()
        samples['probe_calibration']['records'][0]['quality'] = [[1, 2]]
        with self.assertRaises(ManagerError):
            calibration.check_probe_calibration(samples, {'bootstrap_repeats': 5})

    def test_noise_range_saved_and_final_forged_status_rejected(self):
        report = calibration.check_probe_calibration(study(), {'bootstrap_repeats': 10})
        provenance = {
            'transform_id': TRANSFORM_ID,
            'model_checkpoint_sha256': 'checkpoint',
            'probe_calibration': report,
        }
        spec = {'metadata': {'checkpoint_sha256': 'checkpoint'}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'thresholds.json'
            calibration.save_thresholds(thresholds.DEFAULTS, provenance, path)
            loaded = thresholds.load_frozen_thresholds(path, spec, 'development')
            self.assertEqual(loaded['calibrated_noise_range'], [0.1, 0.1])
            self.assertEqual(loaded['calibration_mode'], 'empirical')
            with self.assertRaises(ManagerError):
                thresholds.load_frozen_thresholds(path, spec, 'final')
            obj = json.loads(path.read_text())
            obj['probe_calibration']['status'] = 'validated'
            obj['probe_calibration']['adequacy']['met'] = True
            path.write_text(json.dumps(obj))
            with self.assertRaises(ManagerError):
                thresholds.load_frozen_thresholds(path, spec, 'final')
            obj['thresholds']['calibrated_noise_range'] = [0.01, 1.0]
            path.write_text(json.dumps(obj))
            with self.assertRaises(ManagerError):
                thresholds.load_frozen_thresholds(path, spec, 'development')

    def test_collector_real_numpy_probes_fixed_replicates(self):
        rows = RowSet(('dev-1',), 'collect', np.arange(8), np.arange(8))
        h = np.ones((8, 32, 64), dtype=np.complex64)
        inputs = {}

        def input_for(rows, key):
            value = make_input(h, rows.rows, 'A', key)
            inputs[value.batch_id] = value
            return value

        def reference_for(input_id, source, purpose, key):
            return make_reference(h, inputs[input_id], source, purpose, key)

        simulator = SimpleNamespace(
            input_for=input_for,
            reference_for=reference_for,
            offline_physical=lambda rows: h.copy(),
            probe_noise_power=0.1,
        )
        # Replace only model inference, not measurement/probe/quality/statistics.
        module = ModuleType('src.manager.tools.model_io')
        module.encode_feedback = lambda model, measured: measured
        module.decode_feedback = lambda model, feedback: h.copy()
        with patch.dict('sys.modules', {'src.manager.tools.model_io': module}):
            samples = calibration.collect_calibration_observations(
                None, simulator, SimpleNamespace(audit=rows), parcel_id='dev-1', seed=7
            )
        records = samples['probe_calibration']['records']
        self.assertEqual(len(records), 20)
        self.assertEqual(samples['probe_calibration']['probe_records'], 320)
        self.assertFalse(np.array_equal(records[0]['quality'], records[1]['quality']))
        self.assertEqual(records[0]['true_quality'], records[1]['true_quality'])
        report = calibration.check_probe_calibration(samples, {'bootstrap_repeats': 10})
        self.assertEqual(report['status'], 'not_validated')
        self.assertEqual(report['independent_users'], 8)
        self.assertNotIn('true_quality', json.dumps(report))

    def test_missing_study_and_raw_truth_not_frozen(self):
        report = calibration.check_probe_calibration({}, {})
        self.assertEqual(report['status'], 'not_validated')
        self.assertEqual(report['by_user_count'], {})
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ManagerError):
                calibration.save_thresholds(
                    {},
                    {'probe_calibration': study()['probe_calibration']},
                    Path(directory) / 'forbidden.json',
                )


if __name__ == '__main__':
    unittest.main()
