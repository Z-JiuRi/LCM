"""合成验证经过真实模型的 UE encode_feedback / BS decode_feedback。"""

import json
import shutil
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import torch

from src.UniversalNet.models.feedback import FeedbackConfig, FeedbackModel

from ..bank.registry import max_report_bits
from ..tests.test_llm import endpoint
from .__main__ import main
from .analysis import calibrate, compare, paired_interval
from .artifacts import read_json
from .metrics import area
from .plan import EG4, FALLBACK, STRONG, WEAK, cases, far_enough, partition, prepare
from .radio import beam_metrics
from .runner import run
from .scoring import score


class Benchmark(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.manual_seed(8)
        torch.set_num_threads(1)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmp.name)
        cls.grid = ((np.arange(64) - 32) * 312500.0).tolist()
        np.savez(cls.base / "association.npz", frequencies_hz=cls.grid)
        cls.side = cls.base / "parcels" / "parcel-0015"
        cls.side.mkdir(parents=True)
        xy = np.array(
            [
                [x * 25 + i * 5, y * 25 + 2, 1.5]
                for x in range(8)
                for y in range(8)
                for i in range(4)
            ]
        )
        n = len(xy)
        np.savez(
            cls.side / "ue.npz",
            ue_indices=np.arange(n),
            feedback_usable=np.ones(n, dtype=bool),
            ue_positions_m=xy,
            tau_ref_s=np.zeros(n),
        )
        np.save(
            cls.side / "csi.npy",
            np.random.default_rng(42).normal(size=(n, 2, 32, 64)).astype(np.float32),
        )
        profiles = {}
        models = {}
        for name, q, mode, prior in [
            (FALLBACK, 1, "plain", -6.9),
            (WEAK, 5, "plain", -6.4),
            (STRONG, 1, "eg", -15.0),
            (EG4, 4, "eg", -18.0),
        ]:
            arch = name.split("-")[0]
            cfg = FeedbackConfig(arch, mode, q, 8, 32, 64, 64, 256, 2, 0.9, 1, 1, 2)
            profiles[name] = SimpleNamespace(
                name=name,
                identity=name + "-v1",
                config=cfg,
                val_nmse_db=prior,
                val_source="shared",
                max_bits=max_report_bits(cfg),
            )
            model = FeedbackModel(cfg).eval()
            model.profile_name = name
            model.profile_identity = profiles[name].identity
            models[name] = model
        cls.bank = SimpleNamespace(
            profiles=profiles, frequency_grid_hz=cls.grid, load=models.__getitem__
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_pipeline(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            p = root / "plan"
            with patch("src.LCMAgent.benchmark.__main__.Bank.discover", return_value=self.bank):
                self.assertEqual(
                    main(
                        [
                            "prepare",
                            "--data",
                            str(self.base),
                            "--suite",
                            "dev",
                            "--parcels",
                            "0015",
                            "--out",
                            str(p),
                        ]
                    ),
                    0,
                )
                held = p / "private.json"
                hidden = p / "hidden"
                held.rename(hidden)
                files = []
                for method in ("hold", "one-eg", "rule", "rule-adaptive", "rule-hold"):
                    f = root / method
                    files.append(f)
                    self.assertEqual(
                        main(
                            [
                                "run",
                                "--plan",
                                str(p),
                                "--bank",
                                "-",
                                "--policy",
                                method,
                                "--out",
                                str(f),
                            ]
                        ),
                        0,
                    )
                hidden.rename(held)
                self.assertEqual(
                    main(
                        [
                            "score",
                            "--bank",
                            "-",
                            "--plan",
                            str(p),
                            "--runs",
                            *map(str, files),
                            "--out",
                            str(root / "results"),
                        ]
                    ),
                    0,
                )
            comparison = compare(root / "results", "rule-hold", "hold", root / "contrast")
            self.assertEqual(comparison["intervals"]["ABC"]["clusters"], 1)
            rows = read_json(root / "results" / "scores.json")["runs"]["hold"]["cases"]
            self.assertTrue(all(c["stations"][0]["D"]["gain_pct"] == 0 for c in rows))
            self.assertTrue(all(t["stations"][0]["shadow_bits"] == 0 for t in rows))
            self.assertTrue((root / "results" / "positions.jsonl").stat().st_size > 0)
            with self.assertRaises(FileExistsError):
                compare(root / "results", "rule-hold", "hold", root / "contrast")
            files[0].write_text(files[0].read_text().replace('"hold"', '"bad"', 1))
            with self.assertRaises(ValueError):
                score(p, self.bank, files, root / "tampered")

    def test_record_replay_and_calibration(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            p = root / "plan"
            prepare(self.base, "dev", p, parcels=[15])
            with endpoint(lambda pub: json.dumps({"candidates": []})) as (port, requests):
                env = root / ".env"
                env.write_text(f"base_url=http://127.0.0.1:{port}\nmodel=mock\napi_key=dummy\n")
                online = run(p, self.bank, "llm-live", root / "live", env=env, trace=root / "trace")
            offline = run(p, self.bank, "llm-replay", root / "offline", trace=root / "trace")
            self.assertEqual(online["cases"], offline["cases"])
            self.assertTrue(requests)
            txt = (root / "trace").read_text()
            self.assertNotIn("dummy", txt)
            self.assertNotIn("parcel-0015", txt)
            self.assertIn("active_card", txt)
            score(p, self.bank, [root / "live", root / "offline"], root / "verified-live-replay")
            changed = deepcopy(online)
            changed["cases"][0]["calls"][0]["latency_ms"] = 987654
            from .artifacts import write_json

            write_json(root / "doctored-llm", changed)
            with self.assertRaisesRegex(ValueError, "LLM transcript"):
                score(p, self.bank, [root / "doctored-llm"], root / "bad-score")
            runs = []
            for threshold in (0, 0.5, 1.0):
                label = f"threshold-{threshold}"
                runs.append(root / label)
                run(p, self.bank, "rule-hold", root / label, threshold=threshold, label=label)
            score(p, self.bank, runs, root / "scores")
            c = calibrate(root / "scores", root / "cal")
            self.assertEqual(len(c["grid"]), 3)

    def test_llm_timeout_cannot_be_relabeled_as_voluntary_hold(self):
        from .artifacts import write_json

        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            prepare(self.base, "dev", r / "plan", parcels=[15])
            (r / ".env").write_text("base_url=http://127.0.0.1:1\nmodel=mock\napi_key=dummy\n")
            with patch(
                "src.LCMAgent.benchmark.policy.Tape._live_call",
                return_value={"status": "policy_timeout", "candidates": [], "latency_ms": 60000},
            ):
                truth = run(
                    r / "plan",
                    self.bank,
                    "llm-live",
                    r / "online",
                    env=r / ".env",
                    trace=r / "trace",
                )
            replay = run(r / "plan", self.bank, "llm-replay", r / "replay", trace=r / "trace")
            self.assertEqual(truth["cases"], replay["cases"])
            ev = truth["cases"][0]["stations"][0]["events"][0]
            self.assertEqual(ev["reason"], "policy_timeout")
            ev["reason"] = "policy_hold"
            truth["cases"][0]["calls"][0]["status"] = "hold"
            write_json(r / "wrong", truth)
            with self.assertRaisesRegex(ValueError, "LLM transcript"):
                score(r / "plan", self.bank, [r / "wrong"], r / "score")

    def test_route_inherits_or_falls_back(self):
        from .radio import Data
        from .runner import episode

        with tempfile.TemporaryDirectory() as d:
            plan = prepare(self.base, "dev", Path(d) / "plan", parcels=[15])
            data = Data(plan, self.bank)
            st = plan["cases"][0]["stations"][0]
            k = dict(
                id="route",
                initial=EG4,
                quota=3,
                condition="step",
                stations=[st, dict(st, cap=16, pair=32), st],
            )
            result = episode(self.bank, data, plan, k, "hold", 0.5, False, None)
            self.assertEqual([t["exit"] for t in result["stations"]], [EG4, FALLBACK, FALLBACK])
            self.assertTrue(
                all(t["events"][-1]["purpose"] != "validate" for t in result["stations"])
            )

    def test_semantic_audit_rejects_impossible_deploy_and_underbilling(self):
        from .artifacts import write_json

        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            prepare(self.base, "dev", r / "plan", parcels=[15])
            original = run(r / "plan", self.bank, "hold", r / "valid")
            illegal = deepcopy(original)
            station = illegal["cases"][0]["stations"][0]
            station["exit"] = station["events"][-1]["confirmed"] = EG4
            underbilled = deepcopy(original)
            underbilled["cases"][0]["stations"][0]["events"][0]["service_bits"] -= 1
            for label, log in [("unconfirmed", illegal), ("billing", underbilled)]:
                with self.subTest(label=label):
                    write_json(r / label, log)
                    with self.assertRaises(ValueError):
                        score(r / "plan", self.bank, [r / label], r / (label + "-score"))
                    self.assertFalse((r / (label + "-score")).exists())

    def test_score_rechecks_pilot_interval_and_policy_identity(self):
        from .artifacts import write_json

        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            prepare(self.base, "dev", r / "plan", parcels=[15])
            truth = run(r / "plan", self.bank, "rule-hold", r / "valid")
            mislabeled = dict(truth, threshold=1000)
            forged = deepcopy(truth)
            event = next(
                e for e in forged["cases"][0]["stations"][0]["events"] if e["purpose"] == "validate"
            )
            event["high"] += 0.25
            for label, log in [("mislabeled", mislabeled), ("forged", forged)]:
                with self.subTest(label=label):
                    write_json(r / label, log)
                    with self.assertRaisesRegex(ValueError, "deterministic policy|measured pilots"):
                        score(r / "plan", self.bank, [r / label], r / (label + "-score"))
                    self.assertFalse((r / (label + "-score")).exists())

    def test_poisoned_d_is_only_read_by_private_judge(self):
        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            data = r / "data"
            shutil.copytree(self.side, data / "parcels" / "parcel-0015")
            shutil.copyfile(self.base / "association.npz", data / "association.npz")
            prepare(data, "dev", r / "plan", parcels=[15])
            private = read_json(r / "plan" / "private.json")["rows"]["parcel-0015"]
            csi = np.load(data / "parcels/parcel-0015/csi.npy", mmap_mode="r+")
            csi[private] = np.nan
            csi.flush()
            del csi
            run(r / "plan", self.bank, "hold", r / "online")
            with self.assertRaisesRegex(ValueError, "invalid usable CSI"):
                score(r / "plan", self.bank, [r / "online"], r / "score")
            self.assertFalse((r / "score").exists())

    def test_geometry_and_suites(self):
        with np.load(self.side / "ue.npz") as z:
            a, d, c = partition(15, z["feedback_usable"], z["ue_positions_m"], 42)
            self.assertEqual(
                (a, d, c), partition(15, z["feedback_usable"], z["ue_positions_m"], 42)
            )
            sets = [set(map(tuple, np.floor(z["ue_positions_m"][g, :2] / 25))) for g in [*a, d]]
            for i, s in enumerate(sets):
                self.assertTrue(all(not s.intersection(t) for t in sets[:i]))
        from .plan import MAIN, NINE, TWENTY

        self.assertEqual(len(cases("controlled", MAIN, None)), 60)
        self.assertEqual(len(cases("route9", NINE, None)), 6)
        self.assertEqual(
            sum(s["distance"] for s in cases("route20", TWENTY, None)[0]["stations"]), 2035
        )
        self.assertEqual(
            far_enough(np.array([[24, 0], [25, 0]]), np.array([[0, 0]]), 25).tolist(), [False, True]
        )

    def test_dev_only_options_and_replay_parcels(self):
        from .runner import policy_threshold

        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            (r / "parcels").mkdir()
            shutil.copytree(self.side, r / "parcels/parcel-0002")
            shutil.copyfile(self.base / "association.npz", r / "association.npz")
            self.assertEqual(prepare(r, "dev", r / "plan", parcels=[2])["suite"], "dev")
        with self.assertRaises(ValueError):
            policy_threshold("hold", 0.5, False, "dev")
        with self.assertRaises(ValueError):
            policy_threshold("llm-replay", None, True, "route9")
        self.assertIsNone(policy_threshold("llm-replay", None, True, "dev"))

    def test_last_window_distinguishes_remaining_route_budget(self):
        from .policy import Policy
        from .runner import begin_window, start_session

        policy = Policy("rule", self.bank.profiles, None, False, None)
        session = start_session(self.bank, {"quota": 12}, WEAK, "rule", policy)
        station = {"cap": 9000, "pair": 18000, "drop_ack": None}
        event, _ = begin_window(session, 1, station, 1, last=True)
        self.assertEqual(event.reason, "station_last_window")
        self.assertIsNone(event.peer)
        self.assertEqual(session.rules.probe_windows, 12)
        self.assertEqual(session.spent_probes, 0)

    def test_formal_plans_from_metadata_only(self):
        from .plan import MAIN

        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            np.savez(r / "association.npz", frequencies_hz=self.grid)
            uid = 0
            for i, k in enumerate(MAIN):
                # 20 块取 5 块作 D：18 个地块各 60 点，其余两个各 75 点。
                per_cell = 12 if i < 18 else 15
                xy = np.array(
                    [
                        (25 * x + (j % 3) * 5 + 2.5, 25 * y + (j // 3) * 5 + 2.5, 1.5)
                        for x in range(5)
                        for y in range(4)
                        for j in range(per_cell)
                    ]
                )
                parcel = r / f"parcels/parcel-{k:04d}"
                parcel.mkdir(parents=True)
                np.savez(
                    parcel / "ue.npz",
                    ue_indices=np.arange(uid, uid + len(xy)),
                    feedback_usable=np.ones(len(xy), bool),
                    ue_positions_m=xy,
                    tau_ref_s=np.zeros(len(xy)),
                )
                uid += len(xy)
            for suite, count in (("controlled", 60), ("route9", 6), ("route20", 1)):
                plan = prepare(r, suite, r / suite)
                self.assertEqual(len(plan["cases"]), count)
                ds = read_json(r / suite / "private.json")["rows"]
                for name, split in plan["parcels"].items():
                    rows = [i for w in split["windows"] for i in w]
                    self.assertEqual(len(set(rows)), 48)
                    self.assertTrue(set(ds[name]).isdisjoint(rows))
                if suite != "route9":
                    self.assertEqual(sum(len(rows) for rows in ds.values()), 1230)

    def test_full_band_and_pairing(self):
        h = np.zeros((2, 32, 64), dtype=np.complex64)
        h[:, 0] = 1
        k = h.copy()
        k[:, :, 1::2] = 0
        k[:, 1, 1::2] = 1
        v = beam_metrics(h, k, k, np.array([1, 1]))
        np.testing.assert_allclose(v["u8"], np.log2(11), rtol=1e-6)
        np.testing.assert_allclose(v["u64"], 0.5 * np.log2(11), rtol=1e-6)
        np.testing.assert_allclose(v["error"] / v["energy"], 1)
        keep = np.ones(2, dtype=bool)
        v["u64"] = np.array([0.0, 0.97])
        mixed = area(v, {"u64": np.array([0.0, 1.0]), "u8": np.zeros(2)}, keep)
        self.assertEqual((mixed["harmed"], mixed["harmed_over_2pct"]), (1, 1))
        self.assertAlmostEqual(mixed["gain_pct"], -3.0)
        zero = area(v, {"u64": np.zeros(2), "u8": np.zeros(2)}, keep)
        self.assertIsNone(zero["gain_pct"])
        self.assertAlmostEqual(zero["gain_absolute"], 0.485)
        summary = paired_interval([[None, 1, 0, 1], [0, 1, 0, 1]], 42)
        self.assertIsNone(summary["utility_ci"])
        self.assertEqual(summary["shadow_bit_ci"], [1, 1])
        self.assertEqual(summary["verdict"], "undefined_reference_utility")
        self.assertEqual(
            paired_interval([[0, 0, 0, 0], [0, 0, 0, 0]], 42)["verdict"],
            "equivalent_at_zero_probes",
        )


if __name__ == "__main__":
    unittest.main()
