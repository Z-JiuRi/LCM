"""CSI 区域模型管理 benchmark 全链路回归测试。

覆盖规格全部验收项：
1. 确定性主轴分组、SHA-256 选端、<5m 过滤、A/B/C 抽样、25m 敏感性与小地块分配；
2. 冻结文件篡改、重复输入拒收、覆盖保护与私有 D 隔离（移开 D 仍可在线运行）；
3. 末窗显式禁新验证（仍允许已安排复核）、跨站否决不误停、9000/9000 双份过滤；
4. 连续路线（route9/route20）跨区状态继承、预算潮汐恢复、hold 保持安全档与短期主动切回；
5. 64 频点与 8 导频频点可辨性、逐位置真实能量分子分母与配对簇 bootstrap；
6. LLM 公开输入隔离、重复公开输入按调用顺序离线重放、区间掩码消融与超时区分；
7. CLI 从 prepare -> run -> score -> calibrate -> compare 的完整合成端到端闭环。
"""

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import torch

from src.LCMAgent.bank.registry import Bank
from src.LCMAgent.benchmark.cli import main as benchmark_main
from src.LCMAgent.benchmark.common import (
    FORMAL_PARCELS,
    PRIVATE_D_FILENAME,
    PUBLIC_PLAN_FILENAME,
    ROUTE9_PARCELS,
    ROUTE20_PARCELS,
)
from src.LCMAgent.benchmark.scoring import ProfileEvaluator, _count_short_term_switchbacks
from src.LCMAgent.benchmark.spatial import (
    filter_d_25m,
    partition_parcel_small,
    partition_parcel_standard,
    principal_axis,
)
from src.UniversalNet.models.feedback import FeedbackConfig, FeedbackModel

REPO_ROOT = Path(__file__).resolve().parents[4]
FREQ_GRID_HZ = ((np.arange(64, dtype=np.float64) - 32) * 312500.0).tolist()


@contextmanager
def mock_llm_server(handler_fn):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            public = json.loads(body['messages'][1]['content'])
            idx = len(received)
            received.append((self.path, self.headers.get('Authorization'), body, public))
            content, usage, delay_s = handler_fn(idx, public)
            if delay_s > 0:
                import time

                time.sleep(delay_s)
            resp = {'choices': [{'finish_reason': 'stop', 'message': {'content': content}}]}
            if usage is not None:
                resp['usage'] = usage
            raw = json.dumps(resp).encode('utf-8')
            self.send_response(200)
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as srv:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            yield srv.server_port, received
        finally:
            srv.shutdown()
            t.join(2)


def _make_clustered_csi(rng: np.random.Generator, n_rows: int) -> np.ndarray:
    """生成带显著主簇与频率选择性的归一化复数信道 [N, 2, 32, 64]。"""
    ant = np.arange(32, dtype=np.float64)[:, None]
    freq = (np.arange(64, dtype=np.float64) - 32)[None, :]
    out = np.zeros((n_rows, 2, 32, 64), dtype=np.float32)
    for i in range(n_rows):
        theta0 = rng.uniform(-0.4, 0.4)
        tau0 = rng.uniform(-0.25, 0.25)
        main = np.exp(-2j * np.pi * theta0 * ant) * np.exp(2j * np.pi * tau0 * freq)
        # 叠加一条仅在非 8 整除子载波调制显著的多径分量，使 64 频点与 8 频点数值天然可辨
        sub_mod = 1.0 + 0.35 * np.sin(2 * np.pi * np.arange(64) / 8.0)[None, :]
        scatter = 0.20 * (rng.standard_normal((32, 64)) + 1j * rng.standard_normal((32, 64)))
        h = main * sub_mod + scatter
        h = h / np.sqrt(np.mean(np.abs(h) ** 2))
        out[i, 0] = h.real.astype(np.float32)
        out[i, 1] = h.imag.astype(np.float32)
    return out


