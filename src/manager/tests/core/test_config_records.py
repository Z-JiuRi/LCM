"""配置解析与校验、旧版配置迁移、摘要原子写入的测试（不需要 torch）。"""

import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import numpy as np

from src.manager.core.config import (
    RunConfig,
    experiment_dir,
    load_config,
    migrate_legacy,
    parse_override,
    relink_experiments,
    resolve_config,
    validate_config,
    with_changes,
)
from src.manager.core.records import save_summary
from src.manager.core.types import ManagerError


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = RunConfig(workspace=str(self.root))

    def assert_invalid(self, **changes):
        with self.assertRaises(ManagerError) as caught:
            validate_config(with_changes(self.cfg, **changes))
        self.assertEqual(caught.exception.code, 'invalid_input')

    def test_seed_boolean_preparation_and_numeric_types(self):
        for seed in (-1, True, 1.5, '17', 2**64):
            with self.subTest(seed=seed):
                self.assert_invalid(seed=seed)
        for allow in ('false', 0, 1, None):
            with self.subTest(allow_final=allow):
                self.assert_invalid(allow_final=allow)
        for name in ('train_limit', 'val_limit', 'test_limit'):
            for value in (-1, True, 1.5):
                with self.subTest(name=name, value=value):
                    self.assert_invalid(**{name: value})
        for name in (
            'measurement_snr_db',
            'data_snr_db',
            'learning_rate',
            'management_seconds',
        ):
            for value in (True, '1', None, float('nan'), float('inf')):
                with self.subTest(name=name, value=value):
                    self.assert_invalid(**{name: value})
        self.assert_invalid(management_start=True)
        validate_config(with_changes(self.cfg, seed=0, train_limit=0, measurement_snr_db=-10.0))

    def test_event_magnitude_ranges(self):
        for name in (
            'phase_std_deg',
            'label_noise_multiplier',
            'pollution_fraction',
            'pollution_norm',
        ):
            for value in (-1.0, True, '2', float('inf'), float('nan')):
                with self.subTest(name=name, value=value):
                    self.assert_invalid(event={'kind': 'normal', name: value})
        self.assert_invalid(event={'kind': 'pollution', 'pollution_fraction': 1.01})
        self.assert_invalid(event={'kind': 'unavailable', 'unavailable_source': 'unknown'})
        self.assert_invalid(event=[])
        for start in (0, 21, 1.5, True):
            with self.subTest(start_window=start):
                self.assert_invalid(event={'kind': 'label_noise', 'start_window': start})
        validate_config(with_changes(self.cfg, event={'kind': 'label_noise', 'start_window': 3}))
        validate_config(
            with_changes(
                self.cfg,
                event={'kind': 'pollution', 'pollution_fraction': 1.0, 'pollution_norm': 0.0},
            )
        )

    def test_model_all_argument_types(self):
        for name in (
            'channel',
            'nt',
            'nc',
            'cr',
            'd_model',
            'dim_feedforward',
            'hidden',
            'num_blocks',
        ):
            for value in (True, 2.5, '2', -1):
                with self.subTest(name=name, value=value):
                    self.assert_invalid(model={**self.cfg.model, name: value})
        for name in ('encoder', 'decoder'):
            for value in ('unknown', '', None, True):
                with self.subTest(name=name, value=value):
                    self.assert_invalid(model={**self.cfg.model, name: value})
        self.assert_invalid(model={**self.cfg.model, 'hidden': 0})
        self.assert_invalid(model={'channel': 2, 'nt': 32, 'nc': 64, 'cr': 16})
        self.assert_invalid(model=[])
        validate_config(with_changes(self.cfg, model={**self.cfg.model, 'num_blocks': 0}))

    def test_checked_in_configs_and_full_roundtrip(self):
        folder = Path(__file__).resolve().parents[2] / 'configs'
        for filename in ('smoke.json', 'development.json'):
            cfg = load_config(folder / filename)
            first = asdict(cfg)
            path = self.root / filename
            path.write_text(json.dumps(first), encoding='utf-8')
            self.assertEqual(asdict(load_config(path)), first)
            snapshot = resolve_config(cfg)
            self.assertEqual(snapshot['noise']['measurement_snr_db'], cfg.noise.measurement_snr_db)
            self.assertEqual(snapshot['noise']['data_snr_db'], cfg.noise.data_snr_db)
            self.assertEqual(snapshot['budget']['repair_users'], 16)
            self.assertEqual(snapshot['codeword'], 'continuous-float32')

    def test_json_object_paths_and_unknown_fields(self):
        path = self.root / 'config.json'
        for payload in (
            [],
            {'workspace': 12},
            {'workspace': ''},
            {'workspace': '.', 'paths': {'data_root': []}},
            {'workspace': '.', 'noise_power': 1.0},
            {'workspace': '.', 'run': {'allow_final': 'false'}},
            {'workspace': '.', 'run': {'unknown': 1}},
            {'workspace': '.', 'budget': []},
            {'workspace': '.', 'train_users': 8},
        ):
            with self.subTest(payload=payload):
                path.write_text(json.dumps(payload), encoding='utf-8')
                with self.assertRaises(ManagerError):
                    load_config(path)
        path.write_text('{bad', encoding='utf-8')
        with self.assertRaises(ManagerError):
            load_config(path)
        path.write_text(
            json.dumps({'workspace': 'workspace', 'paths': {'data_root': 'data'}}),
            encoding='utf-8',
        )
        cfg = load_config(path)
        self.assertEqual(cfg.workspace, str((self.root / 'workspace').resolve()))
        self.assertEqual(cfg.paths.data_root, str((self.root / 'workspace' / 'data').resolve()))


class ExperimentLayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / 'config.json'

    def load(self, payload):
        self.path.write_text(json.dumps({'workspace': '.', **payload}), encoding='utf-8')
        return load_config(self.path)

    def test_experiment_names_expand_to_files_under_exps(self):
        cfg = self.load({'paths': {'base_exp': 'b1', 'calibration_exp': 'c1'}})
        exps = (self.root / 'exps').resolve()
        self.assertEqual(cfg.paths.model_args, str(exps / 'b1' / 'base' / 'args.json'))
        self.assertEqual(
            cfg.paths.base_checkpoint, str(exps / 'b1' / 'base' / 'checkpoints' / 'best_nmse.pth')
        )
        self.assertEqual(cfg.paths.model_manifest, str(exps / 'b1' / 'model-manifest.json'))
        self.assertEqual(cfg.paths.thresholds_file, str(exps / 'c1' / 'thresholds.json'))
        self.assertEqual(
            experiment_dir(with_changes(cfg, exp_name='r1')), exps.parent / 'exps' / 'r1'
        )
        with self.assertRaises(ManagerError):
            experiment_dir(cfg)  # exp_name 未给
        with self.assertRaises(ManagerError):
            self.load({'paths': {'base_exp': 'b1', 'model_args': 'elsewhere/args.json'}})
        for bad in ('../x', 'a/b', '.'):
            with self.subTest(bad=bad), self.assertRaises(ManagerError):
                self.load({'run': {'exp_name': bad}})

    def test_overrides_and_relinking(self):
        self.assertEqual(parse_override('seed=29'), ('seed', 29))
        self.assertEqual(parse_override('policy=keep_base'), ('policy', 'keep_base'))
        self.assertEqual(parse_override('event={"kind": "normal"}'), ('event', {'kind': 'normal'}))
        for bad in ('seed', 'workspace=.', 'data_root=x', 'exp_name=x'):
            with self.subTest(bad=bad), self.assertRaises(ManagerError):
                parse_override(bad)
        cfg = self.load({'paths': {'base_exp': 'b1'}})
        cfg = with_changes(cfg, base_exp='b2')
        relink_experiments(cfg, {'base_exp': 'b2'})
        self.assertIn(str(Path('exps') / 'b2' / 'model-manifest.json'), cfg.paths.model_manifest)


class LegacyMigrationTests(unittest.TestCase):
    def test_flat_config_migrates_to_sections(self):
        legacy = {
            'workspace': '.',
            'mode': 'smoke',
            'train_users': 8,
            'probe_tones': 4,
            'noise_snr_db': 15.0,
            'prepare_train_limit': 16,
            'noise_reference_power': 0.0,
            'run_id': 'old',
            'output_root': '../runs',
            'event': {'kind': 'normal'},
        }
        migrated, dropped = migrate_legacy(legacy)
        self.assertEqual(dropped, ['noise_reference_power', 'output_root'])
        self.assertEqual(migrated['run'], {'mode': 'smoke', 'exp_name': 'old'})
        self.assertEqual(migrated['budget'], {'train_users': 8})
        self.assertEqual(migrated['probe'], {'tones': 4})
        self.assertEqual(migrated['noise'], {'measurement_snr_db': 15.0})
        self.assertEqual(migrated['prepare'], {'train_limit': 16})
        with self.assertRaises(ManagerError):
            migrate_legacy({'workspace': '.', 'tones': 4})


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / 'summary.json'

    def test_serialization_failure_allows_later_failure_summary(self):
        save_summary(self.path, {'status': 'previous'})
        before = self.path.read_bytes()
        for bad in ({'bad': object()}, {'bad': float('nan')}):
            with self.assertRaises((TypeError, ValueError)):
                save_summary(self.path, bad)
            self.assertEqual(self.path.read_bytes(), before)
        save_summary(self.path, {'status': 'failed', 'rows': np.arange(3)})
        self.assertEqual(json.loads(self.path.read_text()), {'status': 'failed', 'rows': [0, 1, 2]})
        self.assertEqual(set(self.root.iterdir()), {self.path})

    def test_unrelated_temp_never_overwritten_or_removed(self):
        unrelated = self.root / 'summary.json.tmp'
        unrelated.write_text('another process owns this', encoding='utf-8')
        save_summary(self.path, {'status': 'complete'})
        self.assertEqual(unrelated.read_text(), 'another process owns this')
        self.assertEqual(set(self.root.iterdir()), {self.path, unrelated})

    def test_replace_failure_cleans_only_own_temp(self):
        save_summary(self.path, {'status': 'original'})
        unrelated = self.root / '.summary.json.unrelated.tmp'
        unrelated.write_text('preserve', encoding='utf-8')
        with patch(
            'src.manager.core.records.os.replace', side_effect=OSError('injected replace failure')
        ):
            with self.assertRaisesRegex(OSError, 'injected'):
                save_summary(self.path, {'status': 'new'})
        self.assertEqual(json.loads(self.path.read_text()), {'status': 'original'})
        self.assertEqual(set(self.root.iterdir()), {self.path, unrelated})
        save_summary(self.path, {'status': 'failed'})
        self.assertEqual(json.loads(self.path.read_text())['status'], 'failed')


if __name__ == '__main__':
    unittest.main()
