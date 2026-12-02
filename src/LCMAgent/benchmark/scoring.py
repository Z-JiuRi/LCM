"""Benchmark score 子命令：完整性校验、64/8 频点离线评分缓存、敏感性与指标汇总。"""

import math
import statistics
from collections import Counter
from functools import lru_cache
from pathlib import Path

import numpy as np
import torch

from src.UniversalNet.dataloader.manifest import _open_csi

from ..bank.registry import Bank
from ..env.measurement import NC, NT, beam_from_csi, derive_seed, sample_noise
from .common import (
    INPUT_NOISE,
    PILOT_NOISE,
    PILOT_STEP,
    PRIVATE_D_FILENAME,
    SCHEMA_VERSION,
    SUSTAINED_REPORTS_N,
    atomic_output_dir,
    canonical_json,
    resolve_plan_dir,
    sha256_file,
    sha256_obj,
    verify_signed_json,
    write_json_exclusive,
)
from .runner import verify_batch_matches_plan
from .spatial import filter_d_25m


def _encode_bits(model, payload, batch_len: int) -> np.ndarray:
    cfg = model.config
    if payload.count_codes is None:
        return np.full(batch_len, cfg.quant_bits * cfg.code_dim, dtype=np.int64)
    clusters = payload.count_codes.cpu().numpy().astype(np.int64) + 1
    meta = (model.eg.angle_bins * model.eg.delay_bins - 1).bit_length() + cfg.phase_bits
    return (cfg.max_clusters - 1).bit_length() + clusters * (cfg.code_dim * cfg.quant_bits + meta)


class ProfileEvaluator:
    """对同一位置集合重用冻结带噪输入，缓存各模型在 64 频点与 8 导频频点上的逐位置得分。"""

    def __init__(self, bank: Bank, seed: int, freq_grid_hz: np.ndarray):
        self.bank = bank
        self.seed = int(seed)
        self.grid = np.asarray(freq_grid_hz, dtype=np.float64)
        self.ue_load = lru_cache(maxsize=8)(bank.load)
        self.bs_load = lru_cache(maxsize=8)(bank.load)
        self._input_cache: dict[tuple, dict] = {}
        self._score_cache: dict[tuple, dict] = {}

    def _prepare_inputs(
        self,
        cache_key: tuple,
        parcel_id: str,
        clean: np.ndarray,
        ue_ids: np.ndarray,
        delays: np.ndarray,
        opportunity,
    ) -> dict:
        if cache_key in self._input_cache:
            return self._input_cache[cache_key]
        restore = np.exp(-2j * np.pi * delays[:, None, None] * self.grid).astype(np.complex64)
        h = (clean[:, 0] + 1j * clean[:, 1]) * restore
        noise = np.stack(
            [
                sample_noise(
                    (NT, NC),
                    INPUT_NOISE,
                    derive_seed(self.seed, parcel_id, int(uid), 'input', 'ue', opportunity),
                )
                for uid in ue_ids.tolist()
            ]
        )
        measured = h + noise
        rms = np.sqrt(np.mean(np.abs(measured) ** 2, axis=(1, 2), keepdims=True))
        taps = np.fft.ifft(np.fft.ifftshift(measured, axes=-1), axis=-1)
        delay_hat = np.mean(np.abs(taps) ** 2, axis=1).argmax(axis=-1) / (
            NC * (self.grid[1] - self.grid[0])
        )
        alignment = np.exp(2j * np.pi * delay_hat[:, None, None] * self.grid).astype(np.complex64)
        aligned = (measured / rms) * alignment
        x = torch.from_numpy(np.stack((aligned.real, aligned.imag), axis=1))
        ref_energy = np.sum(np.abs(h).astype(np.float64) ** 2, axis=(1, 2))
        prepared = dict(h=h, rms=rms, alignment=alignment, x=x, ref_energy=ref_energy)
        self._input_cache[cache_key] = prepared
        return prepared

    @torch.inference_mode()
    def evaluate(
        self,
        slot_tag: str,
        parcel_id: str,
        local_rows: list[int],
        ue_ids: list[int],
        clean: np.ndarray,
        delays: np.ndarray,
        opportunity,
        profile_name: str,
    ) -> dict:
        input_key = (slot_tag, parcel_id, opportunity, tuple(local_rows))
        score_key = (*input_key, profile_name)
        if score_key in self._score_cache:
            return self._score_cache[score_key]

        prep = self._prepare_inputs(
            input_key,
            parcel_id,
            clean,
            np.asarray(ue_ids, dtype=np.int64),
            delays,
            opportunity,
        )
        ue_model = self.ue_load(profile_name)
        bs_model = self.bs_load(profile_name)
        payload = ue_model.encode_feedback(prep['x'])
        bits = _encode_bits(ue_model, payload, len(ue_ids))
        decoded_ri = bs_model.decode_feedback(payload).cpu().numpy()
        decoded = decoded_ri[:, 0] + 1j * decoded_ri[:, 1]

        reconstructed = decoded * prep['rms'] * prep['alignment'].conj()
        err_energy = np.sum(np.abs(reconstructed - prep['h']).astype(np.float64) ** 2, axis=(1, 2))
        ref_energy = prep['ref_energy']

        beam = beam_from_csi(decoded)
        power = np.abs(np.sum(prep['h'] * beam, axis=1).astype(np.complex128)) ** 2
        u64 = np.mean(np.log2(1.0 + power / PILOT_NOISE), axis=1, dtype=np.float64)
        u8 = np.mean(np.log2(1.0 + power[:, ::PILOT_STEP] / PILOT_NOISE), axis=1, dtype=np.float64)

        res = dict(
            profile=profile_name,
            version=self.bank.profiles[profile_name].identity,
            u64=u64,
            u8=u8,
            err_energy=err_energy,
            ref_energy=ref_energy,
            bits=bits,
            mean_u64=float(u64.mean()),
            mean_u8=float(u8.mean()),
            err_sum=float(err_energy.sum()),
            ref_sum=float(ref_energy.sum()),
            nmse_linear=float(err_energy.sum() / ref_energy.sum()),
            nmse_db=float(10.0 * math.log10(err_energy.sum() / ref_energy.sum())),
            total_bits=int(bits.sum()),
            mean_bits=float(bits.mean()),
        )
        self._score_cache[score_key] = res
        return res


