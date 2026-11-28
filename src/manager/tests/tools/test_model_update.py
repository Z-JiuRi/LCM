"""模型读写与 decoder 更新测试（CPU，最多训练 1~2 步）。

严格加载、encoder 冻结、活动模型不被修改。
"""

import json
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

import numpy as np
import torch
from torch import nn

from src.manager.core.constants import TRANSFORM_ID
from src.manager.core.types import ManagerError, MeasuredBatch, ModelRef, TrainingBatch
from src.manager.tests.fixtures import CONFIG
from src.manager.tools import model_io, update


class TinyEncoder(nn.Module):
    def __init__(self):
        super().__init__()
        self.bn = nn.BatchNorm2d(2)
        self.pool = nn.AdaptiveAvgPool2d((8, 16))

    def forward(self, x):
        return self.pool(self.bn(x)).flatten(1)


class TinyDecoder(nn.Module):
    def __init__(self):
        super().__init__()
        self.scale = nn.Parameter(torch.tensor(0.8))
        self.bias = nn.Parameter(torch.tensor(0.1))

    def forward(self, code):
        return (
            code.reshape(-1, 2, 8, 16).repeat_interleave(4, 2).repeat_interleave(4, 3) * self.scale
            + self.bias
        )


class TinyModel(nn.Module):
    def __init__(self):
        super().__init__()
        self.encoder = TinyEncoder()
        self.decoder = TinyDecoder()
        self.model_config = dict(CONFIG)
        self.transform_id = self.preprocess_id = TRANSFORM_ID

    def forward(self, x):
        return self.decoder(self.encoder(x))


def training_fixture(model):
    rng = np.random.default_rng(4)
    codes = rng.normal(size=(4, 256)).astype(np.float32)
    target = np.zeros((4, 2, 32, 64), dtype=np.float32)
    return TrainingBatch(
        codes,
        target,
        np.ones(4, np.float32),
        np.arange(4),
        model_io.hash_module(model.encoder),
        TRANSFORM_ID,
        ('ref',),
    )


class ModelUpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)

    def test_factory_import_no_cli(self):
        code = (
            "import sys; sys.argv=['not-cli','--definitely-invalid']; "
            'from src.UniversalNet.models import universal_csi; '
            'from src.manager.tools import model_io; '
            "assert 'src.UniversalNet.utils' not in sys.modules; "
            "assert 'utils' not in sys.modules"
        )
        result = subprocess.run(
            [sys.executable, '-c', code],
            cwd=Path(__file__).resolve().parents[4],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        model = model_io.build_model({'model_config': CONFIG, 'transform_id': TRANSFORM_ID})
        self.assertEqual(model.model_config, CONFIG)

    def test_checkpoint_strict_load(self):
        model = TinyModel()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'weights.pth'
            state = dict(model.state_dict())
            state['encoder.total_ops'] = torch.tensor(1.0)
            torch.save({'state_dict': state, 'selection_split': 'validation'}, path)
            info = model_io.load_weights(model, path)
            self.assertEqual(info['selection_split'], 'validation')
            state['unknown'] = torch.tensor(0.0)
            torch.save({'state_dict': state}, path)
            with self.assertRaises(ManagerError):
                model_io.load_weights(model, path)
            del state['unknown']
            state['decoder.scale'] = torch.zeros(2)
            torch.save({'state_dict': state}, path)
            with self.assertRaises(ManagerError):
                model_io.load_weights(model, path)
            del state['decoder.scale']
            torch.save({'state_dict': state}, path)
            with self.assertRaises(ManagerError):
                model_io.load_weights(model, path)

    def test_model_spec_requires_manifest_and_matches_args(self):
        with tempfile.TemporaryDirectory() as directory:
            args, manifest = Path(directory) / 'args.json', Path(directory) / 'manifest.json'
            args.write_text(json.dumps(CONFIG), encoding='utf-8')
            manifest.write_text(
                json.dumps({'preprocess': {'id': TRANSFORM_ID}, 'model_config': CONFIG}),
                encoding='utf-8',
            )
            spec = model_io.load_model_spec(args, manifest)
            self.assertEqual(spec['transform_id'], TRANSFORM_ID)
            self.assertIn('metadata', spec)
            manifest.write_text('{}', encoding='utf-8')
            with self.assertRaises(ManagerError):
                model_io.load_model_spec(args, manifest)

    def test_encoder_parameters_and_buffers_frozen(self):
        model = TinyModel().train()
        before = model_io.hash_module(model.encoder)
        result = update.train_decoder_candidate(
            model,
            training_fixture(model),
            dict(steps=2, batch_size=4, learning_rate=0.01, device='cpu'),
            4,
            time.monotonic() + 30,
        )
        self.assertEqual(result.status, 'ok', result.error_code)
        self.assertEqual(result.steps, 2)
        self.assertIsNone(result.model_ref)
        self.assertEqual(before, model_io.hash_module(result.model.encoder))
        self.assertFalse(any(p.requires_grad for p in result.model.encoder.parameters()))
        self.assertFalse(any(m.training for m in result.model.encoder.modules()))
        self.assertNotEqual(
            model_io.hash_module(model.decoder), model_io.hash_module(result.model.decoder)
        )
        with torch.no_grad():
            result.model.encoder.bn.running_mean.add_(1)
        with self.assertRaises(ManagerError):
            update.check_frozen_state(before, result.model)

    def test_active_not_mutated(self):
        model = TinyModel().train()
        before = model_io.hash_module(model)
        callbacks = []
        result = update.train_decoder_candidate(
            model,
            training_fixture(model),
            dict(steps=1, batch_size=4, learning_rate=0.01),
            1,
            None,
            callbacks.append,
        )
        self.assertEqual(result.status, 'ok')
        self.assertEqual(callbacks, [1])
        self.assertEqual(before, model_io.hash_module(model))
        self.assertTrue(model.encoder.training)
        self.assertTrue(all(p.requires_grad for p in model.encoder.parameters()))
        self.assertIsNot(result.model, model)

    def test_failure_keeps_actual_step_cost(self):
        model = TinyModel()

        def fail_callback(step):
            raise RuntimeError('injected recording failure')

        result = update.train_decoder_candidate(
            model,
            training_fixture(model),
            dict(steps=2, batch_size=4, learning_rate=0.01),
            2,
            None,
            fail_callback,
        )
        self.assertEqual(result.status, 'failed')
        self.assertEqual(result.steps, 1)
        self.assertIsNone(result.model)
        self.assertIsNotNone(result.loss_first)
        expired = update.train_decoder_candidate(
            model, training_fixture(model), dict(steps=1), 2, time.monotonic() - 1
        )
        self.assertEqual((expired.error_code, expired.steps), ('timeout', 0))

    def test_weighted_mse_zero_weight_fails(self):
        for weights in (
            torch.zeros(2),
            torch.tensor([1.0, -1.0]),
            torch.tensor([1.0, float('nan')]),
        ):
            with self.assertRaises(ManagerError):
                update.weighted_mse(torch.ones(2, 2), torch.zeros(2, 2), weights)
        with self.assertRaises(ManagerError):
            update.weighted_mse(torch.ones(2, 2), torch.zeros(1, 2), torch.ones(2))
        self.assertAlmostEqual(
            float(
                update.weighted_mse(
                    torch.tensor([[1.0, 1.0], [3.0, 3.0]]),
                    torch.zeros(2, 2),
                    torch.tensor([3.0, 1.0]),
                )
            ),
            3.0,
        )

    def test_training_rejects_shapes_and_wrong_encoder(self):
        model = TinyModel()
        batch = training_fixture(model)
        for invalid in (
            replace(batch, codes=batch.codes[:, :-1]),
            replace(batch, target=batch.target[:, :, :-1]),
            replace(batch, encoder_hash='not-the-encoder'),
            replace(batch, rows=np.zeros(4, dtype=np.int64)),
        ):
            result = update.train_decoder_candidate(model, invalid, dict(steps=1), 1, None)
            self.assertEqual((result.status, result.steps), ('failed', 0))

    def test_feedback_numpy_and_bound_identity(self):
        model = TinyModel()
        measured = MeasuredBatch(
            'input',
            np.arange(2),
            np.ones((2, 2, 32, 64), np.float32),
            np.ones((2, 1, 1), np.float32),
            'A',
            1,
        )
        feedback = model_io.encode_feedback(model, measured)
        self.assertIsInstance(feedback.codes, np.ndarray)
        physical = model_io.decode_feedback(model, feedback)
        self.assertEqual(physical.shape, (2, 32, 64))
        self.assertEqual(physical.dtype, np.complex64)
        with self.assertRaises(ManagerError):
            model_io.decode_feedback(model, replace(feedback, encoder_hash='wrong'))
        with self.assertRaises(ManagerError):
            model_io.encode_feedback(model, replace(measured, x=measured.x[:1]))

    def test_save_candidate_atomic_new_ref(self):
        model = TinyModel()
        parent = ModelRef(
            'base',
            '',
            dict(CONFIG),
            model_io.hash_module(model.encoder),
            model_io.hash_module(model.decoder),
        )
        candidate = model_io.clone_for_update(model)
        with torch.no_grad():
            candidate.decoder.bias.add_(0.2)
        with tempfile.TemporaryDirectory() as directory:
            saved = model_io.save_candidate(
                candidate, parent, {'rows': np.arange(4), 'steps': 1}, directory
            )
            self.assertIsInstance(saved, ModelRef)
            self.assertEqual(saved.parent_id, parent.id)
            self.assertTrue(Path(saved.checkpoint_path).exists())
            stored = json.loads((Path(saved.checkpoint_path).parent / 'manifest.json').read_text())
            self.assertIn('training_users_hash', stored['training'])
            reloaded = TinyModel()
            model_io.load_weights(reloaded, saved.checkpoint_path)
            self.assertEqual(model_io.hash_module(candidate), model_io.hash_module(reloaded))
            with self.assertRaises(ManagerError):
                model_io.verify_compatible(
                    replace(saved, parent_id='other'), parent, parent.encoder_hash
                )
