"""评分在所有指定轨迹结算后统一运行。每个模型的私有 D 逐点结果只计算一次。"""

import hashlib
import json
from functools import lru_cache
from pathlib import Path

import numpy as np

from .artifacts import digest, file_digest, output_dir, read_json, write_json
from .audit import audit, audit_agent, paired_measurements
from .metrics import area, average, relative_gain, summarize_agent_steps, totals
from .plan import FALLBACK, far_enough
from .radio import Data, Judge


def audit_before_scoring(plan, bank, data, run, run_path, legacy_measure):
    schema = run.get("agent_trace_schema")
    if schema == 1:
        return audit_agent(plan, bank, data, run, run_path)
    if schema is not None:
        raise ValueError(f"unknown Agent trace schema: {schema}")
    return audit(plan, bank, data, run, legacy_measure, run_path)


def score(plan_dir, bank, files, out):
    path = Path(plan_dir)
    plan = read_json(path / "plan.json")
    pid = digest(plan)
    sealed = read_json(path / "private.json")
    drows = sealed["rows"]
    if sealed["plan"] != pid or digest(drows) != plan["private_digest"]:
        raise ValueError("wrong private split")
    files = list(files)
    runs = [read_json(f) for f in files]
    labels = [r["label"] for r in runs]
    if not labels or len(labels) != len(set(labels)):
        raise ValueError("provide distinct run labels")
    data = Data(plan, bank)
    judge = Judge(bank, data, plan["seed"])
    measure = paired_measurements(plan, bank, data)
    for r, f in zip(runs, files, strict=True):
        audit_before_scoring(plan, bank, data, r, Path(f), measure)
    if set(drows) != set(plan["parcels"]):
        raise ValueError("incomplete private parcel list")
    for name, part in plan["parcels"].items():
        online = [i for w in part["windows"] for i in w]
        dr = drows[name]
        if len(set(online + dr)) != len(online) + len(dr):
            raise ValueError("online/private overlap")
    result = dict(
        plan=pid,
        suite=plan["suite"],
        seed=plan["seed"],
        versions=runs[0]["versions"],
        inputs=data.fingerprints,
        private_inputs={},
        runs={},
    )
    with (
        output_dir(out) as stage,
        (stage / "positions.jsonl").open("x", encoding="utf-8") as stream,
    ):

        @lru_cache(None)
        def private(region, model):
            rows = drows[region]
            metrics = judge.evaluate(region, model, rows, "D")
            if region not in result["private_inputs"]:
                clean, ids, _, _ = data.get(region, rows)
                result["private_inputs"][region] = hashlib.sha256(clean.tobytes()).hexdigest()
            else:
                ids = data.files[region][0][rows]
            for j, uid in enumerate(ids):
                record = {k: v[j].item() for k, v in metrics.items()}
                stream.write(
                    json.dumps(
                        dict(
                            parcel=region,
                            ue=int(uid),
                            local_row=rows[j],
                            model=model,
                            version=bank.profiles[model].identity,
                            **record,
                        ),
                        allow_nan=False,
                    )
                    + "\n"
                )
            return metrics

        @lru_cache(maxsize=2048)
        def online(region, step, model, index):
            return judge.evaluate(region, model, plan["parcels"][region]["windows"][step], index)

        def verified_service(region, step, e):
            actual = online(region, step, e["active"], e["index"])
            own = actual["bits"]
            if not e["peer"] and (e["shadow_bits"] or e["max_pair_bits"]):
                raise ValueError("unexpected shadow bill for a service-only window")
            if (e["service_bits"], e["max_service_bits"]) != (int(own.sum()), int(own.max())):
                raise ValueError("recorded bill differs from re-encoded reports")
            return actual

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
                    event_by_window = {e["index"]: e for e in ev}
                    calls = [
                        dict(
                            c,
                            cost={
                                k: event_by_window[c["window"]][k]
                                for k in ("service_bits", "shadow_bits", "pilot_symbols")
                            },
                        )
                        for c in calls
                    ]
                    cost = {
                        k: sum(e.get(k, 0) for e in ev)
                        for k in (
                            "service_bits",
                            "shadow_bits",
                            "pilot_symbols",
                            "monitor_pilot_symbols",
                            "stale_reports_dropped",
                        )
                    }
                    station_steps = [
                        s
                        for s in case.get("model_steps", ())
                        if ev[0]["index"] <= s["window_id"] <= ev[-1]["index"]
                    ]
                    observed_service = [verified_service(region, j, e) for j, e in enumerate(ev)]
                    ac_error = sum(float(s["error"].sum()) for s in observed_service)
                    ac_energy = sum(float(s["energy"].sum()) for s in observed_service)
                    stat = dict(
                        parcel=region,
                        condition=case["condition"],
                        entry=entry,
                        exit=last,
                        hold=hold,
                        distance=t["distance"],
                        **cost,
                        monitor_windows=sum(bool(e.get("monitor_requested")) for e in ev),
                        validations=sum(e["purpose"] == "validate" for e in ev),
                        confirms=sum(e["decision"] == "confirm" for e in ev),
                        rollbacks=sum(e["decision"] == "rollback" for e in ev),
                        forced=int(force),
                        switchbacks=back,
                        calls=calls,
                        model_steps=station_steps,
                        agent_summary=(
                            summarize_agent_steps(station_steps, ev)
                            if r.get("agent_trace_schema") == 1
                            else None
                        ),
                        windows=len(ev),
                        service_reports=sum(len(s["u64"]) for s in observed_service),
                        service_u64=average(np.concatenate([s["u64"] for s in observed_service])),
                        service_u8=average(np.concatenate([s["u8"] for s in observed_service])),
                        service_error=ac_error,
                        service_energy=ac_energy,
                        rejections=sum(e["decision"] == "reject" for e in ev),
                        inconclusive=sum(e["decision"] == "inconclusive" for e in ev),
                        llm=r["policy"].startswith("llm-"),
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
                        full = area(
                            departing,
                            baseline,
                            np.ones(len(dr), dtype=bool),
                            same_model=last == entry,
                        )
                        sparse = area(departing, baseline, keep, same_model=last == entry)
                        nblocks = len(np.unique(np.floor(xy[keep] / 25), axis=0))
                        sparse.update(
                            blocks=nblocks,
                            total=len(dr),
                            adequate=sparse["n"] >= 16 and nblocks >= 4,
                            min_cross_distance_m=min(
                                (
                                    float(np.min(np.linalg.norm(observed - p, axis=1)))
                                    for p in xy[keep]
                                ),
                                default=None,
                            ),
                        )
                        us = {m: average(private(region, m)["u64"]) for m in [entry] + peers}
                        prior = peers[0] if peers else None
                        opportunity = bool(prior and us[prior] > 1.02 * us[entry])
                        oracle = min(us, key=lambda m: (-us[m], m))
                        pre = single[0].name
                        hold_u64 = average(private(region, hold)["u64"])
                        stat.update(
                            D=full,
                            D25=sparse,
                            hold_u64=hold_u64,
                            gain_vs_common_hold_pct=relative_gain(full["u64"], hold_u64),
                            preinstalled=pre,
                            preinstalled_u64=average(private(region, pre)["u64"]),
                            preinstalled_bits=average(private(region, pre)["bits"]),
                            reference=prior,
                            reference_u64=us.get(prior),
                            oracle=oracle,
                            oracle_u64=us[oracle],
                            opportunity=int(opportunity),
                            missed=int(opportunity and full["u64"] <= 1.02 * full["baseline"]),
                            harmful=int(
                                stat["confirms"] > 0 and full["u64"] < 0.98 * full["baseline"]
                            ),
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
            stations_by_condition = {}
            for case in report:
                key = case["condition"] if plan["suite"] in ("controlled", "dev") else case["id"]
                stations_by_condition.setdefault(key, []).extend(case["stations"])
                if plan["suite"] in ("controlled", "dev") and key == "B":
                    stations_by_condition.setdefault(f"B/{case['initial']}", []).extend(
                        case["stations"]
                    )
            result["runs"][r["label"]] = dict(
                run_digest=digest(r),
                policy=r["policy"],
                threshold=r["threshold"],
                mask_intervals=r["mask_intervals"],
                model=r.get("model"),
                cases=report,
                by_condition={
                    name: totals(stations) for name, stations in stations_by_condition.items()
                },
            )
        stream.flush()
        result["positions_sha256"] = file_digest(stage / "positions.jsonl")
        write_json(stage / "scores.json", result)
    return result