def _select_preinstalled_prior(bank: Bank, supported: set[str], cap_bits: int) -> str | None:
    feasible = [
        bank.profiles[k]
        for k in supported
        if (b := bank.profiles[k].max_bits) is not None and b <= cap_bits
    ]
    if not feasible:
        return None
    best = min(feasible, key=lambda p: (p.val_nmse_db, p.max_bits, p.name))
    return best.name


def _select_fixed_opportunity_ref(
    bank: Bank, supported: set[str], entry_active: str, cap_bits: int, pair_cap_bits: int
) -> str | None:
    entry_bits = bank.profiles[entry_active].max_bits
    if entry_bits is None:
        return None
    feasible = [
        bank.profiles[k]
        for k in (supported - {entry_active})
        if (b := bank.profiles[k].max_bits) is not None
        and b <= cap_bits
        and (entry_bits + b) <= pair_cap_bits
    ]
    if not feasible:
        return None
    best = min(feasible, key=lambda p: (p.val_nmse_db, p.max_bits, p.name))
    return best.name


def _pair_feasible_models(
    bank: Bank, supported: set[str], entry_active: str, cap_bits: int, pair_cap_bits: int
) -> list[str]:
    names = set()
    entry_bits = bank.profiles[entry_active].max_bits
    if entry_bits is not None and entry_bits <= cap_bits:
        names.add(entry_active)
        for k in supported - {entry_active}:
            b = bank.profiles[k].max_bits
            if b is not None and b <= cap_bits and (entry_bits + b) <= pair_cap_bits:
                names.add(k)
    return sorted(names)


def _compute_hold_route_reference(
    initial_profile: str, stations: list[dict], bank: Bank, fallback: str
) -> list[str | None]:
    """计算共同 hold 参照在连续路线各站的真实在役版本（降档后预算恢复仍保持安全档）。"""
    cur: str | None = initial_profile
    seq: list[str | None] = []
    for st in stations:
        cap = int(st['cap_bits'])
        if cur is None or bank.profiles[cur].max_bits is None or bank.profiles[cur].max_bits > cap:
            fb_bits = bank.profiles[fallback].max_bits
            cur = fallback if (fb_bits is not None and fb_bits <= cap) else None
        seq.append(cur)
    return seq


def _count_short_term_switchbacks(events: list[dict]) -> int:
    """短期主动切回只计相邻两次主动确认的折返，遇强制降档或复核回退中断该序列。"""
    last_confirm: tuple[str, str] | None = None
    switchbacks = 0
    for ev in events:
        if ev.get('reason') in ('safe_fallback', 'no_safe_profile', 'context_rollback'):
            last_confirm = None
        decision = ev.get('decision')
        if decision == 'rollback':
            last_confirm = None
        elif decision == 'confirm':
            old_m = ev.get('peer')
            new_m = ev.get('active')
            if isinstance(old_m, str) and isinstance(new_m, str):
                if last_confirm == (new_m, old_m):
                    switchbacks += 1
                last_confirm = (old_m, new_m)
    return switchbacks


def _audit_run_against_plan(run: dict, public_plan: dict, expected_versions: dict) -> None:
    if run.get('public_plan_sha256') != public_plan['content_sha256']:
        raise ValueError(f"run {run.get('label')!r}: public_plan_sha256 mismatch")
    if run.get('profile_versions') != expected_versions:
        raise ValueError(f"run {run.get('label')!r}: model bank profile_versions mismatch")

    plan_eps = public_plan['episodes']
    run_eps = run.get('episodes')
    if not isinstance(run_eps, list) or len(run_eps) != len(plan_eps):
        raise ValueError(f"run {run.get('label')!r}: incomplete episode list")

    for pep, rep in zip(plan_eps, run_eps):
        if rep.get('episode_id') != pep['episode_id']:
            raise ValueError(
                f"run {run.get('label')!r}: episode order/id mismatch at {pep['episode_id']}"
            )
        p_stations = pep['stations']
        r_stations = rep.get('stations')
        if not isinstance(r_stations, list) or len(r_stations) != len(p_stations):
            raise ValueError(
                f"run {run.get('label')!r} ep {pep['episode_id']}: incomplete stations"
            )
        expected_win_total = sum(len(s['windows']) for s in p_stations)
        r_events = rep.get('events')
        if not isinstance(r_events, list) or len(r_events) != expected_win_total:
            raise ValueError(f"run {run.get('label')!r} ep {pep['episode_id']}: incomplete windows")

        cursor = 0
        for pst, rst in zip(p_stations, r_stations):
            if rst.get('parcel_id') != pst['parcel_id']:
                raise ValueError(f"run {run.get('label')!r}: station parcel_id mismatch")
            for pw in pst['windows']:
                ev = r_events[cursor]
                cursor += 1
                if (
                    ev.get('ue_indices') != pw['ue_ids']
                    or ev.get('local_rows') != pw['local_rows']
                    or ev.get('cap_bits') != pst['cap_bits']
                    or ev.get('pair_cap_bits') != pst['pair_cap_bits']
                ):
                    raise ValueError(
                        f"run {run.get('label')!r}: window rows or budget mismatch at w={cursor}"
                    )
                if ev.get('max_service_bits', 0) > pst['cap_bits']:
                    raise ValueError(
                        f"run {run.get('label')!r}: max_service_bits exceeded cap_bits"
                    )
                if ev.get('max_pair_bits', 0) > pst['pair_cap_bits']:
                    raise ValueError(
                        f"run {run.get('label')!r}: max_pair_bits exceeded pair_cap_bits"
                    )
                if pw['is_last_in_station'] and ev.get('purpose') == 'validate':
                    raise ValueError(
                        f"run {run.get('label')!r}: forbidden new validate on last window"
                    )
            last_ev = r_events[cursor - 1]
            if rst.get('exit_confirmed') != last_ev.get('confirmed_active'):
                raise ValueError(
                    f"run {run.get('label')!r}: unconfirmed trial promoted to exit_confirmed"
                )


