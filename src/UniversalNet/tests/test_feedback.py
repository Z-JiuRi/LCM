"""本地合成 CSI 流程与反馈边界回归。"""

import json
import math
import os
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

    def test_manifest_validates_headers_but_skips_masked_shards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest, _ = self.make_data(root)
            masked = root / "parcels/masked"
            masked.mkdir()
            np.save(masked / "csi.npy", np.zeros((1, 2, 32, 64), dtype=np.float32))
            np.savez(masked / "ue.npz", ue_indices=np.array([55]), feedback_usable=np.array([False]))
            with manifest.open("a", encoding="utf-8") as out:
                out.write("\ntrain,parcels/masked/csi.npy\n")
            _, _, counts, _ = load_manifest(manifest, ("train", "val"), 32, 64, 2, 0, False)
            self.assertEqual(counts["train"], {"shards": 3, "rows": 7, "usable_rows": 4})
            np.save(root / "parcels/test/csi.npy", np.zeros((3, 2, 32, 32), dtype=np.float32))
            with self.assertRaisesRegex(ValueError, r"parcels/test/csi\.npy must be float32"):
                load_manifest(manifest, ("train", "val"), 32, 64, 2, 0, False)

    def test_manifest_rejects_duplicate_from_batch_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = root / "city"
            self.make_data(original)
            (original / "report.json").write_text('{"batch":"synthetic"}')
            backup = root / "city.bak"
            shutil.copytree(original, backup)
            manifest = root / "mix.txt"
            manifest.write_text("train,city/parcels/train-a/csi.npy\nval,city.bak/parcels/train-a/csi.npy\n")
            with self.assertRaisesRegex(ValueError, "duplicate UE"):
                load_manifest(manifest, ("train", "val"), 32, 64, 2, 0, False)

    def test_nonfinite_latents_do_not_become_integer_symbols(self):
        config = FeedbackConfig("crnet", "plain", 4, 7, 4, 8, 8, 32, 4, .99, 2, 2, 2)
        model = FeedbackModel(config).eval()
        with torch.no_grad():
            model.codec.encoder.fc.weight[0, 0] = float("nan")
            with self.assertRaisesRegex(FloatingPointError, "before quantization"):
                model.encode_feedback(torch.rand(2, 2, 4, 8))

    def test_backbone_variant_is_part_of_checkpoint_identity(self):
        config = FeedbackConfig("csinet_plus", "plain", 4, 7, 4, 8, 8, 32, 4, .99, 2, 2, 2)
        spec = config.as_spec()
        self.assertEqual(FeedbackConfig.from_spec(spec), config)
        spec["backbone_variant"] = "different_output_activation"
        with self.assertRaisesRegex(ValueError, "backbone variant"):
            FeedbackConfig.from_spec(spec)

    def test_all_profiles_backpropagate_and_report(self):
        self.addCleanup(torch.set_num_threads, torch.get_num_threads())
        torch.set_num_threads(1)
        generator = torch.Generator().manual_seed(141)
        inputs = []
        for rank in (1, 2):
            spatial = torch.randn(32, rank, dtype=torch.complex64, generator=generator)
            frequency = torch.randn(rank, 64, dtype=torch.complex64, generator=generator)
            h = spatial @ frequency
            h /= h.abs().square().mean().sqrt()
            inputs.append(torch.stack((h.real, h.imag)))
        batch = torch.stack(inputs)
        torch.manual_seed(71)
        for arch in ("csinet_plus", "crnet", "transnet"):
            for mode in ("plain", "eg"):
                for bits in range(9):
                    with self.subTest(architecture=arch, mode=mode, bits=bits):
                        cfg = FeedbackConfig(arch, mode, bits, 13, 32, 64, 64, 32, 8, .99, 2, 2, 2)
                        model = FeedbackModel(cfg)
                        loss, _ = model.training_loss(batch)
                        loss.backward()
                        grad = model.codec.encoder.fc.weight.grad
                        self.assertTrue(torch.isfinite(grad).all() and torch.count_nonzero(grad))
                        model.eval()
                        with torch.no_grad():
                            reconstructed, stats = model.evaluate_batch(batch)
                        self.assertTrue(torch.isfinite(reconstructed).all())
                        self.assertEqual(reconstructed.shape, batch.shape)
                        if bits and mode == "eg":
                            self.assertTrue((stats["bits"] == 3 + stats["clusters"] * (13 * bits + 15)).all())

    def test_launchers_accept_a_single_manifest_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest, _ = self.make_data(Path(tmp) / "data")
            env = {
                "PATH": os.environ["PATH"], "PYTHON": sys.executable, "output_root": tmp,
                "exp_name": "fixture",
                "cpu": "1", "epochs": "1", "batch_size": "2", "scheduler": "const",
                "code_dim": "64", "dim_feedforward": "64", "torch_num_threads": "1",
            }
            for script in ("train.sh", "test.sh"):
                command = ["bash", str(MAIN.parent / "scripts" / script), str(manifest)]
                result = subprocess.run(command, cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            train = json.loads((Path(tmp) / "fixture/args.json").read_text())
            self.assertEqual([len(train["data_paths"][split]) for split in ("train", "val", "test")],
                             [2, 1, 1])
            test = json.loads((Path(tmp) / "fixture-test/metrics.json").read_text())
            self.assertEqual((test["split"], test["samples"]), ("test", 2))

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
                            if mode == "eg":
                                self.assertGreaterEqual(metrics["eg_metadata_bits"]["mean"], 18)
                            if (arch, mode, bits) == ("csinet_plus", "eg", 4):
                                replay = root / "replay.txt"
                                replay.write_text("test,parcels/val/csi.npy\n")
                                check = run("replay-val", ["--data_manifest", str(replay), "--evaluate",
                                                           "--pretrained", str(checkpoint)])
                                loaded = json.loads((check / "metrics.json").read_text())
                                validation = json.loads((train / "metrics.json").read_text())
                                self.assertAlmostEqual(loaded["nmse_db"], validation["nmse_db"], places=7)

            bad = subprocess.run(base + ["--exp_name", "bad", *data_args, "--evaluate",
                                         "--pretrained", str(checkpoint), "--quant_bits", "6"],
                                 capture_output=True, text=True, timeout=60)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("incompatible checkpoint options: quant_bits", bad.stderr)
            tensor_manifest = root / "tensors.txt"
            tensor_lines = []
            for split, shards in tensors.items():
                path = root / f"{split}.pt"
                torch.save(torch.from_numpy(np.concatenate(shards)), path)
                tensor_lines.append(f"{split},{path.name}")
            tensor_manifest.write_text("\n".join(tensor_lines))
            legacy = run("legacy", [str(tensor_manifest), "--dim_feedforward", "64", "--cr", "32"])
            legacy_metrics = json.loads((legacy / "metrics.json").read_text())
            self.assertEqual(set(legacy_metrics), {"mse", "nmse_db", "samples", "split"})
            self.assertEqual(legacy_metrics["split"], "test")
            args_path = legacy / "args.json"
            legacy_args = json.loads(args_path.read_text())
            self.assertEqual(legacy_args["nc"], 64)
            legacy_args.pop("model_config")
            args_path.write_text(json.dumps(legacy_args))
            old_weights = legacy / "checkpoints/legacy.pth"
            old_checkpoint = torch.load(legacy / "checkpoints/best_nmse.pth", weights_only=True)
            old_checkpoint.pop("model_config")
            torch.save(old_checkpoint, old_weights)
            legacy_eval = run("old-tensor-checkpoint", [
                str(tensor_manifest), "--evaluate", "--pretrained", str(old_weights),
            ])
            self.assertEqual(json.loads((legacy_eval / "metrics.json").read_text()), legacy_metrics)
            for architecture in ("csinet_plus", "crnet"):
                with self.subTest(legacy_architecture=architecture):
                    options = [str(tensor_manifest),
                        "--encoder", architecture, "--decoder", architecture, "--nc", "64", "--cr", "32",
                    ]
                    trained = run(f"legacy-{architecture}", options)
                    checkpoint = trained / "checkpoints/best_nmse.pth"
                    evaluated = run(f"legacy-{architecture}-eval", [str(tensor_manifest),
                        "--evaluate", "--pretrained", str(checkpoint),
                    ])
                    self.assertEqual(
                        json.loads((trained / "metrics.json").read_text()),
                        json.loads((evaluated / "metrics.json").read_text()),
                    )


if __name__ == "__main__":
    unittest.main()
