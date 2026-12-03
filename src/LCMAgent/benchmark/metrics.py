"""逐位置和地块指标，统一维护分母、空样本与费用单位。"""

import math
from collections import Counter, defaultdict

import numpy as np


def average(values):
    return float(np.mean(values)) if len(values) else None


def relative_gain(value, reference):
    return 100 * (value / reference - 1) if reference > 0 else None


def area(out, baseline, mask, *, same_model=False):
    n = int(mask.sum())
    if not n:
        return dict(n=0)
    u = out["u64"][mask]
    ref = baseline["u64"][mask]
    errors = out["error"][mask].sum()
    energy = out["energy"][mask].sum()
    return dict(
        n=n,
        u64=average(u),
        u8=average(out["u8"][mask]),
        baseline=average(ref),
        baseline_u8=average(baseline["u8"][mask]),
        gain_pct=0.0 if same_model else relative_gain(average(u), average(ref)),
        gain_absolute=average(u - ref),
        error=float(errors),
        energy=float(energy),
        nmse_db=float(10 * np.log10(errors / energy)) if errors else None,
        nmse_linear=float(errors / energy),
        harmed_ratio=float(np.mean(u < ref)),
        harmed_over_2pct_ratio=float(np.mean(u < 0.98 * ref)),
        p5=float(np.percentile(u, 5)),
        worst10_count=math.ceil(n / 10),
        worst10=average(np.sort(u)[: math.ceil(n / 10)]),
        harmed=int((u < ref).sum()),
        harmed_over_2pct=int((u < 0.98 * ref).sum()),
        bits_per_report=average(out["bits"][mask]),
    )


def feedback_totals(events):
    events = tuple(events)
    return {
        key: sum(event.get(key, 0) for event in events)
        for key in ("service_bits", "shadow_bits", "pilot_symbols", "monitor_pilot_symbols")
    }


def summarize_agent_steps(model_steps, events):
    steps = list(model_steps)
    provider = [
        step for step in steps if step.get("kind") in ("provider", "replay")
        and step.get("status") not in ("window_deadline_exceeded", "transport_busy_timeout")
    ]
    tokens = [
        step["usage"]["total_tokens"]
        for step in provider
        if isinstance(step.get("usage"), dict) and "total_tokens" in step["usage"]
    ]
    latencies = [step["latency_ms"] for step in provider if "latency_ms" in step]
    return {
        "model_calls": len(steps),
        "provider_calls": len(provider),
        "tool_calls": sum(int(step.get("tool_count", 0)) for step in steps),
        "decision_windows": len({int(step["window_id"]) for step in steps}),
        "status_counts": dict(Counter(step.get("status", "unknown") for step in steps)),
        "tokens": sum(tokens) if tokens else None,
        "latency_ms_p50_p95": np.percentile(latencies, [50, 95]).tolist() if latencies else None,
        "costs": feedback_totals(events),
    }


