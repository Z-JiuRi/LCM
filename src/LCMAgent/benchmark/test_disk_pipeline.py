"""双方互审共用的磁盘模型库、空间压力和逐 bit 账本回归。数值均来自合成 CSI。"""

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

import numpy as np
import torch

from src.UniversalNet.models.feedback import FeedbackConfig, FeedbackModel

from ..agent.integration import run_benchmark, run_scenario, settings
from ..bank.registry import Bank
from .analysis import compare
from .artifacts import read_json, write_json
from .plan import prepare
from .runner import run
from .scoring import score

FREQ_GRID_HZ = ((np.arange(64, dtype=np.float64) - 32) * 312500.0).tolist()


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


class DiskPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.root = Path(cls._tmp.name)
        data = cls.root / "data"
        data.mkdir()
        np.savez(data / "association.npz", frequencies_hz=FREQ_GRID_HZ)
        for index, (code, nx, ny, points) in enumerate(
            [
                ("0015", 5, 4, 5),
                ("0050", 5, 4, 5),
                ("0008", 5, 4, 5),
                ("0017", 13, 1, 4),
                ("0024", 5, 2, 4),
                ("0043", 2, 1, 5),
            ]
        ):
            _write_synthetic_parcel(
                data, code, nx_blocks=nx, ny_blocks=ny, pts_per_block=points, base_uid=1000 * index
            )
        sample = np.load(data / "parcels/parcel-0015/csi.npy", mmap_mode="r")[:8]
        torch.set_num_threads(1)
        cls.bank = Bank.discover(_create_synthetic_bank(cls.root / "bank", sample.copy()))

    def test_agent_disk_radio_resume_and_score(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = root / "plan"
            prepare(self.root / "data", "stress", plan)
            trace = root / "agent.trace"
            state = root / "state"
            opts = dict(label="agent", env=None, mask=False, threshold=None, memory=None,
                        options=settings(1024))
            live = run_benchmark(plan, self.bank, "rule-agent", root / "online",
                                 trace=trace, state=state, resume=False, **opts)
            resumed = run_benchmark(plan, self.bank, "rule-agent", root / "resumed",
                                    trace=trace, state=state, resume=True, **opts)
            replay = run_benchmark(plan, self.bank, "llm-agent-replay", root / "replay",
                                   trace=trace, state=None, resume=False, **opts)
            self.assertEqual(live["cases"], resumed["cases"])
            self.assertEqual(live["cases"], replay["cases"])
            events = [event for case in live["cases"] for station in case["stations"]
                      for event in station["events"]]
            self.assertTrue(any(event["monitor_pilot_symbols"] for event in events))
            self.assertTrue(any(event["stale_reports_dropped"] for event in events))
            self.assertTrue(any(event["shadow_bits"] for event in events))
            run(plan, self.bank, "hold", root / "legacy")
            scores = score(plan, self.bank, [root / "online", root / "legacy"], root / "scores")
            agent = scores["runs"]["agent"]
            self.assertTrue(any(row["monitor_pilot_symbols"] for row in agent["by_condition"].values()))
            compare(root / "scores", "agent", "hold", root / "compare")
            broken = deepcopy(live)
            broken["cases"][0]["stations"][0]["events"][0]["monitor_pilot_symbols"] += 1
            write_json(root / "tampered", broken)
            with self.assertRaisesRegex(ValueError, "不同"):
                score(plan, self.bank, [root / "tampered"], root / "bad")

    def test_agent_generic_scenario(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scenario = dict(
                fallback="csinet_plus-plain-q01",
                rules=dict(probe_windows=0),
                segments=[dict(csi="parcels/parcel-0015/csi.npy", windows=2,
                               cap_bits=2048, pair_cap_bits=2048)],
            )
            opts = dict(env=None, trace=root / "trace", state=None, resume=False, memory=None,
                        options=settings(512))
            live = run_scenario(self.bank, self.root / "data", scenario, "rule-agent", **opts)
            replay = run_scenario(self.bank, self.root / "data", scenario, "llm-agent-replay", **opts)
            self.assertEqual(live["events"], replay["events"])
            self.assertEqual(live["events"][0]["policy_action"], "request_monitor")
            self.assertEqual(live["events"][1]["trigger"], "monitor_ready")

    def test_stress_from_disk_and_validated_accounting(self):
        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            p = r / "plan"
            plan = prepare(self.root / "data", "stress", p)
            self.assertIn("parcel-0022", plan["skipped"])
            self.assertEqual(
                [len(plan["parcels"][f"parcel-{k}"]["windows"]) for k in ("0017", "0024", "0043")],
                [3, 2, 1],
            )
            outputs = []
            for name in ("hold", "rule-hold"):
                outputs.append(r / name)
                run(p, self.bank, name, r / name)
            scores = score(p, self.bank, outputs, r / "scores")
            summary = compare(r / "scores", "rule-hold", "hold", r / "cmp")
            self.assertEqual(summary["intervals"], {})
            cases = {c["id"]: c for c in scores["runs"]["rule-hold"]["cases"]}
            self.assertEqual(cases["small-43"]["stations"][0]["D"]["n"], 0)
            self.assertEqual(cases["small-43"]["stations"][0]["service_reports"], 10)
            self.assertEqual(cases["late"]["stations"][0]["stale_reports_dropped"], 16)
            true = read_json(r / "rule-hold")
            ackcase = next(c for c in true["cases"] if c["id"] == "ack")
            self.assertTrue(
                any(e["reason"] == "ack_missing_or_stale" for e in ackcase["stations"][0]["events"])
            )
            for label in ("shadow", "ack"):
                broken = deepcopy(true)
                events = [e for c in broken["cases"] for st in c["stations"] for e in st["events"]]
                if label == "shadow":
                    next(e for e in events if e["shadow_bits"] > 0)["shadow_bits"] -= 1
                else:
                    next(e for e in events if e["ack"])["ack"]["number"] += 1
                write_json(r / label, broken)
                with self.assertRaises(ValueError):
                    score(p, self.bank, [r / label], r / (label + "-score"))
                self.assertFalse((r / (label + "-score")).exists())
