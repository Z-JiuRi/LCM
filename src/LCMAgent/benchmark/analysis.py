"""区分互相配对的地块与有历史依赖的路线。"""

from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from .artifacts import digest, file_digest, read_json, write_json
from .scoring import average, relative_gain


def load_scores(directory):
    path = Path(directory)
    result = read_json(path / "scores.json")
    if file_digest(path / "positions.jsonl") != result["positions_sha256"]:
        raise ValueError("incomplete scoring package")
    return result


def totals(stations):
    keys = (
        "service_bits",
        "shadow_bits",
        "pilot_symbols",
        "validations",
        "confirms",
        "rollbacks",
        "forced",
        "switchbacks",
    )
    result = {k: sum(t[k] for t in stations) for k in keys}
    scored = [t for t in stations if t["D"]["n"]]
    filt = [t for t in scored if t["D25"]["adequate"]]
    calls = [c for t in stations for c in t["calls"]]
    latency = [c["latency_ms"] for c in calls if "latency_ms" in c]
    tokens = [c["usage"]["total_tokens"] for c in calls if "total_tokens" in c.get("usage", {})]
    first = defaultdict(list)
    for t in stations:
        if t["calls"] and t["calls"][0]["window"] == 1:
            c = t["calls"][0]
            first[c["request"]].append((c["status"], tuple(c["candidates"])))
    repeats = [v for v in first.values() if len(v) > 1]
    result.update(
        first_repeated_inputs=len(repeats),
        first_consistent_inputs=sum(len(set(v)) == 1 for v in repeats),
        followup_calls=sum(c["attempt"] > 1 for c in calls),
        stations=len(stations),
        scored=len(scored),
        adequate25=len(filt),
        service_u64=average([t["service_u64"] for t in stations]),
        u64=average([t["D"]["u64"] for t in scored]),
        u64_25=average([t["D25"]["u64"] for t in filt]),
        calls=len(calls),
        call_status=dict(Counter(c["status"] for c in calls)),
        tokens=sum(tokens) if tokens else None,
        calls_reporting_tokens=len(tokens),
        latency_ms_p50_p95=np.percentile(latency, [50, 95]).tolist() if latency else None,
        opportunities=sum(t["opportunity"] for t in scored),
        missed=sum(t["missed"] for t in scored),
        harmful=sum(t["harmful"] for t in scored),
        confirmed_stations=sum(t["confirms"] > 0 for t in scored),
    )
    return result


def paired_interval(pairs, seed):
    if not pairs:
        return {"clusters": 0}
    a = np.array(pairs, dtype=float)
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
        if quality_defined:
            quality = np.percentile(a[draw, 0].mean(1), [2.5, 97.5]).tolist()
            result["utility_ci"] = quality
            if quality[0] > -0.5 and cost[1] < 0:
                result["verdict"] = "quality_noninferior_less_shadow"
            elif np.all(a[:, 2:] == 0) and quality[0] >= -0.5 and quality[1] <= 0.5:
                result["verdict"] = "equivalent_at_zero_probes"
    if not quality_defined:
        result["verdict"] = "undefined_reference_utility"
    return result


def compare(scores, left, right, out):
    s = load_scores(scores)
    if left == right:
        raise ValueError("supply two distinct labels")
    a = s["runs"][left]["cases"]
    b = s["runs"][right]["cases"]
    groups = defaultdict(dict)
    by_region = defaultdict(list)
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
            pair = [
                relative_gain(m["D"]["u64"], n["D"]["u64"]),
                m["shadow_bits"] - n["shadow_bits"],
                m["validations"],
                n["validations"],
            ]
            details.append(
                dict(
                    case=x["id"],
                    visit=i + 1,
                    parcel=m["parcel"],
                    diff_pct=pair[0],
                    diff_absolute=m["D"]["u64"] - n["D"]["u64"],
                    shadow_bit_diff=pair[1],
                )
            )
            if individual:
                name = x["condition"]
                k = m["parcel"]
                groups[name][k] = pair
                by_region[k].append(pair)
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
    if individual:
        if not by_region or any(len(v) != 3 for v in by_region.values()):
            raise ValueError("incomplete A/B/C paired blocks")
        intervals["ABC"] = paired_interval(
            [np.asarray(v, dtype=float).mean(axis=0) for v in by_region.values()], s["seed"]
        )
    result = dict(
        scores_digest=digest(s),
        plan=s["plan"],
        left=left,
        right=right,
        intervals=intervals,
        routes=routes,
        paired=details,
        totals={
            label: totals([t for c in s["runs"][label]["cases"] for t in c["stations"]])
            for label in (left, right)
        },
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
    )
    write_json(out, result)
    return result