def totals(stations):
    keys = (
        "service_bits",
        "shadow_bits",
        "pilot_symbols",
        "monitor_pilot_symbols",
        "monitor_windows",
        "validations",
        "confirms",
        "rollbacks",
        "forced",
        "switchbacks",
        "rejections",
        "inconclusive",
        "stale_reports_dropped",
        "service_reports",
        "windows",
    )
    result = {k: sum(t.get(k, 0) for t in stations) for k in keys}
    scored = [t for t in stations if t["D"]["n"]]
    filt = [t for t in scored if t["D25"]["adequate"]]
    calls = [c for t in stations for c in t["calls"]]
    api_calls = [c for t in stations if t["llm"] for c in t["calls"]]
    latency = [c["latency_ms"] for c in api_calls if "latency_ms" in c]
    tokens = [c["usage"]["total_tokens"] for c in api_calls if "total_tokens" in c.get("usage", {})]
    first = defaultdict(list)
    for t in stations:
        if t["calls"] and t["calls"][0]["window"] == 1:
            c = t["calls"][0]
            first[c["request"]].append((c["status"], tuple(c["candidates"])))
    repeats = [v for v in first.values() if len(v) > 1]
    modal_matches = sum(max(Counter(v).values()) for v in repeats)
    repeated_calls = sum(len(v) for v in repeats)
    first_by_request = {}
    for key, values in first.items():
        counts = Counter(values)
        mode, count = counts.most_common(1)[0]
        first_by_request[key] = dict(
            status=mode[0],
            candidates=list(mode[1]),
            count=count,
            total=len(values),
            fraction=count / len(values),
        )
    followups = []
    for t in stations:
        for c in t["calls"]:
            if c["attempt"] <= 1:
                continue
            previous = next(
                (
                    h
                    for h in reversed(c["prior_observations"])
                    if h["region"] == c["region"] and h["purpose"] == "validate"
                ),
                None,
            )
            followups.append(
                dict(
                    parcel=t["parcel"],
                    window=c["window"],
                    first_probe=previous,
                    voluntary_stop=c["status"] == "hold",
                    **c["cost"],
                    status=c["status"],
                    candidates=c["candidates"],
                    usage=c.get("usage"),
                    latency_ms=c.get("latency_ms"),
                )
            )
    result.update(
        first_by_request=first_by_request,
        first_modal_matches=modal_matches,
        first_repeated_calls=repeated_calls,
        first_modal_fraction=modal_matches / repeated_calls if repeated_calls else None,
        followups=followups,
        first_repeated_inputs=len(repeats),
        first_consistent_inputs=sum(len(set(v)) == 1 for v in repeats),
        followup_calls=sum(c["attempt"] > 1 for c in calls),
        stations=len(stations),
        scored=len(scored),
        adequate25=len(filt),
        service_u64=average([t["service_u64"] for t in stations]),
        u64=average([t["D"]["u64"] for t in scored]),
        u64_25=average([t["D25"]["u64"] for t in filt]),
        policy_calls=len(calls),
        llm_calls=len(api_calls),
        call_status=dict(Counter(c["status"] for c in calls)),
        tokens=sum(tokens) if tokens else None,
        calls_reporting_tokens=len(tokens),
        latency_ms_p50_p95=np.percentile(latency, [50, 95]).tolist() if latency else None,
        opportunities=sum(t["opportunity"] for t in scored),
        missed=sum(t["missed"] for t in scored),
        harmful=sum(t["harmful"] for t in scored),
        confirmed_stations=sum(t["confirms"] > 0 for t in scored),
    )
    for count, base, target in (
        ("missed", "opportunities", "missed_rate"),
        ("harmful", "confirmed_stations", "harmful_rate"),
    ):
        result[target] = result[count] / result[base] if result[base] else None
    result.update(
        d_positions=sum(t["D"]["n"] for t in scored),
        d25_positions=sum(t["D25"]["n"] for t in scored),
        service_u8=average([t["service_u8"] for t in stations]),
        u8=average([t["D"]["u8"] for t in scored]),
        hold_u64=average([t["hold_u64"] for t in scored]),
        preinstalled_u64=average([t["preinstalled_u64"] for t in scored]),
        oracle_u64=average([t["oracle_u64"] for t in scored]),
        harmed=sum(t["D"]["harmed"] for t in scored),
        harmed_over_2pct=sum(t["D"]["harmed_over_2pct"] for t in scored),
        mean_parcel_p5=average([t["D"]["p5"] for t in scored]),
        mean_parcel_worst10=average([t["D"]["worst10"] for t in scored]),
        service_error=sum(t["service_error"] for t in stations),
        service_energy=sum(t["service_energy"] for t in stations),
    )
    agent_steps = [s for t in stations for s in t.get("model_steps", ())]
    if agent_steps:
        agent_provider = [
            s for s in agent_steps if s.get("kind") in ("provider", "replay")
            and s.get("status") not in ("window_deadline_exceeded", "transport_busy_timeout")
        ]
        agent_tokens = [
            s["usage"]["total_tokens"]
            for s in agent_provider
            if isinstance(s.get("usage"), dict) and "total_tokens" in s["usage"]
        ]
        result.update(
            agent_model_calls=len(agent_steps),
            agent_provider_calls=len(agent_provider),
            agent_tool_calls=sum(int(s.get("tool_count", 0)) for s in agent_steps),
            agent_decision_windows=len(
                {
                    (t["parcel"], int(s["window_id"]))
                    for t in stations
                    for s in t.get("model_steps", ())
                }
            ),
            agent_step_status=dict(Counter(s.get("status", "unknown") for s in agent_steps)),
            agent_tokens=sum(agent_tokens) if agent_tokens else None,
        )
    result["gain_vs_common_hold_pct"] = (
        relative_gain(result["u64"], result["hold_u64"]) if scored else None
    )
    return result
