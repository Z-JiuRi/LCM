"""本地合成 CSI 流程与反馈边界回归。"""

import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import numpy as np
import torch

from src.UniversalNet.dataloader.manifest import load_manifest
from src.UniversalNet.models.eg import ClusterAlignment, angle_delay, frequency_response
from src.UniversalNet.models.feedback import FeedbackConfig, FeedbackModel


MAIN = Path(__file__).resolve().parents[1] / "main.py"


class FeedbackTest(unittest.TestCase):
    def test_eg_single_path_and_restore(self):
        nt, nc = 32, 64
        angle_bin, delay_bin = 9, 15
        antennas = torch.arange(nt)[:, None]
        frequencies = torch.arange(nc) - nc // 2
        phase = (angle_bin * antennas / (2 * nt) - delay_bin * frequencies / (2 * nc)) * (2 * math.pi)
        channel = torch.polar(torch.ones_like(phase), phase + math.pi / 2)[None]
        alignment = ClusterAlignment(nt, nc, 8, .99, 2, 2, 2)
        clusters = alignment.decompose(channel)
        self.assertEqual(clusters.counts.tolist(), [1])
        self.assertEqual(clusters.peaks.tolist(), [angle_bin * 2 * nc + delay_bin])
        self.assertEqual(clusters.phases.tolist(), [1])
        self.assertEqual(clusters.channels.abs().flatten(1).argmax().item(), 0)
        restored = alignment.restore(clusters.channels, clusters.counts, clusters.peaks, clusters.phases)
        torch.testing.assert_close(restored, channel, atol=2e-6, rtol=2e-6)
        torch.testing.assert_close(frequency_response(angle_delay(channel)), channel, atol=2e-6, rtol=2e-6)

    def test_quantizers_and_rank_bounds(self):
        for bits in range(1, 9):
            with self.subTest(bits=bits):
                config = FeedbackConfig("crnet", "plain", bits, 7, 4, 4, 8, 32, 4, .99, 2, 2, 2)
                model = FeedbackModel(config)
                code = model._symbols(torch.tensor([-1., -.2, .2, 1.]))
                self.assertEqual(code.dtype, torch.uint8)
                self.assertEqual(code[0], 0)
                self.assertEqual(code[-1], (1 << bits) - 1)
                self.assertGreater(code[2], code[1])
                self.assertEqual(model._dequantize(code)[[0, -1]].tolist(), [-1., 1.])
        alignment = ClusterAlignment(4, 8, 1, .99, 2, 2, 2)
        eigenvalues = torch.tensor([[1., 1., 1., 1.], [7., 6., .001, .001]])
        counts, fallback, capped = alignment._counts(eigenvalues)
        self.assertEqual(counts.tolist(), [1, 1])
        self.assertEqual(fallback.item(), 1)
        self.assertEqual(capped.item(), 1)

    @staticmethod
    def make_data(root):
        rng = np.random.default_rng(7)
        lines = ["# 每个分片额外包含一个无效占位"]
        tensors, next_ue = {}, 0
        entries = (("train", "train-a"), ("train", "train,b"), ("val", "val"), ("test", "test"))
        for split, name in entries:
            folder = root / "parcels" / name
            folder.mkdir(parents=True)
            values = np.zeros((3, 2, 32, 64), dtype=np.float32)
            for index, rank in ((0, 1), (2, 2)):
                spatial = rng.normal(size=(32, rank)) + 1j * rng.normal(size=(32, rank))
                frequency = rng.normal(size=(rank, 64)) + 1j * rng.normal(size=(rank, 64))
                h = spatial @ frequency
                h /= np.sqrt(np.mean(np.abs(h)**2))
                values[index] = np.stack((h.real, h.imag))
            np.save(folder / "csi.npy", values)
            np.savez(folder / "ue.npz", feedback_usable=np.array([True, False, True]),
                     ue_indices=np.arange(next_ue, next_ue + 3))
            next_ue += 3
            lines.append(f"{split},{(folder / 'csi.npy').relative_to(root)}")
            tensors.setdefault(split, []).append(values[[0, 2]])
        manifest = root / "split.txt"
        manifest.write_text("\n".join(lines), encoding="utf-8-sig")
        np.savez(root / "association.npz", frequencies_hz=(np.arange(64) - 32) * 312_500.)
        return manifest, tensors

    def test_manifest_rejects_copy_of_same_ue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest, _ = self.make_data(root)
            shutil.copytree(root / "parcels/train-a", root / "parcels/copy")
            with manifest.open("a", encoding="utf-8") as out:
                out.write("\nval,parcels/copy/csi.npy\n")
            with self.assertRaisesRegex(ValueError, "duplicate UE"):
                load_manifest(manifest, ("train", "val"), 32, 64, 2, 0, False)

    def test_cli_train_and_evaluate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest, tensors = self.make_data(root)
            base = [
                sys.executable, str(MAIN), "--cpu", "--torch_num_threads", "1", "--epochs", "1",
                "--batch_size", "2", "--scheduler", "const", "--output_root", str(root / "runs"),
            ]

            def run(name, options):
                result = subprocess.run(base + ["--exp_name", name, *options],
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return root / "runs" / name

            data_args = ["--data_manifest", str(manifest)]
            for arch in ("csinet_plus", "crnet", "transnet"):
                for mode in ("plain", "eg"):
                    for bits in (0, 4):
                        with self.subTest(architecture=arch, mode=mode, bits=bits):
                            name = f"{arch}-{mode}-{bits}"
                            train = run(name, data_args + [
                                "--architecture", arch, "--mode", mode, "--quant_bits", str(bits),
                                "--code_dim", "7", "--dim_feedforward", "64",
                            ])
                            checkpoint = train / "checkpoints/best_nmse.pth"
                            state = torch.load(checkpoint, weights_only=True, map_location="cpu")
                            self.assertEqual(state["data_counts"]["train"]["usable_rows"], 4)
                            self.assertEqual(state["data_counts"]["val"]["usable_rows"], 2)
                            self.assertNotIn("test", state["data_counts"])
                            self.assertEqual(state["feedback_config"]["code_dim"], 7)
                            self.assertEqual(state["frequency_grid_hz"][32], 0.)
                            evaluated = run(name + "-eval", data_args + [
                                "--evaluate", "--pretrained", str(checkpoint),
                            ])
                            metrics = json.loads((evaluated / "metrics.json").read_text())
                            self.assertEqual(metrics["split"], "test")
                            self.assertEqual(metrics["samples"], 2)
                            self.assertTrue(math.isfinite(metrics["nmse_db"]))
                            if not bits:
                                self.assertIsNone(metrics["feedback_bits"])
                            elif mode == "plain":
                                self.assertEqual(metrics["feedback_bits"]["mean"], 28)
                            else:
                                hist = metrics["cluster_histogram"]
                                payloads = [3 + int(r) * (28 + 15) for r in hist]
                                self.assertEqual(metrics["feedback_bits"]["max"], max(payloads))
                                self.assertEqual(sum(hist.values()), 2)

            bad = subprocess.run(base + ["--exp_name", "bad", *data_args, "--evaluate",
                                         "--pretrained", str(checkpoint), "--quant_bits", "6"],
                                 capture_output=True, text=True, timeout=60)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("incompatible checkpoint options: quant_bits", bad.stderr)
            legacy_args = []
            for split, shards in tensors.items():
                path = root / f"{split}.pt"
                torch.save(torch.from_numpy(np.concatenate(shards)), path)
                legacy_args.extend([f"--{split}_path", str(path)])
            legacy = run("legacy", legacy_args + ["--nc", "64", "--dim_feedforward", "64", "--cr", "32"])
            legacy_metrics = json.loads((legacy / "metrics.json").read_text())
            self.assertEqual(set(legacy_metrics), {"mse", "nmse_db", "samples"})


if __name__ == "__main__":
    unittest.main()