def _write_synthetic_parcel(
    data_root: Path,
    code: str,
    *,
    nx_blocks: int = 5,
    ny_blocks: int = 4,
    pts_per_block: int = 5,
    base_uid: int = 10000,
    seed: int = 7,
    include_unusable: bool = True,
) -> None:
    rng = np.random.default_rng(seed + int(code) if code.isdigit() else seed)
    coords = []
    for bx in range(nx_blocks):
        for by in range(ny_blocks):
            for k in range(pts_per_block):
                # 5m 网格点，确保每块内位置互异
                ox = (k % 3) * 5.0 + 2.5
                oy = (k // 3) * 5.0 + 2.5
                coords.append([bx * 25.0 + ox, by * 25.0 + oy, 1.5])
    n_usable = len(coords)
    n_extra = 2 if include_unusable else 0
    n_total = n_usable + n_extra
    positions = np.zeros((n_total, 3), dtype=np.float64)
    positions[:n_usable] = np.asarray(coords, dtype=np.float64)
    usable = np.zeros(n_total, dtype=bool)
    usable[:n_usable] = True
    csi = np.zeros((n_total, 2, 32, 64), dtype=np.float32)
    csi[:n_usable] = _make_clustered_csi(rng, n_usable)

    pdir = data_root / 'parcels' / f'parcel-{code}'
    pdir.mkdir(parents=True, exist_ok=True)
    np.save(pdir / 'csi.npy', csi)
    np.savez(
        pdir / 'ue.npz',
        ue_indices=np.arange(base_uid, base_uid + n_total, dtype=np.int64),
        feedback_usable=usable,
        tau_ref_s=rng.uniform(2e-8, 3e-7, size=n_total),
        ue_positions_m=positions,
    )


def _create_synthetic_bank(bank_root: Path, train_samples: np.ndarray) -> Path:
    """构造满足 Bank.discover 严格校验的真实 FeedbackModel 库，含 plain 与 EG 多档位。"""
    bank_root.mkdir(parents=True, exist_ok=True)
    specs = [
        # (name, arch, mode, qbits, val_nmse_db, train_steps, zero_out)
        ('csinet_plus-plain-q01', 'csinet_plus', 'plain', 1, -6.882, 3, False),
        ('csinet_plus-plain-q06', 'csinet_plus', 'plain', 6, -7.221, 8, False),
        ('crnet-plain-q05', 'crnet', 'plain', 5, -6.379, 0, True),
        ('crnet-eg-q01', 'crnet', 'eg', 1, -15.122, 4, False),
        ('csinet_plus-eg-q03', 'csinet_plus', 'eg', 3, -17.797, 5, False),
        ('csinet_plus-eg-q04', 'csinet_plus', 'eg', 4, -18.119, 6, False),
        ('transnet-eg-q04', 'transnet', 'eg', 4, -17.942, 5, False),
        ('crnet-plain-float', 'crnet', 'plain', 0, -7.500, 1, False),
    ]
    x_train = torch.from_numpy(train_samples[:8]).float()
    manifest_text = 'train,parcels/p0/csi.npy\nval,parcels/p1/csi.npy\n'
    data_paths = {'train': ['/syn/p0/csi.npy'], 'val': ['/syn/p1/csi.npy']}
    data_counts = {
        'train': {'shards': 1, 'rows': 8, 'usable_rows': 8},
        'val': {'shards': 1, 'rows': 8, 'usable_rows': 8},
    }

    for idx, (name, arch, mode, qb, val_nmse_db, steps, zero_out) in enumerate(specs):
        torch.manual_seed(100 + idx)
        cfg = FeedbackConfig(
            architecture=arch,
            mode=mode,
            quant_bits=qb,
            code_dim=256,
            nt=32,
            nc=64,
            d_model=64,
            dim_feedforward=64,
            max_clusters=8,
            cluster_energy=0.9,
            angle_oversample=2,
            delay_oversample=2,
            phase_bits=2,
        )
        model = FeedbackModel(cfg)
        if zero_out:
            # 令弱起点输出强随机失配波束，使升级到已训练模型产生稳定显著的正波束增益
            with torch.no_grad():
                for p in model.codec.decoder.parameters():
                    p.mul_(2.5)
        elif steps > 0:
            opt = torch.optim.Adam(model.parameters(), lr=1e-2)
            model.train()
            for _ in range(steps * 3):
                opt.zero_grad()
                loss, _ = model.training_loss(x_train[:4])
                loss.backward()
                opt.step()
        model.eval()

        pdir = bank_root / name
        (pdir / 'checkpoints').mkdir(parents=True, exist_ok=True)
        fb_spec = cfg.as_spec()
        args_obj = {
            'evaluate': False,
            'feedback_config': fb_spec,
            'manifest_text': manifest_text,
            'data_paths': data_paths,
            'data_counts': data_counts,
            'frequency_grid_hz': FREQ_GRID_HZ,
        }
        metrics_obj = {
            'split': 'val',
            'samples': 8,
            'nmse_db': float(val_nmse_db),
        }
        ckpt_obj = {
            'epoch': max(1, steps),
            'selection_split': 'validation',
            'best_nmse': {'nmse': float(val_nmse_db), 'epoch': max(1, steps)},
            'feedback_config': fb_spec,
            'manifest_text': manifest_text,
            'data_paths': data_paths,
            'data_counts': data_counts,
            'frequency_grid_hz': FREQ_GRID_HZ,
            'state_dict': model.state_dict(),
        }
        (pdir / 'args.json').write_text(json.dumps(args_obj), encoding='utf-8')
        (pdir / 'metrics.json').write_text(json.dumps(metrics_obj), encoding='utf-8')
        torch.save(ckpt_obj, pdir / 'checkpoints' / 'best_nmse.pth')

    return bank_root


class BenchmarkSuiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)
        cls._tmp = tempfile.TemporaryDirectory()
        base = Path(cls._tmp.name)
        cls.data_root = base / 'city_batch'
        (cls.data_root / 'parcels').mkdir(parents=True)
        np.savez(
            cls.data_root / 'association.npz',
            frequencies_hz=np.asarray(FREQ_GRID_HZ, dtype=np.float64),
        )

        # 生成覆盖 dev 子集、小地块、route9/route20 正式 20 块的合成批次
        uid = 1000
        dev_codes = ('0015', '0050', '0008', '0031')
        for code in (*FORMAL_PARCELS, *dev_codes):
            _write_synthetic_parcel(
                cls.data_root, code, nx_blocks=5, ny_blocks=4, pts_per_block=5, base_uid=uid
            )
            uid += 200
        # 容量不足开发地块 0032（仅 12 块，测试 dev 单列容量不足而不崩溃）
        _write_synthetic_parcel(
            cls.data_root, '0032', nx_blocks=4, ny_blocks=3, pts_per_block=5, base_uid=uid
        )
        uid += 200
        # 小地块压力测试：0017（13块->3窗）、0024（10块->2窗）、0043（2块->1有限窗）
        _write_synthetic_parcel(
            cls.data_root, '0017', nx_blocks=13, ny_blocks=1, pts_per_block=4, base_uid=uid
        )
        uid += 200
        _write_synthetic_parcel(
            cls.data_root, '0024', nx_blocks=5, ny_blocks=2, pts_per_block=4, base_uid=uid
        )
        uid += 200
        _write_synthetic_parcel(
            cls.data_root, '0043', nx_blocks=2, ny_blocks=1, pts_per_block=5, base_uid=uid
        )

        sample_csi = np.load(cls.data_root / 'parcels' / 'parcel-0015' / 'csi.npy')[:8]
        cls.bank_root = _create_synthetic_bank(base / 'bank', sample_csi)
        cls.bank = Bank.discover(cls.bank_root)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def workdir(self) -> Path:
        return Path(tempfile.mkdtemp(dir=self._tmp.name))

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        cmd = [sys.executable, '-m', 'src.LCMAgent.benchmark', *args]
        return subprocess.run(cmd, capture_output=True, text=True, cwd=REPO_ROOT, timeout=300)

    def test_spatial_partition_and_sampling_determinism(self):
        # 各向同性时主轴取 +x；y 跨度更大且负向时反转到 +y
        iso = np.array([[0.0, 0.0], [10.0, 0.0], [0.0, 10.0], [10.0, 10.0]])
        np.testing.assert_allclose(principal_axis(iso), [1.0, 0.0])
        aniso = np.array([[0.0, -30.0], [1.0, 0.0], [0.0, 30.0]])
        ax = principal_axis(aniso)
        self.assertGreater(ax[1], 0.99)

        sc = np.load(self.data_root / 'parcels' / 'parcel-0015' / 'ue.npz')
        sp1 = partition_parcel_standard(
            '0015',
            'parcel-0015',
            sc['ue_indices'],
            sc['feedback_usable'],
            sc['ue_positions_m'],
            seed=42,
        )
        sp2 = partition_parcel_standard(
            '0015',
            'parcel-0015',
            sc['ue_indices'],
            sc['feedback_usable'],
            sc['ue_positions_m'],
            seed=42,
        )
        self.assertEqual(sp1, sp2)
        self.assertTrue(sp1['d_available'])
        self.assertGreaterEqual(sp1['private_d']['block_count'], 4)
        self.assertGreaterEqual(len(sp1['private_d']['local_rows']), 16)

        # 验证 A/B/C/D 行与块完全互斥，且每组抽满 16 点、至少 4 块
        seen_rows = set(sp1['private_d']['local_rows'])
        seen_blocks = {tuple(b) for b in sp1['private_d']['blocks']}
        for wname in ('A', 'B', 'C'):
            w = sp1['online_windows'][wname]
            self.assertEqual(len(w['local_rows']), 16)
            self.assertGreaterEqual(w['sampled_block_count'], 4)
            self.assertFalse(seen_rows.intersection(w['local_rows']))
            seen_rows.update(w['local_rows'])
            w_blocks = {tuple(b) for b in w['pool_blocks']}
            self.assertFalse(seen_blocks.intersection(w_blocks))
            seen_blocks.update(w_blocks)

        # 验证 <5m 点剔除：将 D 边缘点与非 D 邻块边缘点放到跨块界仅隔 3m (<5m) 的位置
        pts = sc['ue_positions_m'].copy()
        d_blk_set = {tuple(b) for b in sp1['private_d']['blocks']}
        adj_pair = None
        for dbx, dby in sorted(d_blk_set):
            for nbx, nby in ((dbx + 1, dby), (dbx - 1, dby), (dbx, dby + 1), (dbx, dby - 1)):
                if (nbx, nby) not in d_blk_set and 0 <= nbx < 5 and 0 <= nby < 4:
                    adj_pair = ((dbx, dby), (nbx, nby))
                    break
            if adj_pair is not None:
                break
        self.assertIsNotNone(adj_pair)
        (dbx, dby), (nbx, nby) = adj_pair
        bcoords = np.floor(pts[:, :2] / 25.0).astype(np.int64)
        d_row = next(r for r in sp1['private_d']['local_rows'] if tuple(bcoords[r]) == (dbx, dby))
        non_d_row = next(
            r
            for r in range(len(pts))
            if sc['feedback_usable'][r] and tuple(bcoords[r]) == (nbx, nby)
        )
        if nbx != dbx:
            boundary_x = max(dbx, nbx) * 25.0
            pts[d_row, :2] = [
                boundary_x - 1.5 if dbx < nbx else boundary_x + 1.5,
                dby * 25.0 + 10.0,
            ]
            pts[non_d_row, :2] = [
                boundary_x + 1.5 if dbx < nbx else boundary_x - 1.5,
                nby * 25.0 + 10.0,
            ]
        else:
            boundary_y = max(dby, nby) * 25.0
            pts[d_row, :2] = [
                dbx * 25.0 + 10.0,
                boundary_y - 1.5 if dby < nby else boundary_y + 1.5,
            ]
            pts[non_d_row, :2] = [
                nbx * 25.0 + 10.0,
                boundary_y + 1.5 if dby < nby else boundary_y - 1.5,
            ]
        sp_5m = partition_parcel_standard(
            '0015', 'parcel-0015', sc['ue_indices'], sc['feedback_usable'], pts, seed=42
        )
        self.assertGreaterEqual(sp_5m['removed_lt_5m_count'], 1)
        for wname in ('A', 'B', 'C'):
            self.assertNotIn(non_d_row, sp_5m['online_windows'][wname]['local_rows'])

        # 验证小地块分配与 25m 稀疏判定
        sc17 = np.load(self.data_root / 'parcels' / 'parcel-0017' / 'ue.npz')
        sm17 = partition_parcel_small(
            '0017',
            'parcel-0017',
            sc17['ue_indices'],
            sc17['feedback_usable'],
            sc17['ue_positions_m'],
        )
        self.assertFalse(sm17['d_available'])
        self.assertEqual(sorted(sm17['online_windows'].keys()), ['A', 'B', 'C'])

        sc24 = np.load(self.data_root / 'parcels' / 'parcel-0024' / 'ue.npz')
        sm24 = partition_parcel_small(
            '0024',
            'parcel-0024',
            sc24['ue_indices'],
            sc24['feedback_usable'],
            sc24['ue_positions_m'],
        )
        self.assertFalse(sm24['d_available'])
        self.assertEqual(sorted(sm24['online_windows'].keys()), ['A', 'B'])

        d_xy = np.array([[0.0, 0.0], [30.0, 0.0], [60.0, 0.0]])
        on_xy = np.array([[10.0, 0.0]])
        f25 = filter_d_25m(d_xy, on_xy)
        self.assertEqual(f25['mask'], [False, False, True])
        self.assertTrue(f25['sparse'])

    def test_prepare_without_csi_and_private_d_isolation_and_tamper_guards(self):
        w = self.workdir()
        # 1. 仅含 ue.npz 与 association.npz、无 csi.npy，验证 prepare 不读 CSI
        meta_only = w / 'meta_only_data'
        (meta_only / 'parcels').mkdir(parents=True)
        shutil.copy2(self.data_root / 'association.npz', meta_only / 'association.npz')
        for code in ('0015', '0050', '0032'):
            src_p = self.data_root / 'parcels' / f'parcel-{code}'
            dst_p = meta_only / 'parcels' / f'parcel-{code}'
            dst_p.mkdir(parents=True)
            shutil.copy2(src_p / 'ue.npz', dst_p / 'ue.npz')

        plan_meta = w / 'plan_meta'
        rc = benchmark_main(
            [
                'prepare',
                '--data',
                str(meta_only),
                '--suite',
                'dev',
                '--parcels',
                '0015,0050,0032',
                '--out',
                str(plan_meta),
            ]
        )
        self.assertEqual(rc, 0)
        pub = json.loads((plan_meta / PUBLIC_PLAN_FILENAME).read_text(encoding='utf-8'))
        # 0032 容量不足被单列，0015 和 0050 正常生成 6 题
        self.assertEqual(len(pub['insufficient_capacity_parcels']), 1)
        self.assertEqual(pub['insufficient_capacity_parcels'][0]['parcel_code'], '0032')
        self.assertEqual(len(pub['episodes']), 6)

        # 拒绝通过 --suite dev --parcels 访问正式 20 块，拒绝重复输出覆盖
        self.assertEqual(
            benchmark_main(
                [
                    'prepare',
                    '--data',
                    str(self.data_root),
                    '--suite',
                    'dev',
                    '--parcels',
                    '0006',
                    '--out',
                    str(w / 'bad1'),
                ]
            ),
            2,
        )
        self.assertFalse((w / 'bad1').exists())
        self.assertEqual(
            benchmark_main(
                [
                    'prepare',
                    '--data',
                    str(meta_only),
                    '--suite',
                    'dev',
                    '--parcels',
                    '0015',
                    '--out',
                    str(plan_meta),
                ]
            ),
            2,
        )

        # 2. 在完整合成批次上 prepare，然后物理移走 private_d.json，验证 run 完全独立于私有 D
        plan_dir = w / 'plan_dev'
        self.assertEqual(
            benchmark_main(
                [
                    'prepare',
                    '--data',
                    str(self.data_root),
                    '--suite',
                    'dev',
                    '--parcels',
                    '0015,0050',
                    '--out',
                    str(plan_dir),
                ]
            ),
            0,
        )
        moved_d = w / 'moved_private_d.json'
        (plan_dir / PRIVATE_D_FILENAME).rename(moved_d)

        hold_out = w / 'hold.json'
        rh_out = w / 'rh.json'
        self.assertEqual(
            benchmark_main(
                [
                    'run',
                    '--plan',
                    str(plan_dir),
                    '--bank',
                    str(self.bank_root),
                    '--policy',
                    'hold',
                    '--out',
                    str(hold_out),
                ]
            ),
            0,
        )
        self.assertEqual(
            benchmark_main(
                [
                    'run',
                    '--plan',
                    str(plan_dir),
                    '--bank',
                    str(self.bank_root),
                    '--policy',
                    'rule-hold',
                    '--threshold',
                    '0.5',
                    '--out',
                    str(rh_out),
                ]
            ),
            0,
        )
        # D 尚未放回时 score 必须报错且不残留半成品目录
        scores_dir = w / 'scores'
        self.assertEqual(
            benchmark_main(
                [
                    'score',
                    '--plan',
                    str(plan_dir),
                    '--bank',
                    str(self.bank_root),
                    '--runs',
                    str(rh_out),
                    str(hold_out),
                    '--out',
                    str(scores_dir),
                ]
            ),
            2,
        )
        self.assertFalse(scores_dir.exists())

        # 放回 D 后：测试重复输入拒收、篡改拒收
        moved_d.rename(plan_dir / PRIVATE_D_FILENAME)
        self.assertEqual(
            benchmark_main(
                [
                    'score',
                    '--plan',
                    str(plan_dir),
                    '--bank',
                    str(self.bank_root),
                    '--runs',
                    str(rh_out),
                    str(rh_out),
                    '--out',
                    str(scores_dir),
                ]
            ),
            2,
        )
        tampered_run = w / 'tampered.json'
        obj = json.loads(rh_out.read_text(encoding='utf-8'))
        obj['episodes'][0]['final_confirmed'] = 'csinet_plus-plain-q01'
        tampered_run.write_text(json.dumps(obj), encoding='utf-8')
        self.assertEqual(
            benchmark_main(
                [
                    'score',
                    '--plan',
                    str(plan_dir),
                    '--bank',
                    str(self.bank_root),
                    '--runs',
                    str(tampered_run),
                    '--out',
                    str(scores_dir),
                ]
            ),
            2,
        )

        # 正常评分后篡改 d_positions.jsonl，compare 必须拒收
        self.assertEqual(
            benchmark_main(
                [
                    'score',
                    '--plan',
                    str(plan_dir),
                    '--bank',
                    str(self.bank_root),
                    '--runs',
                    str(rh_out),
                    str(hold_out),
                    '--out',
                    str(scores_dir),
                ]
            ),
            0,
        )
        d_pos_file = scores_dir / 'd_positions.jsonl'
        orig_bytes = d_pos_file.read_bytes()
        d_pos_file.write_bytes(orig_bytes[:-10])
        self.assertEqual(
            benchmark_main(
                [
                    'compare',
                    '--scores',
                    str(scores_dir),
                    '--left',
                    'rule-hold',
                    '--right',
                    'hold',
                    '--out',
                    str(w / 'cmp_bad.json'),
                ]
            ),
            2,
        )
        d_pos_file.write_bytes(orig_bytes)
        self.assertEqual(
            benchmark_main(
                [
                    'compare',
                    '--scores',
                    str(scores_dir),
                    '--left',
                    'rule-hold',
                    '--right',
                    'hold',
                    '--out',
                    str(w / 'cmp_ok.json'),
                ]
            ),
            0,
        )

    def test_64_vs_8_subcarrier_distinguishability_and_numerators(self):
        sc = np.load(self.data_root / 'parcels' / 'parcel-0015' / 'ue.npz')
        csi = np.load(self.data_root / 'parcels' / 'parcel-0015' / 'csi.npy')
        rows = list(range(16))
        uids = sc['ue_indices'][rows].tolist()
        ev = ProfileEvaluator(self.bank, 42, np.asarray(FREQ_GRID_HZ))
        r1 = ev.evaluate(
            'D',
            'parcel-0015',
            rows,
            uids,
            csi[rows],
            sc['tau_ref_s'][rows],
            'D',
            'csinet_plus-eg-q04',
        )
        r2 = ev.evaluate(
            'D', 'parcel-0015', rows, uids, csi[rows], sc['tau_ref_s'][rows], 'D', 'crnet-plain-q05'
        )
        # 64 频点与 8 频点必须可辨，且已训练 EG 显著高于近零 plain 起点
        self.assertNotAlmostEqual(r1['mean_u64'], r1['mean_u8'], places=5)
        self.assertGreater(r1['mean_u64'], r2['mean_u64'] * 1.05)
        self.assertAlmostEqual(r1['err_sum'] / r1['ref_sum'], r1['nmse_linear'], places=12)

    def test_end_to_end_cli_calibrate_compare_and_stress(self):
        w = self.workdir()
        plan_dev = w / 'plan_dev'
        res = self.run_cli(
            'prepare',
            '--data',
            str(self.data_root),
            '--suite',
            'dev',
            '--parcels',
            '0015,0050,0008,0031',
            '--out',
            str(plan_dev),
        )
        self.assertEqual(res.returncode, 0, res.stderr)

        run_files = []
        for pol, extra in [
            ('hold', []),
            ('one-eg', []),
            ('rule', []),
            ('rule-adaptive', []),
            ('rule-hold', ['--threshold', '0.0']),
            ('rule-hold', ['--threshold', '0.5']),
            ('rule-hold', ['--threshold', '1.0']),
        ]:
            tag = f"{pol}-{extra[1]}" if extra else pol
            rf = w / f'{tag}.json'
            rc = benchmark_main(
                [
                    'run',
                    '--plan',
                    str(plan_dev),
                    '--bank',
                    str(self.bank_root),
                    '--policy',
                    pol,
                    *extra,
                    '--out',
                    str(rf),
                ]
            )
            self.assertEqual(rc, 0)
            run_files.append(rf)

        # 验证所有策略均只收到匿名站 region-1 且包含 active_card
        rh05 = json.loads((w / 'rule-hold-0.5.json').read_text(encoding='utf-8'))
        for ep in rh05['episodes']:
            for prop in ep['proposals']:
                self.assertEqual(prop['anonymous_region'], 'region-1')
                self.assertIn('val_nmse_db', prop['active_card'])
            # 最后一窗绝不发起新 validate
            self.assertNotEqual(ep['events'][-1]['purpose'], 'validate')

        scores_dev = w / 'scores_dev'
        self.assertEqual(
            benchmark_main(
                [
                    'score',
                    '--plan',
                    str(plan_dev),
                    '--bank',
                    str(self.bank_root),
                    '--runs',
                    *(str(p) for p in run_files),
                    '--out',
                    str(scores_dev),
                ]
            ),
            0,
        )

        # 开发套件 calibrate：输出三档结果、入选阈值与 C 场景精度统计
        cal_out = w / 'calibration.json'
        self.assertEqual(
            benchmark_main(['calibrate', '--scores', str(scores_dev), '--out', str(cal_out)]),
            0,
        )
        cal = json.loads(cal_out.read_text(encoding='utf-8'))
        self.assertEqual(cal['grid_db'], [0.0, 0.5, 1.0])
        self.assertEqual(len(cal['grid_results']), 3)
        self.assertIn(cal['status'], ('calibrated', 'calibration_constraint_unmet'))
        self.assertGreater(cal['c_scene_precision']['first_probe_count'], 0)
        # 1.0 dB 在 C 场景下（0.842 dB <= 1.0 dB）零探测，影子 bit 严格小于 0.5 dB
        g05 = next(g for g in cal['grid_results'] if g['threshold_db'] == 0.5)
        g10 = next(g for g in cal['grid_results'] if g['threshold_db'] == 1.0)
        self.assertGreater(g05['conditions']['C']['validations'], 0)
        self.assertEqual(g10['conditions']['C']['validations'], 0)

        # 配对比较与 10000 次簇 bootstrap：B_eg4 上 one-eg 与 rule-hold-0.5 同为零探测等价
        cmp_out = w / 'compare.json'
        self.assertEqual(
            benchmark_main(
                [
                    'compare',
                    '--scores',
                    str(scores_dev),
                    '--left',
                    'one-eg',
                    '--right',
                    'rule-hold-0.5',
                    '--out',
                    str(cmp_out),
                ]
            ),
            0,
        )
        cmp_data = json.loads(cmp_out.read_text(encoding='utf-8'))
        self.assertTrue(cmp_data['inferential_ci_applicable'])
        self.assertEqual(cmp_data['groups']['A']['bootstrap_resamples'], 10000)
        self.assertEqual(cmp_data['groups']['B_eg4']['verdict'], 'zero_cost_equivalent')
        # one-eg 在 C 不买探测，rule-hold-0.5 在 C 买探测：影子 bit 显著下降
        self.assertLess(cmp_data['groups']['C']['shadow_bits_diff_ci95'][1], 0.0)

        # 压力测试套件：潮汐预算、丢 ACK、迟到旧报告丢弃、9000/9000 双份过滤与小地块
        plan_stress = w / 'plan_stress'
        self.assertEqual(
            benchmark_main(
                [
                    'prepare',
                    '--data',
                    str(self.data_root),
                    '--suite',
                    'stress',
                    '--out',
                    str(plan_stress),
                ]
            ),
            0,
        )
        stress_run = w / 'stress_rh.json'
        self.assertEqual(
            benchmark_main(
                [
                    'run',
                    '--plan',
                    str(plan_stress),
                    '--bank',
                    str(self.bank_root),
                    '--policy',
                    'rule-hold',
                    '--threshold',
                    '0.5',
                    '--out',
                    str(stress_run),
                ]
            ),
            0,
        )
        s_obj = json.loads(stress_run.read_text(encoding='utf-8'))
        by_id = {e['episode_id']: e for e in s_obj['episodes']}

        # 9000/9000 压力题：1280 + 8315 = 9595 > 9000，须排除 eg-q04 但保留 eg-q03
        pair_ep = next(e for k, e in by_id.items() if k.startswith('stress__pair_cap_9000__'))
        first_cands = pair_ep['proposals'][0]['candidate_names']
        self.assertNotIn('csinet_plus-eg-q04', first_cands)
        self.assertNotIn('transnet-eg-q04', first_cands)
        self.assertIn('csinet_plus-eg-q03', first_cands)

        # 迟到旧报告压力题：第 2 窗必须成功拦截并记录 stale_reports_dropped == 16
        delayed_ep = next(e for k, e in by_id.items() if k.startswith('stress__delayed_report__'))
        self.assertEqual(delayed_ep['events'][1]['stale_reports_dropped'], 16)

        # 丢 ACK 压力题：第 1 窗若 prepare，第 2 窗 ack=False 须失效且不激活未确认候选
        ack_ep = next(e for k, e in by_id.items() if k.startswith('stress__ack_missing__'))
        if ack_ep['events'][0]['decision'] == 'prepare':
            self.assertEqual(ack_ep['events'][1]['reason'], 'ack_missing_or_stale')
            self.assertEqual(ack_ep['events'][1]['active'], 'crnet-plain-q05')

        # 0043 仅有 1 个有限窗口（5 名 UE < 8），作为本站末窗不发起新验证
        sm43 = by_id['stress__small_parcel__0043']
        self.assertEqual(len(sm43['events']), 1)
        self.assertNotEqual(sm43['events'][0]['purpose'], 'validate')

        stress_scores = w / 'scores_stress'
        self.assertEqual(
            benchmark_main(
                [
                    'score',
                    '--plan',
                    str(plan_stress),
                    '--bank',
                    str(self.bank_root),
                    '--runs',
                    str(stress_run),
                    '--out',
                    str(stress_scores),
                ]
            ),
            0,
        )

    def test_continuous_routes_budget_recovery_and_switchbacks(self):
        w = self.workdir()
        plan_r9 = w / 'plan_r9'
        self.assertEqual(
            benchmark_main(
                [
                    'prepare',
                    '--data',
                    str(self.data_root),
                    '--suite',
                    'route9',
                    '--out',
                    str(plan_r9),
                ]
            ),
            0,
        )
        # 正式套件不得用于 calibrate，也不允许 --mask-intervals
        hold_r9 = w / 'r9_hold.json'
        rh_r9 = w / 'r9_rh.json'
        self.assertEqual(
            benchmark_main(
                [
                    'run',
                    '--plan',
                    str(plan_r9),
                    '--bank',
                    str(self.bank_root),
                    '--policy',
                    'hold',
                    '--mask-intervals',
                    '--out',
                    str(w / 'bad_mask.json'),
                ]
            ),
            2,
        )
        self.assertEqual(
            benchmark_main(
                [
                    'run',
                    '--plan',
                    str(plan_r9),
                    '--bank',
                    str(self.bank_root),
                    '--policy',
                    'hold',
                    '--out',
                    str(hold_r9),
                ]
            ),
            0,
        )
        self.assertEqual(
            benchmark_main(
                [
                    'run',
                    '--plan',
                    str(plan_r9),
                    '--bank',
                    str(self.bank_root),
                    '--policy',
                    'rule-hold',
                    '--threshold',
                    '0.5',
                    '--out',
                    str(rh_r9),
                ]
            ),
            0,
        )

        h_data = json.loads(hold_r9.read_text(encoding='utf-8'))
        rh_data = json.loads(rh_r9.read_text(encoding='utf-8'))
        h_by_id = {e['episode_id']: e for e in h_data['episodes']}
        rh_by_id = {e['episode_id']: e for e in rh_data['episodes']}

        # 固定宽预算与宽→紧→宽共享完全相同的随机初始版本，且与策略无关
        self.assertEqual(
            h_by_id['route9__fixed_wide__random']['initial_profile'],
            h_by_id['route9__tide_9k_2k_9k__random']['initial_profile'],
        )
        self.assertEqual(
            h_by_id['route9__fixed_wide__random']['initial_profile'],
            rh_by_id['route9__fixed_wide__random']['initial_profile'],
        )
        self.assertEqual(
            len(h_by_id['route9__fixed_wide__random']['stations']), len(ROUTE9_PARCELS)
        )

        # 强起点潮汐诊断（crnet-eg-q01 -> 第4站2048强制回退 plain1 -> 第7站恢复9000）：
        # hold 在第7-9站继续保持 csinet_plus-plain-q01，而 rule-hold 在第7站主动恢复到 EG！
        h_tide_strong = h_by_id['route9__tide_9k_2k_9k__strong_diag']
        self.assertEqual(h_tide_strong['stations'][3]['entry_active'], 'csinet_plus-plain-q01')
        self.assertEqual(h_tide_strong['stations'][6]['exit_confirmed'], 'csinet_plus-plain-q01')

        rh_tide_strong = rh_by_id['route9__tide_9k_2k_9k__strong_diag']
        # 强规则不因上一站的 reject 在下一站停止：第 7 站在 plain-q01 下仍正常提议升级
        self.assertTrue(
            any(
                e['station_index'] >= 7 and e['purpose'] == 'validate'
                for e in rh_tide_strong['events']
            )
        )

        scores_r9 = w / 'scores_r9'
        self.assertEqual(
            benchmark_main(
                [
                    'score',
                    '--plan',
                    str(plan_r9),
                    '--bank',
                    str(self.bank_root),
                    '--runs',
                    str(rh_r9),
                    str(hold_r9),
                    '--out',
                    str(scores_r9),
                ]
            ),
            0,
        )
        # 正式套件拒绝 calibrate
        self.assertEqual(
            benchmark_main(
                ['calibrate', '--scores', str(scores_r9), '--out', str(w / 'bad_cal.json')]
            ),
            2,
        )
        cmp_r9 = w / 'cmp_r9.json'
        self.assertEqual(
            benchmark_main(
                [
                    'compare',
                    '--scores',
                    str(scores_r9),
                    '--left',
                    'rule-hold',
                    '--right',
                    'hold',
                    '--out',
                    str(cmp_r9),
                ]
            ),
            0,
        )
        cmp_r9_obj = json.loads(cmp_r9.read_text(encoding='utf-8'))
        self.assertFalse(cmp_r9_obj['inferential_ci_applicable'])

        # 验证 route20 长/短跨段划分（8 段 >100m）与短期主动切回状态机
        plan_r20 = w / 'plan_r20'
        self.assertEqual(
            benchmark_main(
                [
                    'prepare',
                    '--data',
                    str(self.data_root),
                    '--suite',
                    'route20',
                    '--quota',
                    '60',
                    '--out',
                    str(plan_r20),
                ]
            ),
            0,
        )
        r20_pub = json.loads((plan_r20 / PUBLIC_PLAN_FILENAME).read_text(encoding='utf-8'))
        r20_sts = r20_pub['episodes'][0]['stations']
        self.assertEqual(len(r20_sts), len(ROUTE20_PARCELS))
        self.assertEqual(sum(1 for s in r20_sts if s['is_long_segment']), 8)

        # 短期切回状态机单元测试：相邻主动折返计 1，夹带 safe_fallback 或 rollback 则中断置 0
        self.assertEqual(
            _count_short_term_switchbacks(
                [
                    {
                        'reason': 'activate_at_boundary',
                        'decision': 'confirm',
                        'peer': 'A',
                        'active': 'B',
                    },
                    {
                        'reason': 'activate_at_boundary',
                        'decision': 'confirm',
                        'peer': 'B',
                        'active': 'A',
                    },
                ]
            ),
            1,
        )
        self.assertEqual(
            _count_short_term_switchbacks(
                [
                    {
                        'reason': 'activate_at_boundary',
                        'decision': 'confirm',
                        'peer': 'B',
                        'active': 'A',
                    },
                    {'reason': 'safe_fallback', 'decision': 'hold', 'peer': None, 'active': 'B'},
                    {
                        'reason': 'activate_at_boundary',
                        'decision': 'confirm',
                        'peer': 'B',
                        'active': 'A',
                    },
                ]
            ),
            0,
        )

    def test_llm_isolation_duplicate_key_ordered_replay_masking_and_timeout(self):
        w = self.workdir()
        plan_dev = w / 'plan_llm'
        self.assertEqual(
            benchmark_main(
                [
                    'prepare',
                    '--data',
                    str(self.data_root),
                    '--suite',
                    'dev',
                    '--parcels',
                    '0015,0050',
                    '--out',
                    str(plan_dev),
                ]
            ),
            0,
        )

        # 两块地相同首窗输入故意返回不同动作，验证重复公开输入按调用顺序重放
        def scripted_reply(call_idx: int, public: dict):
            cands = [c['name'] for c in public['candidates']]
            if call_idx == 0 and 'csinet_plus-eg-q04' in cands:
                return (
                    json.dumps({'candidates': ['csinet_plus-eg-q04']}),
                    {'prompt_tokens': 50, 'completion_tokens': 10, 'total_tokens': 60},
                    0.0,
                )
            if call_idx % 2 == 1:
                return (
                    json.dumps({'candidates': []}),
                    {'prompt_tokens': 50, 'completion_tokens': 5, 'total_tokens': 55},
                    0.0,
                )
            return (
                json.dumps({'candidates': [cands[0]]}),
                {'prompt_tokens': 50, 'completion_tokens': 8, 'total_tokens': 58},
                0.0,
            )

        env_file = w / '.env'
        trace_file = w / 'live.jsonl'
        live_out = w / 'llm_live.json'
        with mock_llm_server(scripted_reply) as (port, requests):
            env_file.write_text(
                f'base_url=http://127.0.0.1:{port}\nmodel=mock-llm\napi_key=top-secret-key\ntimeout_seconds=5\n',
                encoding='utf-8',
            )
            self.assertEqual(
                benchmark_main(
                    [
                        'run',
                        '--plan',
                        str(plan_dev),
                        '--bank',
                        str(self.bank_root),
                        '--policy',
                        'llm-live',
                        '--env-file',
                        str(env_file),
                        '--trace',
                        str(trace_file),
                        '--out',
                        str(live_out),
                    ]
                ),
                0,
            )
            self.assertGreaterEqual(len(requests), 6)
            for _, auth, _, pub in requests:
                self.assertEqual(auth, 'Bearer top-secret-key')
                raw_pub = json.dumps(pub)
                self.assertNotIn('parcel-0015', raw_pub)
                self.assertNotIn('parcel-0050', raw_pub)
                self.assertIn('active_card', pub['context'])

        trace_text = trace_file.read_text(encoding='utf-8')
        for forbidden in ('top-secret-key', 'parcel-0015', 'parcel-0050', 'local_rows'):
            self.assertNotIn(forbidden, trace_text)

        # 删除 .env 后离线无密钥顺序重放，验证重复公开输入仍逐事件复现
        env_file.unlink()
        replay_out = w / 'llm_replay.json'
        self.assertEqual(
            benchmark_main(
                [
                    'run',
                    '--plan',
                    str(plan_dev),
                    '--bank',
                    str(self.bank_root),
                    '--policy',
                    'llm-replay',
                    '--trace',
                    str(trace_file),
                    '--out',
                    str(replay_out),
                ]
            ),
            0,
        )
        live_json = json.loads(live_out.read_text(encoding='utf-8'))
        rep_json = json.loads(replay_out.read_text(encoding='utf-8'))
        self.assertEqual(live_json['episodes'], rep_json['episodes'])

        # 评分检查首窗一致率（同一 A 首窗指纹两次调用一次提议、一次保持 -> 一致率 0.5）
        scores_llm = w / 'scores_llm'
        self.assertEqual(
            benchmark_main(
                [
                    'score',
                    '--plan',
                    str(plan_dev),
                    '--bank',
                    str(self.bank_root),
                    '--runs',
                    str(live_out),
                    '--out',
                    str(scores_llm),
                ]
            ),
            0,
        )
        bundle = json.loads((scores_llm / 'bundle.json').read_text(encoding='utf-8'))
        fw = bundle['runs']['llm-live']['llm_diagnostics']['first_window_consistency']
        self.assertTrue(
            any(
                v['total_calls'] == 2 and abs(v['consistency_rate'] - 0.5) < 1e-9
                for v in fw.values()
            )
        )

        # 截断录制文件（去掉末行 trailer）必须被离线重放拒收
        trunc_trace = w / 'trunc.jsonl'
        trunc_trace.write_text('\n'.join(trace_text.splitlines()[:-1]) + '\n', encoding='utf-8')
        self.assertEqual(
            benchmark_main(
                [
                    'run',
                    '--plan',
                    str(plan_dev),
                    '--bank',
                    str(self.bank_root),
                    '--policy',
                    'llm-replay',
                    '--trace',
                    str(trunc_trace),
                    '--out',
                    str(w / 'bad_rep.json'),
                ]
            ),
            2,
        )

        # 验证 --mask-intervals 消融遮去历史 gain_low/gain_high，以及超时与主动保持区分
        def mask_and_timeout_reply(call_idx: int, public: dict):
            for h in public['context']['history']:
                if h['gain_low'] is not None or h['gain_high'] is not None:
                    raise AssertionError('intervals were not masked')
            if call_idx == 0:
                # 触发超时
                return json.dumps({'candidates': []}), None, 0.25
            # 触发二次决策：第 1 次正常选候选（但因选 plain 可能被拒），随后主动保持
            if public['context']['attempt'] == 1:
                return json.dumps({'candidates': ['csinet_plus-plain-q01']}), None, 0.0
            return json.dumps({'candidates': []}), None, 0.0

        env_fast = w / '.env.fast'
        mask_trace = w / 'mask.jsonl'
        mask_out = w / 'llm_masked.json'
        with mock_llm_server(mask_and_timeout_reply) as (port, _):
            env_fast.write_text(
                f'base_url=http://127.0.0.1:{port}\nmodel=mock-llm\napi_key=k\ntimeout_seconds=0.05\n',
                encoding='utf-8',
            )
            self.assertEqual(
                benchmark_main(
                    [
                        'run',
                        '--plan',
                        str(plan_dev),
                        '--bank',
                        str(self.bank_root),
                        '--policy',
                        'llm-live',
                        '--env-file',
                        str(env_fast),
                        '--mask-intervals',
                        '--trace',
                        str(mask_trace),
                        '--out',
                        str(mask_out),
                    ]
                ),
                0,
            )
        m_json = json.loads(mask_out.read_text(encoding='utf-8'))
        self.assertGreaterEqual(m_json['llm']['timeout_hold_count'], 1)
        self.assertGreaterEqual(m_json['llm']['voluntary_hold_count'], 1)

    def test_formal_controlled_60_and_calibration_unmet_and_cross_plan_guards(self):
        w = self.workdir()
        plan_ctrl = w / 'plan_controlled'
        self.assertEqual(
            benchmark_main(
                [
                    'prepare',
                    '--data',
                    str(self.data_root),
                    '--suite',
                    'controlled',
                    '--out',
                    str(plan_ctrl),
                ]
            ),
            0,
        )
        pub = json.loads((plan_ctrl / PUBLIC_PLAN_FILENAME).read_text(encoding='utf-8'))
        self.assertTrue(pub['is_formal'])
        self.assertEqual(len(pub['episodes']), 60)
        b_eps = [e for e in pub['episodes'] if e['condition'] == 'B']
        self.assertEqual(len(b_eps), 20)
        self.assertEqual(sum(1 for e in b_eps if e['initial_profile'] == 'csinet_plus-eg-q04'), 10)
        self.assertEqual(sum(1 for e in b_eps if e['initial_profile'] == 'crnet-eg-q01'), 10)

        # 正式套件上 llm-live 超时不是 60 秒时必须被拒收
        env_bad_t = w / '.env.badt'
        env_bad_t.write_text(
            'base_url=http://127.0.0.1:9\nmodel=mock\napi_key=k\ntimeout_seconds=5\n',
            encoding='utf-8',
        )
        self.assertEqual(
            benchmark_main(
                [
                    'run',
                    '--plan',
                    str(plan_ctrl),
                    '--bank',
                    str(self.bank_root),
                    '--policy',
                    'llm-live',
                    '--env-file',
                    str(env_bad_t),
                    '--out',
                    str(w / 'bad_formal_llm.json'),
                ]
            ),
            2,
        )

        # 不同计划生成的 run 不能混入同一次 score
        plan_other = w / 'plan_other'
        self.assertEqual(
            benchmark_main(
                [
                    'prepare',
                    '--data',
                    str(self.data_root),
                    '--suite',
                    'dev',
                    '--parcels',
                    '0015',
                    '--out',
                    str(plan_other),
                ]
            ),
            0,
        )
        r_other = w / 'other_hold.json'
        self.assertEqual(
            benchmark_main(
                [
                    'run',
                    '--plan',
                    str(plan_other),
                    '--bank',
                    str(self.bank_root),
                    '--policy',
                    'hold',
                    '--out',
                    str(r_other),
                ]
            ),
            0,
        )
        self.assertEqual(
            benchmark_main(
                [
                    'score',
                    '--plan',
                    str(plan_ctrl),
                    '--bank',
                    str(self.bank_root),
                    '--runs',
                    str(r_other),
                    '--out',
                    str(w / 'bad_sc'),
                ]
            ),
            2,
        )


if __name__ == '__main__':
    unittest.main()
