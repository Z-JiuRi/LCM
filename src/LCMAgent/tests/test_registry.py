"""模型库登记的回归测试：用 UniversalNet 真实训练入口在合成地块上生成 profile。

每个 profile 只训练 1 轮（CPU、合成随机多径数据），只检查登记、拒收和加载的正确性，不评价模型优劣。
"""

import dataclasses
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import torch

from src.LCMAgent.bank import registry
from src.LCMAgent.bank.registry import Bank, BankError, max_report_bits
from src.UniversalNet.models.feedback import FeedbackModel
from src.UniversalNet.tests import test_feedback as universalnet_tests

MAIN = Path(universalnet_tests.__file__).resolve().parents[1] / 'main.py'
RUNS = {
    'crnet-plain-q4': ['--architecture', 'crnet', '--mode', 'plain', '--quant_bits', '4'],
    'crnet-plain-q5': ['--architecture', 'crnet', '--mode', 'plain', '--quant_bits', '5'],
    'crnet-plain-float': ['--architecture', 'crnet', '--mode', 'plain', '--quant_bits', '0'],
    'transnet-eg-q2': [
        '--architecture',
        'transnet',
        '--mode',
        'eg',
        '--quant_bits',
        '2',
        '--dim_feedforward',
        '64',
    ],
}