def _summarize_d_pair(
    d_in: dict,
    d_out: dict,
    same_model: bool,
    mask: np.ndarray | None = None,
) -> dict:
    idx = slice(None) if mask is None else mask
    u64_in = d_in['u64'][idx]
    u64_out = d_out['u64'][idx]
    u8_in = d_in['u8'][idx]
    u8_out = d_out['u8'][idx]
    err_out = d_out['err_energy'][idx]
    ref_out = d_out['ref_energy'][idx]
    bits_out = d_out['bits'][idx]

    n = int(len(u64_out))
    if n == 0:
        return dict(count=0)

    mean_in = float(u64_in.mean())
    mean_out = float(u64_out.mean())
    gain_pct = 0.0 if same_model else float(100.0 * (mean_out / mean_in - 1.0))

    if same_model:
        deg_cnt = 0
        deg_2pct_cnt = 0
    else:
        deg_cnt = int(np.sum(u64_out < u64_in))
        rel_drop = (u64_out - u64_in) / np.maximum(u64_in, 1e-12)
        deg_2pct_cnt = int(np.sum(rel_drop < -0.02))

    sorted_u = np.sort(u64_out)
    p5 = float(np.quantile(sorted_u, 0.05))
    k10 = max(1, math.ceil(0.10 * n))
    worst_10pct = float(sorted_u[:k10].mean())
    err_sum = float(err_out.sum())
    ref_sum = float(ref_out.sum())

    return dict(
        count=n,
        utility_64_in=mean_in,
        utility_64_out=mean_out,
        utility_8_in=float(u8_in.mean()),
        utility_8_out=float(u8_out.mean()),
        gain_pct=gain_pct,
        error_energy_sum=err_sum,
        ref_energy_sum=ref_sum,
        nmse_linear=float(err_sum / ref_sum),
        nmse_db=float(10.0 * math.log10(err_sum / ref_sum)),
        degraded_count=deg_cnt,
        degraded_ratio=float(deg_cnt / n),
        degraded_gt_2pct_count=deg_2pct_cnt,
        degraded_gt_2pct_ratio=float(deg_2pct_cnt / n),
        p5_utility_64=p5,
        worst_10pct_count=k10,
        worst_10pct_utility_64=worst_10pct,
        total_bits=int(bits_out.sum()),
        mean_bits_per_report=float(bits_out.mean()),
    )


def _summarize_llm_diagnostics(run: dict) -> dict | None:
    llm = run.get('llm')
    if llm is None:
        return None
    # 按公开输入指纹统计首窗动作一致率与二次决策明细
    first_window_by_key: dict[str, list[str]] = {}
    second_decisions: list[dict] = []
    for ep in run['episodes']:
        ev_by_win = {e['index']: e for e in ep['events']}
        for prop in ep.get('proposals', []):
            act_repr = (
                f"propose:{','.join(prop['proposal'])}"
                if prop['proposal']
                else f"hold:{prop['status']}"
            )
            if prop['attempt'] == 1 and prop['window'] == 1:
                matching = [c for c in llm.get('calls', []) if c['window'] == prop['window']]
                key = (
                    matching[0]['key']
                    if len(matching) == 1
                    else sha256_obj(
                        dict(
                            active=prop['active'],
                            cands=prop['candidate_names'],
                            cap=ev_by_win[prop['window']]['cap_bits'],
                        )
                    )
                )
                first_window_by_key.setdefault(key, []).append(act_repr)
            elif prop['attempt'] > 1:
                prev_evs = [
                    e
                    for e in ep['events']
                    if e['index'] < prop['window']
                    and e['anonymous_region'] == prop['anonymous_region']
                    and e['purpose'] == 'validate'
                ]
                prev = prev_evs[-1] if prev_evs else None
                cur_ev = ev_by_win.get(prop['window'], {})
                second_decisions.append(
                    dict(
                        episode_id=ep['episode_id'],
                        window=prop['window'],
                        first_peer=None if prev is None else prev.get('peer'),
                        first_decision=None if prev is None else prev.get('decision'),
                        first_gain_low=None if prev is None else prev.get('gain_low'),
                        first_gain_high=None if prev is None else prev.get('gain_high'),
                        voluntary_stop=(prop['status'] == 'policy_hold'),
                        timeout_stop=(prop['status'] == 'policy_timeout'),
                        status=prop['status'],
                        proposal=prop['proposal'],
                        shadow_bits=cur_ev.get('shadow_bits', 0),
                        pilot_symbols=cur_ev.get('pilot_symbols', 0),
                    )
                )

    # 若为独立 60 题，直接用 llm['calls'] 中 attempt==1 & window==1 的真实请求 key 分组计算一致率
    by_true_key: dict[str, list[str]] = {}
    for c in llm.get('calls', []):
        if c.get('attempt') == 1 and c.get('window') == 1:
            action_tag = (
                f"propose:{','.join(c.get('proposed', []))}"
                if c.get('status') == 'ok' and c.get('proposed')
                else f"hold:{c.get('status')}"
            )
            by_true_key.setdefault(c['key'], []).append(action_tag)
    consistency_source = by_true_key if by_true_key else first_window_by_key
    fingerprint_consistency = {}
    for k, acts in sorted(consistency_source.items()):
        modal_act, modal_cnt = Counter(acts).most_common(1)[0]
        fingerprint_consistency[k] = dict(
            total_calls=len(acts),
            modal_action=modal_act,
            modal_count=modal_cnt,
            consistency_rate=float(modal_cnt / len(acts)),
            action_counts=dict(Counter(acts)),
        )

    latencies_s = sorted(
        float(c['latency_ms']) / 1000.0
        for c in llm.get('calls', [])
        if isinstance(c.get('latency_ms'), (int, float))
    )
    p50_s = float(np.quantile(latencies_s, 0.50)) if latencies_s else None
    p95_s = float(np.quantile(latencies_s, 0.95)) if latencies_s else None

    return dict(
        model=llm['model'],
        call_count=llm['call_count'],
        status_counts=llm['status_counts'],
        voluntary_hold_count=llm['voluntary_hold_count'],
        timeout_hold_count=llm['timeout_hold_count'],
        total_tokens=llm['total_tokens'],
        total_latency_s=llm['total_latency_s'],
        latency_p50_s=p50_s,
        latency_p95_s=p95_s,
        first_window_consistency=fingerprint_consistency,
        second_decisions=second_decisions,
    )


