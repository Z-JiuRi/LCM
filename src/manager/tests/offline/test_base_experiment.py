"""基础模型实验目录测试：train_base.sh 可覆盖参数、固定文件位置、accept-base 验收规则。"""

import json
import tempfile
import unittest
from pathlib import Path

from src.manager.core.records import file_hash, save_summary
from src.manager.core.types import ManagerError
from src.manager.offline.prepare import accept_base, base_files, write_base_launch


class BaseExperimentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.exp = Path(tmp.name) / 'exps' / 'base-a'
        self.exp.mkdir(parents=True)
        self.files = base_files(self.exp)

    def test_launch_script_writes_into_experiment_and_allows_gpu_override(self):
        prepared = {'mode': 'development'}
        script = write_base_launch(prepared, {'nt': 32}, self.exp, seed=29).read_text()
        self.assertIn(f"output_root={self.exp.resolve()}", script)
        self.assertIn('exp_name=base', script)
        self.assertIn('cpu="${cpu:-1}"', script)
        self.assertIn('epochs="${epochs:-200}"', script)
        self.assertIn('seed="${seed:-29}"', script)
        self.assertIn(f'UniversalNet/scripts/train.sh {self.exp.resolve()}/splits.txt', script)

    def write_manifest(self, acceptance):
        self.files['checkpoint'].parent.mkdir(parents=True)
        self.files['checkpoint'].write_bytes(b'weights')
        self.files['metrics'].write_text(json.dumps({'nmse_db': -10.0}))
        save_summary(
            self.files['manifest'],
            {
                'checkpoint_sha256': file_hash(self.files['checkpoint']),
                'training_acceptance': acceptance,
            },
        )

    def test_accept_requires_note_and_rejects_smoke_or_repeat(self):
        self.write_manifest('not_reviewed')
        with self.assertRaises(ManagerError):
            accept_base(self.exp, '  ')
        result = accept_base(self.exp, '看过验证 NMSE 曲线')
        stored = json.loads(self.files['manifest'].read_text())
        self.assertEqual(stored['training_acceptance'], 'accepted')
        self.assertEqual(result['acceptance']['final_test_metrics'], {'nmse_db': -10.0})
        with self.assertRaises(ManagerError):
            accept_base(self.exp, 'again')

    def test_smoke_and_tampered_checkpoints_cannot_be_accepted(self):
        self.write_manifest('smoke_only')
        with self.assertRaises(ManagerError):
            accept_base(self.exp, 'note')
        manifest = json.loads(self.files['manifest'].read_text())
        manifest['training_acceptance'] = 'not_reviewed'
        save_summary(self.files['manifest'], manifest)
        self.files['checkpoint'].write_bytes(b'changed')
        with self.assertRaises(ManagerError):
            accept_base(self.exp, 'note')


if __name__ == '__main__':
    unittest.main()
