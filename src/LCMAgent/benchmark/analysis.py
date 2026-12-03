"""区分互相配对的地块与有历史依赖的路线。"""

from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from .artifacts import digest, file_digest, read_json, write_json
from .metrics import average, relative_gain, totals


def load_scores(directory):
    path = Path(directory)
    result = read_json(path / "scores.json")
    if file_digest(path / "positions.jsonl") != result["positions_sha256"]:
        raise ValueError("incomplete scoring package")
    return result


def paired_interval(pairs, seed):
    if not pairs:
        return {"clusters": 0}
    a = np.array(pairs, dtype=float)
    agent_costs = a.shape[1] > 4
    quality_defined = np.isfinite(a[:, 0]).all()
    result = dict(
        clusters=len(a),
        utility_diff_pct=average(a[:, 0]) if quality_defined else None,
        shadow_bit_diff=average(a[:, 1]),
        utility_ci=None,
        shadow_bit_ci=None,
        verdict="insufficient_clusters" if len(a) == 1 else "undetermined",
    )
    if len(a) > 1:
        rng = np.random.default_rng(seed)
        draw = rng.integers(len(a), size=(10000, len(a)))
        cost = np.percentile(a[draw, 1].mean(1), [2.5, 97.5]).tolist()
        result["shadow_bit_ci"] = cost
        if agent_costs:
            pilot_ci = np.percentile(a[draw, 4].mean(1), [2.5, 97.5]).tolist()
            monitor_ci = np.percentile(a[draw, 5].mean(1), [2.5, 97.5]).tolist()
            result.update(
                paired_pilot_ci=pilot_ci,
                monitor_pilot_ci=monitor_ci,
                additional_pilot_cost_ruled_out=(pilot_ci[1] <= 0 and monitor_ci[1] <= 0),
            )
        if quality_defined:
            quality = np.percentile(a[draw, 0].mean(1), [2.5, 97.5]).tolist()
            result["utility_ci"] = quality
            if quality[0] > -0.5 and cost[1] < 0:
                result["verdict"] = "quality_noninferior_less_shadow"
            elif np.all(a[:, 2:4] == 0) and quality[0] >= -0.5 and quality[1] <= 0.5:
                result["verdict"] = "equivalent_at_zero_probes"
    if not quality_defined:
        result["verdict"] = "undefined_reference_utility"
    return result


def pair_agent_cost(left, right):
    return {
        key: left.get(key, 0) - right.get(key, 0)
        for key in ("service_bits", "shadow_bits", "pilot_symbols", "monitor_pilot_symbols")
    }


def _cost_interval(values, seed):
    if not values:
        return {"clusters": 0}
    arr = np.asarray(values, dtype=float)
    out = {"clusters": len(arr), "mean_diff": average(arr), "ci": None}
    if len(arr) > 1:
        rng = np.random.default_rng(seed)
        draw = rng.integers(len(arr), size=(10000, len(arr)))
        out["ci"] = np.percentile(arr[draw].mean(1), [2.5, 97.5]).tolist()
    return out


