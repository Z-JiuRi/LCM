"""端到端集成测试：在合成地块上真实构建模型、训练 2 步、探测和切换。

部分用例为了走到更新路径会强制改阈值或注入"已通过"的验证报告，只用于检验执行逻辑，
不代表真实数据上的验证结论。
"""

import json
import tempfile
import unittest
from pathlib import Path

import torch

from src.manager.core.config import RunConfig, with_changes
from src.manager.core.constants import TRANSFORM_ID
from src.manager.core.records import file_hash
from src.manager.engine.runner import build_episode, run_episode, run_management, serve_window
from src.manager.tests.fixtures import make_fixture
from src.manager.tools.model_io import build_model, hash_module


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        make_fixture(self.root)

    def _config(self):
        manifest_path = self.root / 'manifest.json'
        manifest = json.loads(manifest_path.read_text())
        parcel = manifest['splits']['develop']['parcels'][0]
        args = dict(
            encoder='transnet',
            decoder='transnet',
            channel=2,
            nt=32,
            nc=64,
            cr=16,
            d_model=64,
            dim_feedforward=64,
            hidden=16,
            num_blocks=2,
        )
        model = build_model({**args, 'transform_id': TRANSFORM_ID}, 'cpu')
        torch.set_num_threads(2)
        torch.save(
            {'state_dict': model.state_dict(), 'selection_split': 'validation'},
            self.root / 'base.pt',
        )
        (self.root / 'args.json').write_text(json.dumps(args))
        (self.root / 'model.json').write_text(
            json.dumps(
                {
                    'transform_id': TRANSFORM_ID,
                    'model_config': args,
                    'checkpoint_sha256': file_hash(self.root / 'base.pt'),
                    'encoder_hash': hash_module(model.encoder),
                    'decoder_hash': hash_module(model.decoder),
                    'noise_reference_power': 1.0,
                    'training_acceptance': 'smoke_only',
                }
            )
        )
        return with_changes(
            RunConfig(workspace=str(self.root)),
            data_root=str(self.root),
            split_manifest=str(manifest_path),
            model_args=str(self.root / 'args.json'),
            base_checkpoint=str(self.root / 'base.pt'),
            model_manifest=str(self.root / 'model.json'),
            mode='smoke',
            parcel_id=parcel,
            exp_name='integration',
            model=args,
            train_users=4,
            audit_users=4,
            validation_users=2,
            post_users=2,
            min_train_users=2,
            candidate_limit=1,
            update_steps=2,
            reference_limit=16,
            probe_limit=16,
            windows=3,
            management_start=2,
            batch_size=4,
            bootstrap_repeats=30,
        )

    def test_smoke_hold(self):
        cfg = with_changes(self._config(), policy='keep_base')
        result = run_episode(cfg)
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(result['cost']['steps'], 0)

    def test_smoke_train_validate_and_private_boundary(self):
        cfg = self._config()
        c = build_episode(cfg)
        self.addCleanup(c.store.close)
        # Only controlled logic-test thresholds force reaching the update path.
        c.thresholds.update(
            monitor_threshold=0.0,
            monitor_residual_threshold=0.0,
            audit_residual_threshold=1e6,
            audit_conflict_threshold=1e6,
            residual_clip=1e6,
        )
        for _ in range(3):
            c.runtime.advance_window()
            serve_window(c)
            run_management(c)
        self.assertEqual(c.runtime.budget.steps_used, 2)
        self.assertEqual(c.runtime.budget.candidates_started, 1)
        self.assertGreaterEqual(c.runtime.budget.probes_used, 8)
        public = repr(c.runtime.public_state())
        self.assertNotIn('rate_mean', public)
        self.assertNotIn('physical_h', public)
        self.assertTrue(c.scores)

    def test_smoke_missing_reference(self):
        cfg = with_changes(self._config(), event={'kind': 'unavailable', 'unavailable_source': 'B'})
        c = build_episode(cfg)
        self.addCleanup(c.store.close)
        from src.manager.core.types import Action

        c.runtime.window = 11
        result = c.tools.execute(Action('missing', 'collect', {'source': 'B', 'purpose': 'audit'}))
        self.assertEqual(result.status, 'failed')
        self.assertEqual(result.actual_cost.references, 0)

    def test_argument_schema_and_preconditions_fail_cleanly(self):
        from src.manager.core.types import Action

        c = build_episode(self._config())
        self.addCleanup(c.store.close)
        bad = [
            Action('a1', 'collect', {'source': 'A'}),
            Action('a2', 'collect', {'source': 'A', 'purpose': 7}),
            Action('a3', 'validate', {'candidate_id': ['x'], 'attempt': 0}),
            Action('a4', 'audit', {}),
            Action('a5', 'fit', {'mode': 'screened_mse', 'parent_id': 'base'}),
        ]
        for action in bad:
            with self.subTest(action=action.request_id):
                result = c.tools.execute(action)
                self.assertEqual((result.status, result.error_code), ('failed', 'invalid_input'))
        self.assertEqual(c.runtime.budget.calls_used, len(bad))

    def test_programming_error_is_not_masked(self):
        from unittest.mock import patch

        from src.manager.core.types import Action

        c = build_episode(self._config())
        self.addCleanup(c.store.close)
        with patch.object(type(c.tools), 'audit', side_effect=KeyError('bug')):
            with self.assertRaises(KeyError):
                c.tools.execute(Action('bug', 'audit', {}))

    def test_outputs_live_under_exps_and_never_overwrite(self):
        cfg = with_changes(self._config(), policy='keep_base')
        result = run_episode(cfg)
        out = self.root / 'exps' / 'integration'
        self.assertEqual(result['status'], 'complete')
        for name in ('config.json', 'rows.json', 'summary.json', 'private/scores.jsonl'):
            self.assertTrue((out / name).is_file(), name)
        from src.manager.core.types import ManagerError

        with self.assertRaises(ManagerError):
            build_episode(cfg)

    def test_calibrate_writes_thresholds_into_experiment(self):
        from src.manager.offline.calibration import run_calibration

        cfg = with_changes(self._config(), exp_name='calib', audit_users=8)
        result = run_calibration(cfg)
        out = self.root / 'exps' / 'calib'
        self.assertEqual(result['thresholds_file'], str(out / 'thresholds.json'))
        self.assertTrue((out / 'thresholds.json').is_file())
        self.assertTrue((out / 'private' / 'calibration_samples.json').is_file())

    def test_summarize_resolves_experiment_names(self):
        from src.manager.evaluation.summarize import main_summarize

        for policy in ('keep_base', 'fixed_workflow'):
            run_episode(with_changes(self._config(), policy=policy, exp_name='run-' + policy))
        cfg = with_changes(self._config(), exp_name='paired')
        output = main_summarize(cfg, ['run-keep_base', 'run-fixed_workflow'])
        self.assertEqual(output, self.root / 'exps' / 'paired' / 'paired_summary.json')
        paired = json.loads(output.read_text())['paired']
        self.assertEqual(set(paired[0]['policies']), {'keep_base', 'fixed_workflow'})

    def test_invalid_request_cost_and_replay(self):
        from src.manager.core.types import Action

        c = build_episode(self._config())
        self.addCleanup(c.store.close)
        action = Action('invalid', 'not_a_tool', {})
        result = c.tools.execute(action)
        self.assertEqual(result.status, 'failed')
        self.assertEqual(c.runtime.budget.calls_used, 1)
        c.tools.execute(action)
        self.assertEqual(c.runtime.budget.calls_used, 1)

    def test_model_mutation_prevents_activation(self):
        from src.manager.core.types import EffectEstimate, ManagerError, ModelRef, ValidationReport
        from src.manager.tools import model_io

        c = build_episode(self._config())
        self.addCleanup(c.store.close)
        rt = c.runtime
        candidate = model_io.clone_for_update(rt.models['base'])
        ref = ModelRef(
            'c',
            'unused',
            rt.active_ref.model_config,
            rt.active_ref.encoder_hash,
            model_io.hash_module(candidate.decoder),
            parent_id='base',
        )
        rt.models['c'] = candidate
        rt.candidates['c'] = ref
        effect = EffectEstimate(0.2, 0.1, 0.3, 2)
        rt.validations['v'] = ValidationReport(
            'v', ref.decoder_hash, rt.active_ref.decoder_hash, effect, effect, 'pass', {}, 0, 2
        )
        with torch.no_grad():
            next(candidate.decoder.parameters()).add_(1)
        with self.assertRaises(ManagerError):
            rt.activate('c', 'v', 'base')
        self.assertEqual(rt.active_ref.id, 'base')

    def test_actual_apply_postcheck_and_rollback(self):
        from src.manager.core.types import Action, EffectEstimate, ValidationReport

        c = build_episode(self._config())
        self.addCleanup(c.store.close)
        c.thresholds.update(
            monitor_threshold=0.0,
            monitor_residual_threshold=0.0,
            audit_residual_threshold=1e6,
            audit_conflict_threshold=1e6,
            residual_clip=1e6,
        )
        rt = c.runtime
        rt.window = 2
        for action in [
            Action('t', 'collect', {'source': 'A', 'purpose': 'train'}),
            Action('a', 'collect', {'source': 'B', 'purpose': 'audit'}),
            Action('audit', 'audit'),
            Action('fit', 'fit', {'mode': 'screened_mse', 'parent_id': 'base'}),
        ]:
            self.assertEqual(c.tools.execute(action).status, 'ok')
        candidate = rt.candidates[rt.evidence.candidate['id']]
        # Controlled authorization fixture tests execution only, NOT statistical validation.
        effect = EffectEstimate(0.2, 0.1, 0.3, 2)
        rt.validations['approved-fixture'] = ValidationReport(
            'approved-fixture',
            candidate.decoder_hash,
            rt.active_ref.decoder_hash,
            effect,
            effect,
            'pass',
            {},
            2,
            4,
        )
        result = c.tools.execute(
            Action(
                'apply',
                'activate',
                {
                    'candidate_id': candidate.id,
                    'validation_id': 'approved-fixture',
                    'expected_active_id': 'base',
                },
            )
        )
        self.assertEqual(result.status, 'ok')
        self.assertEqual(rt.active_ref.id, candidate.id)
        rt.advance_window()
        serve_window(c)
        result = c.tools.execute(
            Action('post', 'postcheck', {'active_id': candidate.id, 'parent_id': 'base'})
        )
        self.assertEqual(result.status, 'ok')
        self.assertEqual(rt.budget.probes_used, 8)
        result = c.tools.execute(
            Action(
                'restore',
                'rollback',
                {'expected_active_id': candidate.id, 'reason': 'test_fixture'},
            )
        )
        self.assertEqual(result.status, 'ok')
        self.assertEqual(rt.active_ref.id, 'base')


if __name__ == '__main__':
    unittest.main()