def score_benchmark(
    plan_arg: Path,
    bank_root: Path,
    run_paths: list[Path],
    out_dir: Path,
    *,
    data_override: Path | None = None,
) -> dict:
    if not run_paths:
        raise ValueError('score requires at least one --runs file')
    resolved_runs = [Path(p).resolve(strict=True) for p in run_paths]
    if len(set(resolved_runs)) != len(resolved_runs):
        raise ValueError('duplicate run file paths passed to --runs')
    if Path(out_dir).exists():
        raise FileExistsError(f'output directory already exists: {out_dir}')

    plan_dir, public_plan_path = resolve_plan_dir(plan_arg)
    private_d_path = plan_dir / PRIVATE_D_FILENAME
    if not private_d_path.is_file():
        raise FileNotFoundError(f'missing private D file for scoring: {private_d_path}')

    public_plan = verify_signed_json(public_plan_path, expected_kind='lcm_benchmark_public_plan')
    private_d = verify_signed_json(private_d_path, expected_kind='lcm_benchmark_private_d')
    if private_d.get('public_plan_sha256') != public_plan['content_sha256']:
        raise ValueError('private_d.json does not belong to public_plan.json (sha256 mismatch)')

    torch.set_num_threads(2)
    bank = Bank.discover(bank_root)
    supported = set(bank.profiles.keys())
    expected_versions = {k: bank.profiles[k].identity for k in sorted(supported)}
    bank_sha256 = sha256_obj(expected_versions)

    data_root, sidecars = verify_batch_matches_plan(public_plan, data_override)
    freq_grid = np.asarray(public_plan['data_binding']['frequency_grid_hz'], dtype=np.float64)
    if bank.frequency_grid_hz is None or not np.allclose(
        freq_grid, np.asarray(bank.frequency_grid_hz, dtype=np.float64), rtol=1e-8, atol=1e-8
    ):
        raise ValueError('model bank frequency grid does not match data batch')

    runs: list[dict] = []
    raw_runs = [
        verify_signed_json(rpath, expected_kind='lcm_benchmark_run') for rpath in resolved_runs
    ]
    label_counts = Counter(r.get('label') for r in raw_runs)
    seen_labels: set[str] = set()
    seen_run_hashes: set[str] = set()
    for run_obj in raw_runs:
        if run_obj['content_sha256'] in seen_run_hashes:
            raise ValueError('duplicate run content passed to --runs')
        seen_run_hashes.add(run_obj['content_sha256'])
        lbl = run_obj.get('label')
        if not isinstance(lbl, str) or not lbl.strip():
            raise ValueError(f'invalid run label {lbl!r}')
        if (
            label_counts[lbl] > 1
            and lbl == run_obj.get('policy')
            and run_obj.get('policy') == 'rule-hold'
            and run_obj.get('threshold_db') is not None
        ):
            lbl = f"rule-hold-{float(run_obj['threshold_db']):g}"
            run_obj = {**run_obj, 'label': lbl}
        if lbl in seen_labels:
            raise ValueError(
                f'duplicate run label {lbl!r} across --runs (use --label to distinguish)'
            )
        seen_labels.add(lbl)
        _audit_run_against_plan(run_obj, public_plan, expected_versions)
        runs.append(run_obj)

    csi_arrays: dict[str, np.ndarray] = {}
    for pid, sc in sidecars.items():
        csi_file = data_root / 'parcels' / pid / 'csi.npy'
        csi_arrays[pid] = _open_csi(csi_file, (sc['total_rows'], 2, NT, NC), csi_file)

    seed = int(public_plan['seed'])
    fallback = public_plan['fallback']
    evaluator = ProfileEvaluator(bank, seed, freq_grid)
    d_needed_profiles: dict[str, set[str]] = {pid: set() for pid in sidecars}

    def eval_d(pid: str, prof: str) -> dict:
        d_info = private_d['parcels'][pid]
        if not d_info['d_available']:
            raise ValueError(f'{pid}: D is not available')
        d_needed_profiles[pid].add(prof)
        d_rows = d_info['local_rows']
        d_uids = d_info['ue_ids']
        sc = sidecars[pid]
        clean = np.asarray(csi_arrays[pid][d_rows])
        delays = sc['delays'][d_rows]
        return evaluator.evaluate('D', pid, d_rows, d_uids, clean, delays, 'D', prof)

    def eval_online_window(ev: dict) -> dict:
        pid = ev['region']
        sc = sidecars[pid]
        w_rows = ev['local_rows']
        w_uids = ev['ue_indices']
        clean = np.asarray(csi_arrays[pid][w_rows])
        delays = sc['delays'][w_rows]
        res = evaluator.evaluate(
            'AC',
            pid,
            w_rows,
            w_uids,
            clean,
            delays,
            int(ev['window'] if 'window' in ev else ev['index']),
            ev['active'],
        )
        if res['total_bits'] != ev['service_bits']:
            raise ValueError(
                f"{pid} w={ev['index']}: replayed bits {res['total_bits']} != {ev['service_bits']}"
            )
        if ev.get('online_nmse_linear') is not None and not math.isclose(
            res['nmse_linear'], float(ev['online_nmse_linear']), rel_tol=1e-4, abs_tol=1e-6
        ):
            raise ValueError(
                f"{pid} w={ev['index']}: replayed nmse "
                f"{res['nmse_linear']} != {ev['online_nmse_linear']}"
            )
        return res

    scored_runs: dict[str, dict] = {}
    for run_obj in runs:
        lbl = run_obj['label']
        ep_summaries: list[dict] = []

        for pep, rep in zip(public_plan['episodes'], run_obj['episodes']):
            is_route = bool(pep['is_route'])
            events = rep['events']

            # 先对每个在线窗口重放真实在役模型的 64/8 频点服务质量
            ac_by_station: dict[int, list[dict]] = {}
            for ev in events:
                st_idx = int(ev['station_index'])
                if ev['active'] is not None:
                    w_res = eval_online_window(ev)
                    ac_by_station.setdefault(st_idx, []).append(w_res)
                else:
                    ac_by_station.setdefault(st_idx, [])

            hold_ref_seq = _compute_hold_route_reference(
                rep['initial_profile'], pep['stations'], bank, fallback
            )

            # 若为路线，全线在线采样点用于跨区 25m 敏感性；若为单站题，则用本站实际在线点（48点）
            if is_route:
                route_online_xy_list = []
                for ev in events:
                    sc = sidecars[ev['region']]
                    route_online_xy_list.append(sc['positions'][ev['local_rows'], :2])
                route_online_xy = (
                    np.concatenate(route_online_xy_list, axis=0)
                    if route_online_xy_list
                    else np.zeros((0, 2), dtype=np.float64)
                )
            else:
                route_online_xy = None

            station_scores: list[dict] = []
            for s_pos, (pst, rst) in enumerate(zip(pep['stations'], rep['stations'])):
                st_idx = int(pst['station_index'])
                pid = pst['parcel_id']
                cap_bits = int(pst['cap_bits'])
                pair_cap_bits = int(pst['pair_cap_bits'])
                st_events = [e for e in events if int(e['station_index']) == st_idx]

                ac_wins = ac_by_station.get(st_idx, [])
                ac_u64 = float(statistics.mean(w['mean_u64'] for w in ac_wins)) if ac_wins else None
                ac_u8 = float(statistics.mean(w['mean_u8'] for w in ac_wins)) if ac_wins else None
                ac_err = sum(w['err_sum'] for w in ac_wins)
                ac_ref = sum(w['ref_sum'] for w in ac_wins)
                ac_nmse_db = float(10.0 * math.log10(ac_err / ac_ref)) if ac_ref > 0 else None

                st_service_bits = sum(int(e['service_bits']) for e in st_events)
                st_shadow_bits = sum(int(e['shadow_bits']) for e in st_events)
                st_pilots = sum(int(e['pilot_symbols']) for e in st_events)
                st_monitor_pilots = sum(int(e.get('monitor_pilot_symbols', 0)) for e in st_events)
                st_stale_dropped = sum(int(e.get('stale_reports_dropped', 0)) for e in st_events)
                st_validations = sum(1 for e in st_events if e['purpose'] == 'validate')
                st_confirms = sum(1 for e in st_events if e['decision'] == 'confirm')
                st_rollbacks = sum(1 for e in st_events if e['decision'] == 'rollback')
                st_rejects = sum(1 for e in st_events if e['decision'] == 'reject')
                st_inconclusives = sum(1 for e in st_events if e['decision'] == 'inconclusive')
                st_forced_fallbacks = sum(
                    1 for e in st_events if e.get('reason') == 'safe_fallback'
                )
                st_usable_intervals = sum(
                    1
                    for e in st_events
                    if e['purpose'] in ('validate', 'postcheck')
                    and e.get('gain_low') is not None
                    and e.get('gain_high') is not None
                )

                m_in = rst['entry_active']
                m_out = rst['exit_confirmed']
                hold_ref_m = hold_ref_seq[s_pos]
                d_info = private_d['parcels'][pid]

                d_block_summary = None
                sens_25m_summary = None
                refs_summary = None
                sustained_bits = None

                if d_info['d_available'] and m_in is not None and m_out is not None:
                    d_in = eval_d(pid, m_in)
                    d_out = eval_d(pid, m_out)
                    d_block_summary = _summarize_d_pair(d_in, d_out, same_model=(m_out == m_in))

                    pre_prior_m = _select_preinstalled_prior(bank, supported, cap_bits)
                    opp_ref_m = _select_fixed_opportunity_ref(
                        bank, supported, m_in, cap_bits, pair_cap_bits
                    )
                    feasible_d_models = _pair_feasible_models(
                        bank, supported, m_in, cap_bits, pair_cap_bits
                    )
                    hindsight_scores = {m: eval_d(pid, m)['mean_u64'] for m in feasible_d_models}
                    hindsight_best_m = max(
                        hindsight_scores, key=lambda m: (hindsight_scores[m], m == m_in, m)
                    )
                    hindsight_best_u = hindsight_scores[hindsight_best_m]

                    pre_prior_u = eval_d(pid, pre_prior_m)['mean_u64'] if pre_prior_m else None
                    opp_ref_u = eval_d(pid, opp_ref_m)['mean_u64'] if opp_ref_m else None
                    opp_ref_gain_pct = (
                        float(100.0 * (opp_ref_u / d_in['mean_u64'] - 1.0))
                        if opp_ref_u is not None
                        else None
                    )
                    opportunity_observed = bool(
                        opp_ref_gain_pct is not None and opp_ref_gain_pct > 2.0
                    )
                    opportunity_missed = bool(
                        opportunity_observed and d_block_summary['gain_pct'] <= 2.0
                    )
                    confirmed_switch = st_confirms > 0 and (m_out != m_in)
                    harmful_confirm = bool(confirmed_switch and d_block_summary['gain_pct'] < -2.0)

                    hold_ref_u = (
                        eval_d(pid, hold_ref_m)['mean_u64'] if hold_ref_m is not None else None
                    )
                    vs_hold_pct = (
                        0.0
                        if hold_ref_m == m_out
                        else float(100.0 * (d_out['mean_u64'] / hold_ref_u - 1.0))
                        if hold_ref_u is not None
                        else None
                    )

                    refs_summary = dict(
                        preinstalled_prior_model=pre_prior_m,
                        preinstalled_prior_utility_64=pre_prior_u,
                        fixed_opportunity_ref_model=opp_ref_m,
                        fixed_opportunity_ref_utility_64=opp_ref_u,
                        fixed_opportunity_ref_gain_pct=opp_ref_gain_pct,
                        opportunity_observed=opportunity_observed,
                        opportunity_missed=opportunity_missed,
                        confirmed_switch=confirmed_switch,
                        harmful_confirm=harmful_confirm,
                        hindsight_best_model=hindsight_best_m,
                        hindsight_best_utility_64=hindsight_best_u,
                        hindsight_max_gain_pct=float(
                            100.0 * (hindsight_best_u / d_in['mean_u64'] - 1.0)
                        ),
                        hold_ref_model=hold_ref_m,
                        hold_ref_utility_64=hold_ref_u,
                        diff_vs_hold_pct=vs_hold_pct,
                    )

                    sustained_bits = {
                        str(n_rep): float(
                            st_service_bits
                            + st_shadow_bits
                            + n_rep * d_block_summary['mean_bits_per_report']
                        )
                        for n_rep in SUSTAINED_REPORTS_N
                    }

                    # 25 m 距离敏感性
                    d_xy = np.asarray(d_info['positions_xy'], dtype=np.float64)
                    if is_route:
                        on_xy = route_online_xy
                    else:
                        sc = sidecars[pid]
                        st_rows = [r for e in st_events for r in e['local_rows']]
                        on_xy = sc['positions'][st_rows, :2]
                    f25 = filter_d_25m(d_xy, on_xy)
                    mask_arr = np.asarray(f25['mask'], dtype=bool)
                    sens_pair = (
                        _summarize_d_pair(d_in, d_out, same_model=(m_out == m_in), mask=mask_arr)
                        if f25['retained_points'] > 0
                        else None
                    )
                    sens_25m_summary = dict(
                        retained_points=f25['retained_points'],
                        total_d_points=int(len(d_xy)),
                        retained_blocks=f25['retained_blocks'],
                        sparse=f25['sparse'],
                        min_cross_distance_m=f25['min_cross_distance_m'],
                        metrics=sens_pair,
                    )

                station_scores.append(
                    dict(
                        station_index=st_idx,
                        parcel_code=pst['parcel_code'],
                        parcel_id=pid,
                        d_available=bool(d_info['d_available']),
                        transit_m=pst['transit_m'],
                        is_long_segment=bool(pst['is_long_segment']),
                        cap_bits=cap_bits,
                        pair_cap_bits=pair_cap_bits,
                        entry_active=m_in,
                        exit_confirmed=m_out,
                        ac_utility_64=ac_u64,
                        ac_utility_8=ac_u8,
                        ac_nmse_db=ac_nmse_db,
                        ac_err_energy_sum=float(ac_err),
                        ac_ref_energy_sum=float(ac_ref),
                        costs=dict(
                            window_count=len(st_events),
                            usable_interval_windows=st_usable_intervals,
                            service_bits=st_service_bits,
                            shadow_bits=st_shadow_bits,
                            pilot_symbols=st_pilots,
                            monitor_pilot_symbols=st_monitor_pilots,
                            stale_reports_dropped=st_stale_dropped,
                            validations=st_validations,
                            confirms=st_confirms,
                            rollbacks=st_rollbacks,
                            rejects=st_rejects,
                            inconclusives=st_inconclusives,
                            forced_fallbacks=st_forced_fallbacks,
                            sustained_total_bits=sustained_bits,
                        ),
                        d_metrics=d_block_summary,
                        references=refs_summary,
                        sensitivity_25m=sens_25m_summary,
                    )
                )

            # 路线级切片汇总（短段/长段/route9 后七站/短期切回）
            route_summary = None
            if is_route:
                d_valid_sts = [s for s in station_scores if s['d_metrics'] is not None]
                short_sts = [
                    s for s in d_valid_sts if s['station_index'] > 1 and not s['is_long_segment']
                ]
                long_sts = [
                    s for s in d_valid_sts if s['station_index'] > 1 and s['is_long_segment']
                ]
                last7_sts = (
                    [s for s in d_valid_sts if s['station_index'] >= 3]
                    if public_plan['suite'] == 'route9' and len(station_scores) == 9
                    else []
                )
                non_sparse_25m = [
                    s
                    for s in station_scores
                    if s['sensitivity_25m'] is not None
                    and not s['sensitivity_25m']['sparse']
                    and s['sensitivity_25m']['metrics'] is not None
                ]

                def _slice_stats(items: list[dict]) -> dict | None:
                    if not items:
                        return None
                    return dict(
                        station_count=len(items),
                        mean_d_utility_64=float(
                            statistics.mean(x['d_metrics']['utility_64_out'] for x in items)
                        ),
                        mean_hold_ref_utility_64=float(
                            statistics.mean(x['references']['hold_ref_utility_64'] for x in items)
                        ),
                        mean_diff_vs_hold_pct=float(
                            statistics.mean(x['references']['diff_vs_hold_pct'] for x in items)
                        ),
                        validations=sum(x['costs']['validations'] for x in items),
                        confirms=sum(x['costs']['confirms'] for x in items),
                        shadow_bits=sum(x['costs']['shadow_bits'] for x in items),
                    )

                route_summary = dict(
                    station_count=len(station_scores),
                    short_term_switchbacks=_count_short_term_switchbacks(events),
                    total_service_bits=sum(s['costs']['service_bits'] for s in station_scores),
                    total_shadow_bits=sum(s['costs']['shadow_bits'] for s in station_scores),
                    total_pilot_symbols=sum(s['costs']['pilot_symbols'] for s in station_scores),
                    total_validations=sum(s['costs']['validations'] for s in station_scores),
                    total_confirms=sum(s['costs']['confirms'] for s in station_scores),
                    total_rollbacks=sum(s['costs']['rollbacks'] for s in station_scores),
                    total_forced_fallbacks=sum(
                        s['costs']['forced_fallbacks'] for s in station_scores
                    ),
                    mean_ac_utility_64=(
                        float(
                            statistics.mean(
                                s['ac_utility_64']
                                for s in station_scores
                                if s['ac_utility_64'] is not None
                            )
                        )
                        if any(s['ac_utility_64'] is not None for s in station_scores)
                        else None
                    ),
                    all_stations=_slice_stats(d_valid_sts),
                    short_transitions_le_100m=_slice_stats(short_sts),
                    long_transitions_gt_100m=_slice_stats(long_sts),
                    route9_last7_le_30m=_slice_stats(last7_sts),
                    sensitivity_25m_valid_stations=dict(
                        valid_station_count=len(non_sparse_25m),
                        total_station_count=len(station_scores),
                        mean_d_utility_64=(
                            float(
                                statistics.mean(
                                    s['sensitivity_25m']['metrics']['utility_64_out']
                                    for s in non_sparse_25m
                                )
                            )
                            if non_sparse_25m
                            else None
                        ),
                    ),
                )

            ep_summaries.append(
                dict(
                    episode_id=pep['episode_id'],
                    condition=pep['condition'],
                    b_start_group=pep.get('b_start_group'),
                    start_tag=pep.get('start_tag'),
                    category=pep['category'],
                    is_route=is_route,
                    initial_profile=rep['initial_profile'],
                    final_confirmed=rep['final_confirmed'],
                    stations=station_scores,
                    route_summary=route_summary,
                )
            )

        # 若为受控独立题套件（controlled / dev），生成按 A, B, B-EG4, B-EG1, C 的等权分组汇总
        condition_summaries = {}
        if public_plan['suite'] in ('controlled', 'dev'):
            controlled_eps = [e for e in ep_summaries if e['category'] == 'controlled']
            groups = {
                'A': [e for e in controlled_eps if e['condition'] == 'A'],
                'B': [e for e in controlled_eps if e['condition'] == 'B'],
                'B_eg4': [
                    e
                    for e in controlled_eps
                    if e['condition'] == 'B' and e['b_start_group'] == 'csinet_plus-eg-q04'
                ],
                'B_eg1': [
                    e
                    for e in controlled_eps
                    if e['condition'] == 'B' and e['b_start_group'] == 'crnet-eg-q01'
                ],
                'C': [e for e in controlled_eps if e['condition'] == 'C'],
            }
            for gname, geps in groups.items():
                if not geps:
                    continue
                sts = [e['stations'][0] for e in geps if e['stations'][0]['d_metrics'] is not None]
                if not sts:
                    continue
                opp_num = sum(1 for s in sts if s['references']['opportunity_missed'])
                opp_den = sum(1 for s in sts if s['references']['opportunity_observed'])
                harm_num = sum(1 for s in sts if s['references']['harmful_confirm'])
                harm_den = sum(1 for s in sts if s['references']['confirmed_switch'])
                non_sparse = [
                    s
                    for s in sts
                    if s['sensitivity_25m'] is not None
                    and not s['sensitivity_25m']['sparse']
                    and s['sensitivity_25m']['metrics'] is not None
                ]
                tot_err = sum(s['d_metrics']['error_energy_sum'] for s in sts)
                tot_ref = sum(s['d_metrics']['ref_energy_sum'] for s in sts)
                condition_summaries[gname] = dict(
                    episode_count=len(sts),
                    mean_d_utility_64=float(
                        statistics.mean(s['d_metrics']['utility_64_out'] for s in sts)
                    ),
                    mean_d_utility_8=float(
                        statistics.mean(s['d_metrics']['utility_8_out'] for s in sts)
                    ),
                    mean_gain_pct=float(statistics.mean(s['d_metrics']['gain_pct'] for s in sts)),
                    pooled_d_nmse_db=float(10.0 * math.log10(tot_err / tot_ref)),
                    mean_parcel_d_nmse_db=float(
                        statistics.mean(s['d_metrics']['nmse_db'] for s in sts)
                    ),
                    mean_ac_utility_64=float(statistics.mean(s['ac_utility_64'] for s in sts)),
                    mean_degraded_ratio=float(
                        statistics.mean(s['d_metrics']['degraded_ratio'] for s in sts)
                    ),
                    mean_degraded_gt_2pct_ratio=float(
                        statistics.mean(s['d_metrics']['degraded_gt_2pct_ratio'] for s in sts)
                    ),
                    mean_p5_utility_64=float(
                        statistics.mean(s['d_metrics']['p5_utility_64'] for s in sts)
                    ),
                    mean_worst_10pct_utility_64=float(
                        statistics.mean(s['d_metrics']['worst_10pct_utility_64'] for s in sts)
                    ),
                    opportunity_missed_count=opp_num,
                    opportunity_observed_count=opp_den,
                    opportunity_miss_rate=(float(opp_num / opp_den) if opp_den > 0 else None),
                    harmful_confirm_count=harm_num,
                    confirmed_switch_count=harm_den,
                    harmful_confirm_rate=(float(harm_num / harm_den) if harm_den > 0 else None),
                    preinstalled_prior_mean_utility_64=float(
                        statistics.mean(
                            s['references']['preinstalled_prior_utility_64'] for s in sts
                        )
                    ),
                    hindsight_d_max_mean_utility_64=float(
                        statistics.mean(s['references']['hindsight_best_utility_64'] for s in sts)
                    ),
                    total_service_bits=sum(s['costs']['service_bits'] for s in sts),
                    total_shadow_bits=sum(s['costs']['shadow_bits'] for s in sts),
                    mean_shadow_bits_per_episode=float(
                        statistics.mean(s['costs']['shadow_bits'] for s in sts)
                    ),
                    total_pilot_symbols=sum(s['costs']['pilot_symbols'] for s in sts),
                    total_validations=sum(s['costs']['validations'] for s in sts),
                    total_confirms=sum(s['costs']['confirms'] for s in sts),
                    total_rollbacks=sum(s['costs']['rollbacks'] for s in sts),
                    mean_d_bits_per_report=float(
                        statistics.mean(s['d_metrics']['mean_bits_per_report'] for s in sts)
                    ),
                    mean_sustained_total_bits={
                        str(n_rep): float(
                            statistics.mean(
                                s['costs']['sustained_total_bits'][str(n_rep)] for s in sts
                            )
                        )
                        for n_rep in SUSTAINED_REPORTS_N
                    },
                    sensitivity_25m_valid_coverage=dict(
                        valid_parcel_count=len(non_sparse),
                        total_parcel_count=len(sts),
                        mean_d_utility_64=(
                            float(
                                statistics.mean(
                                    s['sensitivity_25m']['metrics']['utility_64_out']
                                    for s in non_sparse
                                )
                            )
                            if non_sparse
                            else None
                        ),
                        mean_gain_pct=(
                            float(
                                statistics.mean(
                                    s['sensitivity_25m']['metrics']['gain_pct'] for s in non_sparse
                                )
                            )
                            if non_sparse
                            else None
                        ),
                    ),
                )

        # 提取开发集 C 场景首次验证测量精度特征（供 calibrate 直接读取）
        c_first_probes = []
        if public_plan['suite'] in ('controlled', 'dev'):
            for pep, rep in zip(public_plan['episodes'], run_obj['episodes']):
                if pep['condition'] != 'C':
                    continue
                first_vals = [e for e in rep['events'] if e['purpose'] == 'validate']
                if first_vals:
                    fv = first_vals[0]
                    lo, hi = fv.get('gain_low'), fv.get('gain_high')
                    usable = lo is not None and hi is not None
                    c_first_probes.append(
                        dict(
                            episode_id=pep['episode_id'],
                            parcel_code=pep['stations'][0]['parcel_code'],
                            peer=fv.get('peer'),
                            decision=fv.get('decision'),
                            spatial_blocks=fv.get('spatial_blocks'),
                            usable=usable,
                            gain_low=lo,
                            gain_high=hi,
                            width=(float(hi - lo) if usable else None),
                            straddles_2pct=bool(usable and lo <= 0.02 < hi),
                        )
                    )

        scored_runs[lbl] = dict(
            label=lbl,
            policy=run_obj['policy'],
            threshold_db=run_obj.get('threshold_db'),
            mask_intervals=bool(run_obj.get('mask_intervals', False)),
            run_sha256=run_obj['content_sha256'],
            condition_summaries=condition_summaries,
            episodes=ep_summaries,
            c_first_probes=c_first_probes,
            llm_diagnostics=_summarize_llm_diagnostics(run_obj),
        )

    with atomic_output_dir(out_dir) as staging:
        d_pos_path = staging / 'd_positions.jsonl'
        with d_pos_path.open('x', encoding='utf-8') as df:
            for pid in sorted(d_needed_profiles):
                if not private_d['parcels'][pid]['d_available']:
                    continue
                d_info = private_d['parcels'][pid]
                for prof in sorted(d_needed_profiles[pid]):
                    ev_res = eval_d(pid, prof)
                    rec = dict(
                        parcel_id=pid,
                        parcel_code=d_info['parcel_code'],
                        profile=prof,
                        version=ev_res['version'],
                        local_rows=d_info['local_rows'],
                        ue_ids=d_info['ue_ids'],
                        utility_64=[float(x) for x in ev_res['u64'].tolist()],
                        utility_8=[float(x) for x in ev_res['u8'].tolist()],
                        error_energy=[float(x) for x in ev_res['err_energy'].tolist()],
                        ref_energy=[float(x) for x in ev_res['ref_energy'].tolist()],
                        bits=[int(x) for x in ev_res['bits'].tolist()],
                        error_energy_sum=ev_res['err_sum'],
                        ref_energy_sum=ev_res['ref_sum'],
                        mean_utility_64=ev_res['mean_u64'],
                        mean_utility_8=ev_res['mean_u8'],
                        total_bits=ev_res['total_bits'],
                    )
                    df.write(canonical_json(rec) + '\n')

        d_positions_sha256 = sha256_file(d_pos_path)
        bundle = dict(
            artifact_kind='lcm_benchmark_scores',
            schema_version=SCHEMA_VERSION,
            suite=public_plan['suite'],
            is_formal=bool(public_plan['is_formal']),
            seed=seed,
            public_plan_sha256=public_plan['content_sha256'],
            private_d_sha256=private_d['content_sha256'],
            bank_sha256=bank_sha256,
            profile_versions=expected_versions,
            d_positions_file='d_positions.jsonl',
            d_positions_sha256=d_positions_sha256,
            run_labels=sorted(scored_runs.keys()),
            runs=scored_runs,
        )
        write_json_exclusive(staging / 'bundle.json', bundle, sign=True)

    return dict(
        scores_dir=str(out_dir),
        suite=public_plan['suite'],
        runs=sorted(scored_runs.keys()),
        d_profiles_evaluated=sum(len(v) for v in d_needed_profiles.values()),
    )
