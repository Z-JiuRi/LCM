"""评分在所有指定轨迹结算后统一运行。每个模型的私有 D 逐点结果只计算一次。"""

import json
import math
from functools import lru_cache
from pathlib import Path

import numpy as np

from .artifacts import digest, file_digest, output_dir, read_json, write_json
from .plan import FALLBACK, far_enough
from .radio import Data, Judge
from .runner import initial_model, versions


def average(values):
    return float(np.mean(values)) if len(values) else None


def area(out, baseline, mask):
    n = int(mask.sum())
    if not n:
        return dict(n=0)
    u = out["u64"][mask]
    ref = baseline["u64"][mask]
    errors = out["error"][mask].sum()
    energy = out["energy"][mask].sum()
    if np.any(ref <= 0):
        raise ValueError("invalid reference utility")
    drop = u / ref - 1
    return dict(
        n=n,
        u64=average(u),
        u8=average(out["u8"][mask]),
        baseline=average(ref),
        gain_pct=float(100 * (u.mean() / ref.mean() - 1)),
        error=float(errors),
        energy=float(energy),
        nmse_db=float(10 * np.log10(errors / energy)) if errors else None,
        p5=float(np.percentile(u, 5)),
        worst10=average(np.sort(u)[: math.ceil(n / 10)]),
        harmed=int((drop < 0).sum()),
        harmed_over_2pct=int((drop < -0.02).sum()),
        bits_per_report=average(out["bits"][mask]),
    )


def audit(plan, bank, data, run):
    if (
        run["plan"] != digest(plan)
        or run["versions"] != versions(bank)
        or run["inputs"] != data.fingerprints
        or [r["id"] for r in run["cases"]] != [c["id"] for c in plan["cases"]]
    ):
        raise ValueError("run does not match complete plan, inputs or bank")
    for c, r in zip(plan["cases"], run["cases"], strict=True):
        active = initial_model(c, plan, bank)
        counter = 0
        index = 0
        if r["initial"] != active or r["condition"] != c["condition"]:
            raise ValueError("wrong case start")
        for s, t in zip(c["stations"], r["stations"], strict=True):
            n = len(plan["parcels"][s["parcel"]]["windows"])
            if (
                t["parcel"] != s["parcel"]
                or t["entry"] != active
                or t["cap"] != s["cap"]
                or t["pair"] != s["pair"]
                or len(t["events"]) != n
            ):
                raise ValueError("incomplete station")
            ev = t["events"]
            if ev[0]["active"] != (
                active if bank.profiles[active].max_bits <= s["cap"] else FALLBACK
            ):
                raise ValueError("station entry did not preserve feasible confirmed profile")
            if t["active"] != ev[0]["active"]:
                raise ValueError("wrong service start")
            for e in ev:
                index += 1
                if (
                    e["index"] != index
                    or e["max_service_bits"] > s["cap"]
                    or e["max_pair_bits"] > s["pair"]
                    or e["active"] not in bank.profiles
                ):
                    raise ValueError("invalid window")
                counter += int(e["peer"] is not None)
            if (
                ev[-1]["purpose"] == "validate"
                or t["exit"] != ev[-1]["confirmed"]
                or sum(e["purpose"] == "validate" for e in ev) > 2
                or counter > c["quota"]
            ):
                raise ValueError("unsettled or over-budget station")
            active = t["exit"]