def compare(scores, left, right, out):
    s = load_scores(scores)
    if left == right:
        raise ValueError("supply two distinct labels")
    a = s["runs"][left]["cases"]
    b = s["runs"][right]["cases"]
    agent_costs = any(
        s["runs"][label]["policy"] in ("rule-agent", "llm-agent-live", "llm-agent-replay")
        for label in (left, right)
    )
    groups = defaultdict(dict)
    by_region = defaultdict(list)
    cost_by_region = defaultdict(list)
    routes = []
    details = []
    individual = s["suite"] in ("controlled", "dev")
    for x, y in zip(a, b, strict=True):
        if x["id"] != y["id"] or x["initial"] != y["initial"]:
            raise ValueError("nonpaired cases")
        for i, (m, n) in enumerate(zip(x["stations"], y["stations"], strict=True)):
            if m["parcel"] != n["parcel"]:
                raise ValueError("nonpaired stations")
            if not m["D"]["n"]:
                continue
            cost_diff = pair_agent_cost(m, n)
            pair = [
                relative_gain(m["D"]["u64"], n["D"]["u64"]),
                m["shadow_bits"] - n["shadow_bits"],
                m["validations"],
                n["validations"],
            ]
            if agent_costs:
                pair.extend([cost_diff["pilot_symbols"], cost_diff["monitor_pilot_symbols"]])
            details.append(
                dict(
                    case=x["id"],
                    visit=i + 1,
                    parcel=m["parcel"],
                    diff_pct=pair[0],
                    diff_absolute=m["D"]["u64"] - n["D"]["u64"],
                    shadow_bit_diff=pair[1],
                    pilot_symbol_diff=cost_diff["pilot_symbols"],
                    monitor_pilot_diff=cost_diff["monitor_pilot_symbols"],
                    service_bit_diff=cost_diff["service_bits"],
                )
            )
            if individual:
                name = x["condition"]
                k = m["parcel"]
                groups[name][k] = pair
                by_region[k].append(pair)
                cost_by_region[k].append(cost_diff)
                if name == "B":
                    groups[f"B/{x['initial']}"][k] = pair
        if not individual:

            def slices(t):
                sts = t["stations"]
                parts = {
                    "all": sts,
                    "after_long": [r for r in sts if r["distance"] > 100],
                    "after_short": [r for r in sts if 0 < r["distance"] <= 100],
                }
                if s["suite"] == "route9":
                    parts["last7"] = sts[-7:]
                return {k: totals(v) for k, v in parts.items() if v}

            routes.append(dict(case=x["id"], left=slices(x), right=slices(y)))
    intervals = {k: paired_interval(list(v.values()), s["seed"]) for k, v in groups.items()}
    cost_intervals = {}
    if individual:
        if not by_region or any(len(v) != 3 for v in by_region.values()):
            raise ValueError("incomplete A/B/C paired blocks")
        intervals["ABC"] = paired_interval(
            [np.asarray(v, dtype=float).mean(axis=0) for v in by_region.values()], s["seed"]
        )
        for cost_key in ("service_bits", "shadow_bits", "pilot_symbols", "monitor_pilot_symbols"):
            per_region = [
                float(np.mean([entry[cost_key] for entry in rows]))
                for rows in cost_by_region.values()
            ]
            cost_intervals[cost_key] = _cost_interval(per_region, s["seed"])
    result = dict(
        scores_digest=digest(s),
        plan=s["plan"],
        left=left,
        right=right,
        intervals=intervals,
        cost_intervals=cost_intervals,
        routes=routes,
        paired=details,
        by_condition_or_route={label: s["runs"][label]["by_condition"] for label in (left, right)},
    )
    write_json(out, result)
    return result


def calibrate(scores, out):
    s = load_scores(scores)
    if s["suite"] != "dev":
        raise ValueError("calibrate only on development data")
    grid = {}
    audits = {}
    for run in s["runs"].values():
        if run["policy"] != "rule-hold" or run["mask_intervals"]:
            continue
        t = run["threshold"]
        if t in grid or t not in (0, 0.5, 1):
            raise ValueError("unexpected or duplicate calibration grid value")
        cases = run["cases"]
        summary = {
            n: totals([c["stations"][0] for c in cases if c["condition"] == n]) for n in "ABC"
        }
        probes = [
            c["stations"][0]["first_probe"]
            for c in cases
            if c["condition"] == "C" and c["stations"][0]["first_probe"]
        ]
        known = [p for p in probes if p["low"] is not None and p["high"] is not None]
        crossed = average([float(p["low"] <= 0.02 <= p["high"]) for p in known])
        blocks = float(np.median([p["spatial_blocks"] for p in known])) if known else None
        audits[t] = dict(
            first=len(probes),
            usable=len(known),
            fraction_crossing=crossed,
            median_blocks=blocks,
            median_width=float(np.median([p["high"] - p["low"] for p in known])) if known else None,
            precision_limited=(crossed >= 0.5 and blocks <= 5) if known else None,
            decisions=dict(Counter(p["decision"] for p in probes)),
        )
        grid[t] = summary
    if set(grid) != {0, 0.5, 1}:
        raise ValueError("expected three distinct calibration thresholds")
    best = {n: max(g[n]["u64"] for g in grid.values()) for n in "ABC"}
    eligible = [t for t, g in grid.items() if all(g[n]["u64"] >= 0.995 * best[n] for n in "ABC")]
    choice = (
        min(eligible, key=lambda t: (sum(grid[t][n]["shadow_bits"] for n in "ABC"), t))
        if eligible
        else None
    )
    result = dict(
        scores_digest=digest(s),
        plan=s["plan"],
        selected=choice,
        eligible=sorted(eligible),
        grid=grid,
        precision=audits,
        loss_vs_best_pct={
            t: {n: -relative_gain(g[n]["u64"], best[n]) if best[n] > 0 else None for n in "ABC"}
            for t, g in grid.items()
        },
    )
    write_json(out, result)
    return result