def _run(manifest, output, name, options):
    command = [
        sys.executable,
        str(MAIN),
        str(manifest),
        '--cpu',
        '--torch_num_threads',
        '1',
        '--epochs',
        '1',
        '--batch_size',
        '2',
        '--scheduler',
        'const',
        '--code_dim',
        '7',
        '--output_root',
        str(output),
        '--exp_name',
        name,
        *options,
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise RuntimeError(result.stdout[-2000:] + result.stderr[-4000:])


class RegistryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)
        cls._tmp = tempfile.TemporaryDirectory()
        base = Path(cls._tmp.name)
        cls.data_root = base / 'data'
        cls.data_root.mkdir()
        cls.manifest, cls.tensors = universalnet_tests.FeedbackTest.make_data(cls.data_root)
        cls.bank_root = base / 'bank'
        for name, options in RUNS.items():
            _run(cls.manifest, cls.bank_root, name, options)
        # 只读 test 的评估产物：没有 checkpoint，发现时应跳过
        _run(
            cls.manifest,
            cls.bank_root,
            'crnet-plain-q4-test',
            [
                '--evaluate',
                '--pretrained',
                str(cls.bank_root / 'crnet-plain-q4/checkpoints/best_nmse.pth'),
            ],
        )

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def copy_bank(self, names=tuple(RUNS)):
        root = Path(tempfile.mkdtemp(dir=self._tmp.name))
        for name in names:
            shutil.copytree(self.bank_root / name, root / name)
        return root

    def assertBankError(self, root, pattern):
        with self.assertRaisesRegex(BankError, pattern):
            Bank.discover(root)

    def test_discover_builds_cards_from_validation_priors(self):
        bank = Bank.discover(self.bank_root)
        self.assertEqual(list(bank.profiles), sorted(RUNS))
        self.assertIn('crnet-plain-q4-test', bank.skipped)
        q4 = bank.profiles['crnet-plain-q4']
        self.assertEqual(q4.name, 'crnet-plain-q4')
        self.assertEqual(
            (q4.config.architecture, q4.config.mode, q4.quant_bits), ('crnet', 'plain', 4)
        )
        self.assertEqual(q4.max_bits, 7 * 4)
        self.assertEqual(bank.profiles['crnet-plain-q5'].max_bits, 7 * 5)
        self.assertIsNone(bank.profiles['crnet-plain-float'].max_bits)
        self.assertTrue(bank.profiles['crnet-plain-float'].is_float)
        # EG 最坏：3 bit 簇数 + 8 簇 ×（7·2 码字 + 13 峰值 + 2 相位）
        self.assertEqual(bank.profiles['transnet-eg-q2'].max_bits, 3 + 8 * (14 + 13 + 2))
        metrics = json.loads((self.bank_root / 'crnet-plain-q4/metrics.json').read_text())
        self.assertEqual(metrics['split'], 'val')
        self.assertEqual(q4.val_nmse_db, metrics['nmse_db'])
        self.assertEqual(q4.val_samples, 2)
        self.assertEqual(q4.checkpoint, self.bank_root / 'crnet-plain-q4/checkpoints/best_nmse.pth')
        self.assertEqual(bank.frequency_grid_hz[32], 0.0)
        self.assertTrue(
            all(p.frequency_grid_hz == bank.frequency_grid_hz for p in bank.profiles.values())
        )
        self.assertEqual(len({p.identity for p in bank.profiles.values()}), len(RUNS))

    def test_load_returns_cpu_eval_model_matching_checkpoint(self):
        bank = Bank.discover(self.bank_root)
        x = torch.from_numpy(self.tensors['val'][0]).float()
        for name, profile in bank.profiles.items():
            model = bank.load(name)
            self.assertIsInstance(model, FeedbackModel)
            self.assertFalse(model.training)
            self.assertEqual({p.device.type for p in model.parameters()}, {'cpu'})
            self.assertEqual((model.profile_name, model.profile_identity), (name, profile.identity))
            reference = FeedbackModel(profile.config)
            reference.load_state_dict(
                torch.load(profile.checkpoint, weights_only=True)['state_dict']
            )
            reference.eval()
            with torch.no_grad():
                torch.testing.assert_close(model(x), reference(x), rtol=0, atol=0)
                _, stats = model.evaluate_batch(x)
            if profile.max_bits is not None:
                self.assertLessEqual(int(stats['bits'].max()), profile.max_bits)
                if profile.config.mode == 'plain':
                    self.assertTrue(bool((stats['bits'] == profile.max_bits).all()))
            self.assertEqual(max_report_bits(profile.config), profile.max_bits)

    def test_same_shape_checkpoint_swap_is_rejected(self):
        root = self.copy_bank(('crnet-plain-q4', 'crnet-plain-q5'))
        a, b = (
            root / n / 'checkpoints/best_nmse.pth' for n in ('crnet-plain-q4', 'crnet-plain-q5')
        )
        a_bytes, b_bytes = a.read_bytes(), b.read_bytes()
        a.write_bytes(b_bytes)
        b.write_bytes(a_bytes)
        self.assertBankError(root, 'feedback_config differ')

    def test_swapped_run_files_with_foreign_metrics_are_rejected(self):
        # metrics.json 不携带权重身份，只能靠选模 NMSE 与样本数识别外来指标；
        # 因此用 NMSE 明显不同的两次运行交换 args+checkpoint。
        root = self.copy_bank(('crnet-plain-q4', 'transnet-eg-q2'))
        for item in ('args.json', 'checkpoints/best_nmse.pth'):
            a, b = root / 'crnet-plain-q4' / item, root / 'transnet-eg-q2' / item
            a_bytes, b_bytes = a.read_bytes(), b.read_bytes()
            a.write_bytes(b_bytes)
            b.write_bytes(a_bytes)
        self.assertBankError(root, 'does not match the checkpoint selection NMSE')
        root = self.copy_bank(('crnet-plain-q4',))
        path = root / 'crnet-plain-q4/metrics.json'
        metrics = json.loads(path.read_text())
        metrics['nmse_db'] += 0.01
        path.write_text(json.dumps(metrics))
        self.assertBankError(root, 'does not match the checkpoint selection NMSE')
        metrics['nmse_db'] -= 0.01
        metrics['samples'] += 1
        path.write_text(json.dumps(metrics))
        self.assertBankError(root, 'samples do not match')

    def test_test_split_priors_are_rejected(self):
        root = self.copy_bank(('crnet-plain-q4',))
        path = root / 'crnet-plain-q4/metrics.json'
        metrics = json.loads(path.read_text())
        metrics['split'] = 'test'
        path.write_text(json.dumps(metrics))
        self.assertBankError(root, 'prior must come from validation')
        checkpoint = torch.load(
            root / 'crnet-plain-q4/checkpoints/best_nmse.pth', weights_only=True
        )
        metrics['split'] = 'val'
        path.write_text(json.dumps(metrics))
        checkpoint['data_counts']['test'] = {'shards': 1, 'rows': 3, 'usable_rows': 2}
        torch.save(checkpoint, root / 'crnet-plain-q4/checkpoints/best_nmse.pth')
        self.assertBankError(root, 'exclude test')

    def test_mixed_frequency_grids_are_rejected(self):
        root = self.copy_bank(('crnet-plain-q4', 'crnet-plain-q5'))
        run = root / 'crnet-plain-q5'
        checkpoint = torch.load(run / 'checkpoints/best_nmse.pth', weights_only=True)
        args = json.loads((run / 'args.json').read_text())
        for record in (checkpoint, args):
            record['frequency_grid_hz'] = None
        torch.save(checkpoint, run / 'checkpoints/best_nmse.pth')
        (run / 'args.json').write_text(json.dumps(args))
        self.assertBankError(root, 'different frequency grids')
        args['frequency_grid_hz'] = Bank.discover(self.bank_root).frequency_grid_hz
        (run / 'args.json').write_text(json.dumps(args))
        self.assertBankError(root, 'frequency grids differ')

    def test_duplicates_nonfeedback_runs_and_empty_roots_are_rejected(self):
        root = self.copy_bank(('crnet-plain-q4',))
        shutil.copytree(root / 'crnet-plain-q4', root / 'copy')
        self.assertBankError(root, 'same checkpoint as')
        shutil.rmtree(root / 'copy')
        args_path = root / 'crnet-plain-q4/args.json'
        args = json.loads(args_path.read_text())
        args.pop('feedback_config')
        args_path.write_text(json.dumps(args))
        self.assertBankError(root, 'not a parcel feedback run')
        self.assertBankError(Path(tempfile.mkdtemp(dir=self._tmp.name)), 'no complete profiles')

    def rewrite(self, run, edit):
        """同步修改一次运行的 checkpoint 和 args.json 中的同名元数据。"""
        checkpoint = torch.load(run / 'checkpoints/best_nmse.pth', weights_only=True)
        args = json.loads((run / 'args.json').read_text())
        edit(checkpoint, args)
        torch.save(checkpoint, run / 'checkpoints/best_nmse.pth')
        (run / 'args.json').write_text(json.dumps(args))

    def test_nonfinite_selection_nmse_is_rejected(self):
        root = self.copy_bank(('crnet-plain-q4',))
        run = root / 'crnet-plain-q4'
        self.rewrite(run, lambda c, a: c['best_nmse'].update(nmse=float('nan')))
        self.assertBankError(root, 'missing finite validation NMSE')

    def test_thop_keys_are_ignored_consistently(self):
        root = self.copy_bank(('crnet-plain-q4',))
        run = root / 'crnet-plain-q4'
        self.rewrite(
            run,
            lambda c, a: c['state_dict'].update(
                {'codec.encoder.total_ops': torch.zeros(1), 'codec.total_params': torch.zeros(1)}
            ),
        )
        bank = Bank.discover(root)
        model = bank.load('crnet-plain-q4')
        reference = Bank.discover(self.bank_root).profiles['crnet-plain-q4']
        self.assertEqual(bank.profiles['crnet-plain-q4'].encoder_hash, reference.encoder_hash)
        self.assertFalse(model.training)

    def test_grid_shape_and_mixed_csi_shapes_are_rejected(self):
        root = self.copy_bank(('crnet-plain-q4',))
        run = root / 'crnet-plain-q4'
        grid = list(Bank.discover(self.bank_root).frequency_grid_hz)

        def set_grid(values):
            self.rewrite(
                run,
                lambda c, a: (
                    c.update(frequency_grid_hz=values),
                    a.update(frequency_grid_hz=values),
                ),
            )

        set_grid(grid[:-1])
        self.assertBankError(root, 'model expects nc=64')
        set_grid([f + 1e5 for f in grid])
        self.assertBankError(root, 'zero-centered')
        set_grid(grid[::-1])
        self.assertBankError(root, 'ascending')
        # 不同 (nt, nc) 的 profile 不能进同一个库：替换一张卡的配置模拟异形训练产物
        root = self.copy_bank(('crnet-plain-q4', 'crnet-plain-q5'))
        original = registry._build_profile

        def patched(directory):
            profile = original(directory)
            if directory.name == 'crnet-plain-q5':
                profile = dataclasses.replace(
                    profile, config=dataclasses.replace(profile.config, nt=16)
                )
            return profile

        with mock.patch.object(registry, '_build_profile', patched):
            self.assertBankError(root, r'different CSI shapes')

    def test_validation_source_fingerprint(self):
        bank = Bank.discover(self.bank_root)
        self.assertEqual(len({p.val_source for p in bank.profiles.values()}), 1)
        root = self.copy_bank(('crnet-plain-q4',))
        self.rewrite(
            root / 'crnet-plain-q4',
            lambda c, a: (
                c['data_counts']['val'].update(usable_rows=3),
                a['data_counts']['val'].update(usable_rows=3),
            ),
        )
        with self.assertRaisesRegex(BankError, 'samples do not match'):
            Bank.discover(root)

    def test_load_detects_changes_after_discovery(self):
        root = self.copy_bank(('crnet-plain-q4', 'crnet-plain-q5'))
        bank = Bank.discover(root)
        target = root / 'crnet-plain-q4/checkpoints/best_nmse.pth'
        checkpoint = torch.load(target, weights_only=True)
        checkpoint['epoch'] = checkpoint['epoch'] + 1
        torch.save(checkpoint, target)
        with self.assertRaisesRegex(BankError, 'changed after discovery'):
            bank.load('crnet-plain-q4')
        with self.assertRaisesRegex(BankError, 'unknown profile'):
            bank.load('missing')
        self.assertFalse(bank.load('crnet-plain-q5').training)

    # ---- 小规模自动回放：复用上面训练好的 profile ----

    REPLAY_ROWS, REPLAY_USABLE = 14, 12

    @classmethod
    def replay_scenario(cls):
        """在同一数据批次下造一个 14 行（12 行可用）的地块，补上回放需要的时延和位置 sidecar。"""
        folder = cls.data_root / 'parcels' / 'replay-a'
        if not folder.exists():
            folder.mkdir(parents=True)
            rng = np.random.default_rng(23)
            n = cls.REPLAY_ROWS
            values = np.zeros((n, 2, 32, 64), dtype=np.float32)
            usable = np.ones(n, dtype=bool)
            usable[[3, 9]] = False  # 占位行保持全零，不能被回放抽到
            for row in np.flatnonzero(usable):
                rank = int(rng.integers(1, 4))
                h = (rng.normal(size=(32, rank)) + 1j * rng.normal(size=(32, rank))) @ (
                    rng.normal(size=(rank, 64)) + 1j * rng.normal(size=(rank, 64))
                )
                h /= np.sqrt(np.mean(np.abs(h) ** 2))
                values[row] = np.stack((h.real, h.imag))
            np.save(folder / 'csi.npy', values)
            positions = np.zeros((n, 3))
            positions[:, 0] = np.arange(n) * 30.0  # 每个 UE 落在不同的 10 m 空间块
            np.savez(
                folder / 'ue.npz',
                feedback_usable=usable,
                ue_indices=np.arange(5000, 5000 + n),
                tau_ref_s=rng.uniform(5e-8, 4e-7, n),
                ue_positions_m=positions,
            )
        segment = dict(csi='parcels/replay-a/csi.npy', windows=2, cap_bits=40, pair_cap_bits=80)
        return dict(
            fallback='crnet-plain-q4',
            window_size=4,
            seed=5,
            rules=dict(min_users=2, min_blocks=2, block_m=10.0),
            segments=[segment, dict(segment, windows=1, cap_bits=240, pair_cap_bits=480)],
        )

    @staticmethod
    def payload_bits(model, payload):
        """按报告实际字段计逻辑比特：plain 为 code_dim·b；EG 加簇数、每簇峰值与相位字段。"""
        cfg = model.config
        code_bits = cfg.code_dim * cfg.quant_bits
        if payload.count_codes is None:
            return code_bits * len(payload.code)
        clusters = payload.count_codes.long() + 1
        grid = cfg.nt * cfg.angle_oversample * cfg.nc * cfg.delay_oversample
        meta = (grid - 1).bit_length() + cfg.phase_bits
        return int(((cfg.max_clusters - 1).bit_length() + clusters * (code_bits + meta)).sum())

    def test_replay_runs_real_two_ended_inference_with_actual_payloads(self):
        from src.LCMAgent.env.replay import replay

        scenario = self.replay_scenario()
        bank = Bank.discover(self.bank_root)
        encode, decode = FeedbackModel.encode_feedback, FeedbackModel.decode_feedback

        def spied(run):
            encodes, decodes = [], []

            def spy_encode(model, x):
                payload = encode(model, x)
                encodes.append((model, payload))
                return payload

            def spy_decode(model, payload):
                decodes.append((model, payload))
                return decode(model, payload)

            with (
                mock.patch.object(FeedbackModel, 'encode_feedback', spy_encode),
                mock.patch.object(FeedbackModel, 'decode_feedback', spy_decode),
            ):
                result = replay(bank, self.data_root, **run)
            return result, encodes, decodes

        # 第二次回放只支持 q4 与 EG，并给足预算，使 EG 必然作为影子候选被编码、按实际簇数计费
        eg_run = dict(
            scenario,
            supported=['crnet-plain-q4', 'transnet-eg-q2'],
            segments=[dict(scenario['segments'][1], windows=1)],
        )
        eg_result, eg_encodes, eg_decodes = spied(eg_run)
        self.assertIn('transnet-eg-q2', {m.profile_name for m, _ in eg_encodes})
        self.assertEqual(
            sum(e['service_bits'] + e['shadow_bits'] for e in eg_result['events']),
            sum(self.payload_bits(m, p) for m, p in eg_encodes),
        )
        result, encodes, decodes = spied(scenario)
        events = result['events']
        self.assertEqual(len(events), 3)
        encodes, decodes = encodes + eg_encodes, decodes + eg_decodes

        # 真实两端推理：每份报告都由 UE 侧实例编码、BS 侧另一个同身份实例解码，载荷原样到达
        self.assertTrue(encodes)
        self.assertEqual(len(encodes), len(decodes))
        for (ue, sent), (bs, received) in zip(encodes, decodes):
            self.assertIsNot(ue, bs)
            self.assertEqual(ue.profile_identity, bs.profile_identity)
            self.assertEqual(ue.profile_identity, bank.profiles[ue.profile_name].identity)
            self.assertTrue(torch.equal(sent.code, received.code))
            if ue.config.quant_bits:
                self.assertEqual(sent.code.dtype, torch.uint8)
                self.assertLessEqual(int(sent.code.max()), (1 << ue.config.quant_bits) - 1)
            self.assertEqual(tuple(sent.code.shape)[1], ue.config.code_dim)

        # 实际载荷：事件记账等于按真实报告字段逐条计数，且不超过各窗口的单报告与成对上限
        reported = sum(e['service_bits'] + e['shadow_bits'] for e in events)
        self.assertEqual(
            reported, sum(self.payload_bits(m, p) for m, p in encodes[: -len(eg_encodes)])
        )
        for event in events:
            card = bank.profiles[event['active']]
            if card.config.mode == 'plain':
                self.assertEqual(event['service_bits'], card.max_bits * len(event['ue_indices']))
            self.assertLessEqual(event['max_service_bits'], event['cap_bits'])
            self.assertLessEqual(event['max_pair_bits'], event['pair_cap_bits'])
            if event['peer'] is not None:
                self.assertGreater(event['shadow_bits'], 0)

        # 不同窗口不复用 UE，也不抽到占位行
        rows = [r for e in events for r in e['ue_indices']]
        self.assertEqual(len(rows), len(set(rows)))
        self.assertTrue(set(rows) <= {5000 + i for i in range(self.REPLAY_ROWS)} - {5003, 5009})
        self.assertEqual(len(rows), 3 * scenario['window_size'])
        self.assertTrue(all(np.isfinite(s['nmse_linear']) for s in result['private_scores']))

    def test_replay_cli_is_deterministic_and_refuses_to_overwrite(self):
        from src.LCMAgent.env.replay import replay

        scenario = self.replay_scenario()
        work = Path(tempfile.mkdtemp(dir=self._tmp.name))
        # 场景里的路径相对场景文件所在目录解析，所以把场景写在数据根目录下的独立文件名
        scenario_path = self.data_root / f'scenario-{work.name}.json'
        scenario_path.write_text(json.dumps(scenario), encoding='utf-8')
        output = work / 'replay.json'
        command = [
            sys.executable,
            '-m',
            'src.LCMAgent',
            'bank-replay',
            '--bank',
            str(self.bank_root),
            '--scenario',
            str(scenario_path),
            '--output',
            str(output),
        ]
        repo = Path(registry.__file__).resolve().parents[3]
        first = subprocess.run(command, capture_output=True, text=True, timeout=300, cwd=repo)
        self.assertEqual(first.returncode, 0, first.stderr[-2000:])
        written = output.read_bytes()
        expected = replay(Bank.discover(self.bank_root), self.data_root, **scenario)
        # CLI 固定 2 个线程，本测试进程为 1 个；卷积归约顺序不同会带来 1e-6 量级浮点差，
        # 所以离散字段（决策、UE、比特、模型身份）逐项相等，浮点字段按相对容差比较。
        cli_events = json.loads(written)['events']
        ref_events = json.loads(json.dumps(expected['events']))
        self.assertEqual(len(cli_events), len(ref_events))
        for cli_event, ref_event in zip(cli_events, ref_events):
            self.assertEqual(cli_event.keys(), ref_event.keys())
            for key, value in ref_event.items():
                if isinstance(value, float):
                    self.assertAlmostEqual(cli_event[key], value, delta=1e-4 * max(1.0, abs(value)))
                else:
                    self.assertEqual(cli_event[key], value, key)
        second = subprocess.run(command, capture_output=True, text=True, timeout=300, cwd=repo)
        self.assertNotEqual(second.returncode, 0)
        self.assertEqual(output.read_bytes(), written)

    def test_llm_cli_records_live_calls_and_replays_them_offline(self):
        from .test_llm import endpoint

        work = Path(tempfile.mkdtemp(dir=self._tmp.name))
        env = work / '.env'
        scenario_path = self.data_root / f'scenario-{work.name}.json'
        scenario_path.write_text(json.dumps(self.replay_scenario()), encoding='utf-8')
        record = work / 'llm.jsonl'
        repo = Path(registry.__file__).resolve().parents[3]

        def cli(name, *extra):
            command = [
                sys.executable,
                '-m',
                'src.LCMAgent',
                'bank-replay',
                '--bank',
                str(self.bank_root),
                '--scenario',
                str(scenario_path),
                '--output',
                str(work / name),
                *extra,
            ]
            return subprocess.run(command, capture_output=True, text=True, timeout=300, cwd=repo)

        with endpoint() as (port, requests):
            env.write_text(f'base_url=http://127.0.0.1:{port}\nmodel=test\napi_key=test-secret\n')
            live = cli(
                'live.json',
                '--policy',
                'llm-live',
                '--env-file',
                str(env),
                '--policy-trace',
                str(record),
            )
            self.assertEqual(live.returncode, 0, live.stderr[-2000:])
            self.assertTrue(requests)
        offline = cli('replay.json', '--policy', 'llm-replay', '--policy-trace', str(record))
        self.assertEqual(offline.returncode, 0, offline.stderr[-2000:])
        live_out = json.loads((work / 'live.json').read_text())
        replay_out = json.loads((work / 'replay.json').read_text())
        # 同为 CLI 两线程：事件逐项相同，且确实发生过 LLM 选出的验证窗口
        self.assertEqual(live_out['events'], replay_out['events'])
        self.assertTrue(any(e['purpose'] == 'validate' for e in live_out['events']))
        self.assertEqual(live_out['settings']['policy'], 'llm-live')
        self.assertEqual(live_out['private_scores'], replay_out['private_scores'])
        self.assertEqual(live_out['policy_calls'], replay_out['policy_calls'])
        self.assertTrue(all(call['status'] == 'ok' for call in replay_out['policy_calls']))
        for text in (record.read_text(), (work / 'live.json').read_text()):
            self.assertNotIn('test-secret', text)
        self.assertNotIn('replay-a', record.read_text())  # 区域名已匿名化
        # 缺录制参数、录制不存在、录制已存在（拒绝覆盖）都是输入错误
        for number, (extra, message) in enumerate(
            (
                (('--policy', 'llm-replay'), 'requires --policy-trace'),
                (
                    ('--policy', 'llm-replay', '--policy-trace', str(work / 'none.jsonl')),
                    'none.jsonl',
                ),
                (
                    ('--policy', 'llm-live', '--env-file', str(env), '--policy-trace', str(record)),
                    'llm.jsonl',
                ),
            )
        ):
            with self.subTest(extra=extra):
                result = cli(f'bad-{number}.json', *extra)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)


if __name__ == '__main__':
    unittest.main()