def score(plan_dir, bank, files, out):
    path = Path(plan_dir)
    plan = read_json(path / "plan.json")
    pid = digest(plan)
    sealed = read_json(path / "private.json")
    drows = sealed["rows"]
    if sealed["plan"] != pid or digest(drows) != plan["private_digest"]:
        raise ValueError("wrong private split")
    runs = [read_json(f) for f in files]
    labels = [r["label"] for r in runs]
    if not labels or len(labels) != len(set(labels)):
        raise ValueError("provide distinct run labels")
    data = Data(plan, bank)
    judge = Judge(bank, data, plan["seed"])
    for r in runs:
        audit(plan, bank, data, r)
    for name, part in plan["parcels"].items():
        online = [i for w in part["windows"] for i in w]
        dr = drows[name]
        if len(set(online + dr)) != len(online) + len(dr):
            raise ValueError("online/private overlap")
    result = dict(plan=pid, suite=plan["suite"], seed=plan["seed"], runs={})
    with (
        output_dir(out) as stage,
        (stage / "positions.jsonl").open("x", encoding="utf-8") as stream,
    ):

        @lru_cache(None)
        def private(region, model):
            rows = drows[region]
            metrics = judge.evaluate(region, model, rows, "D")
            ids = data.files[region][0][rows]
            for j, uid in enumerate(ids):
                record = {k: v[j].item() for k, v in metrics.items()}
                stream.write(
                    json.dumps(
                        dict(parcel=region, ue=int(uid), model=model, **record), allow_nan=False
                    )
                    + "\n"
                )
            return metrics

        @lru_cache(maxsize=2048)
        def service(region, step, model, index):
            return average(
                judge.evaluate(region, model, plan["parcels"][region]["windows"][step], index)[
                    "u64"
                ]
            )

        for r in runs:
            report = []
            for case in r["cases"]:
                hold = case["initial"]
                stations = []
                switches = []
                observed = np.concatenate(
                    [
                        data.positions(
                            t["parcel"],
                            [i for w in plan["parcels"][t["parcel"]]["windows"] for i in w],
                        )
                        for t in case["stations"]
                    ]
                )
                for t in case["stations"]:
                    region = t["parcel"]
                    entry = t["active"]
                    last = t["exit"]
                    cap = t["cap"]
                    dr = drows[region]
                    ev = t["events"]
                    if bank.profiles[hold].max_bits > cap:
                        hold = FALLBACK
                    force = entry != t["entry"]
                    if force:
                        switches.clear()
                    back = 0
                    for e in ev:
                        if e["decision"] == "rollback":
                            switches.clear()
                        if e["decision"] == "confirm":
                            if switches and switches[-1] == (e["confirmed"], e["peer"]):
                                back += 1
                            switches.append((e["peer"], e["confirmed"]))
                    calls = [
                        c for c in case["calls"] if ev[0]["index"] <= c["window"] <= ev[-1]["index"]
                    ]
                    cost = {
                        k: sum(e[k] for e in ev)
                        for k in (
                            "service_bits",
                            "shadow_bits",
                            "pilot_symbols",
                            "stale_reports_dropped",
                        )
                    }
                    stat = dict(
                        parcel=region,
                        condition=case["condition"],
                        entry=entry,
                        exit=last,
                        hold=hold,
                        distance=t["distance"],
                        **cost,
                        validations=sum(e["purpose"] == "validate" for e in ev),
                        confirms=sum(e["decision"] == "confirm" for e in ev),
                        rollbacks=sum(e["decision"] == "rollback" for e in ev),
                        forced=int(force),
                        switchbacks=back,
                        calls=calls,
                        service_u64=average(
                            [service(region, j, e["active"], e["index"]) for j, e in enumerate(ev)]
                        ),
                        first_probe=next(
                            (
                                {k: e.get(k) for k in ("low", "high", "spatial_blocks", "decision")}
                                for e in ev
                                if e["purpose"] == "validate"
                            ),
                            None,
                        ),
                    )
                    if dr:
                        single = sorted(
                            (
                                p
                                for p in bank.profiles.values()
                                if p.max_bits is not None and p.max_bits <= cap
                            ),
                            key=lambda p: (p.val_nmse_db, p.max_bits, p.name),
                        )
                        peers = [
                            p.name
                            for p in single
                            if p.name != entry
                            and p.max_bits + bank.profiles[entry].max_bits <= t["pair"]
                        ]
                        baseline = private(region, entry)
                        departing = private(region, last)
                        xy = data.positions(region, dr)
                        keep = far_enough(xy, observed, 25)
                        full = area(departing, baseline, np.ones(len(dr), dtype=bool))
                        sparse = area(departing, baseline, keep)
                        nblocks = len(np.unique(np.floor(xy[keep] / 25), axis=0))
                        sparse.update(blocks=nblocks, adequate=sparse["n"] >= 16 and nblocks >= 4)
                        us = {m: average(private(region, m)["u64"]) for m in [entry] + peers}
                        prior = peers[0] if peers else None
                        opportunity = bool(prior and us[prior] / us[entry] > 1.02)
                        oracle = min(us, key=lambda m: (-us[m], m))
                        pre = single[0].name
                        stat.update(
                            D=full,
                            D25=sparse,
                            hold_u64=average(private(region, hold)["u64"]),
                            preinstalled=pre,
                            preinstalled_u64=average(private(region, pre)["u64"]),
                            preinstalled_bits=average(private(region, pre)["bits"]),
                            reference=prior,
                            oracle=oracle,
                            oracle_u64=us[oracle],
                            opportunity=int(opportunity),
                            missed=int(opportunity and full["gain_pct"] <= 2),
                            harmful=int(stat["confirms"] > 0 and full["gain_pct"] < -2),
                            continued_bits={
                                str(n): stat["service_bits"]
                                + stat["shadow_bits"]
                                + n * full["bits_per_report"]
                                for n in (16, 64, 256)
                            },
                        )
                    else:
                        stat.update(D={"n": 0}, D25={"n": 0, "blocks": 0, "adequate": False})
                    stations.append(stat)
                report.append(
                    dict(
                        id=case["id"],
                        condition=case["condition"],
                        initial=case["initial"],
                        stations=stations,
                    )
                )
            result["runs"][r["label"]] = dict(
                policy=r["policy"],
                threshold=r["threshold"],
                mask_intervals=r["mask_intervals"],
                model=r.get("model"),
                cases=report,
            )
        stream.flush()
        result["positions_sha256"] = file_digest(stage / "positions.jsonl")
        write_json(stage / "scores.json", result)
    return result
