"""Benchmark run 子命令：在不读取私有 D 的前提下执行单策略在线会话并记录完整轨迹。"""

from collections import Counter
from dataclasses import asdict, replace
from math import isfinite
from pathlib import Path

import numpy as np
import torch

from src.UniversalNet.dataloader.manifest import _open_csi

from ..bank.registry import Bank
from ..engine.session import Rules, Session
from ..env.measurement import NC, NT, derive_seed
from ..env.replay import ReplayRadio
from ..policies.base import Candidate, PolicyUnavailable
from ..policies.llm import DEFAULT_ENV, PROMPT, Config, fingerprint
from .common import (
    BLOCK_M,
    INPUT_NOISE,
    MIN_BLOCKS,
    MIN_USERS,
    PILOT_NOISE,
    SCHEMA_VERSION,
    inspect_batch_grid,
    load_parcel_sidecar,
    resolve_plan_dir,
    sha256_file,
    sha256_obj,
    verify_signed_json,
    write_json_exclusive,
)
from .policies import (
    POLICY_NAMES,
    BenchmarkContext,
    BenchmarkLLMPolicy,
    HoldPolicy,
    OneShotEGPolicy,
    RuleAdapterPolicy,
    ThresholdRulePolicy,
    card_to_dict,
    make_candidate_card,
)


class BenchmarkSession(Session):
    """继承公共 Session，增加显式初始在役版本、统一匿名站标识、在役卡公开透传与末窗禁新验证守卫。"""

    def __init__(
        self,
        profiles,
        fallback: str,
        supported,
        rules: Rules,
        *,
        policy,
        adaptive: bool,
        initial_active: str,
        mask_intervals: bool = False,
    ):
        super().__init__(profiles, fallback, supported, rules, policy=policy, adaptive=adaptive)
        if initial_active not in self.supported or profiles[initial_active].max_bits is None:
            raise ValueError(f'invalid initial_active profile: {initial_active!r}')
        self._activate(initial_active)
        self.mask_intervals = bool(mask_intervals)
        self._anon_map: dict[str, str] = {}
        self._forbid_new_validate = False
        self.proposal_logs: list[dict] = []

    def anon_region(self, region: str) -> str:
        if region not in self._anon_map:
            self._anon_map[region] = f'region-{len(self._anon_map) + 1}'
        return self._anon_map[region]

    def _shortlist(self, feasible, context):
        if self._forbid_new_validate:
            return [], 'last_window_no_validate'
        remaining = context.pair_cap_bits - self.profiles[self.active].max_bits
        candidates: list[Candidate] = []
        for name in sorted(feasible - {self.active} - self.tried):
            card = self.profiles[name]
            if card.max_bits <= remaining and (self.active, name) not in self.failed_pairs:
                candidates.append(make_candidate_card(card))
        if not candidates:
            return [], 'no_probe_candidate'

        active_card = make_candidate_card(self.profiles[self.active])
        anon_reg = self.anon_region(context.region)
        anon_hist = tuple(
            replace(
                obs,
                region=self.anon_region(obs.region),
                gain_low=None if self.mask_intervals else obs.gain_low,
                gain_high=None if self.mask_intervals else obs.gain_high,
            )
            for obs in context.history
        )
        bm_ctx = BenchmarkContext(
            window=context.window,
            region=anon_reg,
            trigger=context.trigger,
            active=context.active,
            active_card=active_card,
            cap_bits=context.cap_bits,
            pair_cap_bits=context.pair_cap_bits,
            limit=context.limit,
            remaining_probes=context.remaining_probes,
            history=anon_hist,
            attempt=context.attempt,
            attempt_limit=context.attempt_limit,
        )
        log_entry = dict(
            window=bm_ctx.window,
            anonymous_region=anon_reg,
            trigger=bm_ctx.trigger,
            attempt=bm_ctx.attempt,
            attempt_limit=bm_ctx.attempt_limit,
            remaining_probes=bm_ctx.remaining_probes,
            active=bm_ctx.active,
            active_card=card_to_dict(active_card),
            candidate_names=[c.name for c in candidates],
            proposal=[],
            status='ok',
        )
        try:
            proposal = self.policy.shortlist(bm_ctx, tuple(candidates))
        except TimeoutError:
            log_entry['status'] = 'policy_timeout'
            self.proposal_logs.append(log_entry)
            return [], 'policy_timeout'
        except PolicyUnavailable as exc:
            log_entry['status'] = exc.reason
            self.proposal_logs.append(log_entry)
            return [], exc.reason

        allowed = {c.name for c in candidates}
        if (
            not isinstance(proposal, tuple)
            or len(proposal) > context.limit
            or any(type(name) is not str or name not in allowed for name in proposal)
            or len(set(proposal)) != len(proposal)
        ):
            log_entry['status'] = 'invalid_proposal'
            self.proposal_logs.append(log_entry)
            return [], 'invalid_proposal'

        log_entry['proposal'] = list(proposal)
        if not proposal:
            log_entry['status'] = 'policy_hold'
        self.proposal_logs.append(log_entry)
        return list(proposal), 'policy_hold' if not proposal else None

    def begin_window(
        self,
        region: str,
        cap: int,
        pair_cap: int,
        *,
        ack=None,
        link_bad: bool = False,
        is_last_in_station: bool = False,
    ):
        self._forbid_new_validate = bool(is_last_in_station)
        if self._forbid_new_validate:
            self.queue.clear()
        try:
            return super().begin(region, cap, pair_cap, ack=ack, link_bad=link_bad)
        finally:
            self._forbid_new_validate = False


def verify_batch_matches_plan(
    plan: dict, data_root_override: Path | None = None
) -> tuple[Path, dict]:
    binding = plan['data_binding']
    data_root = (
        Path(data_root_override).resolve(strict=True)
        if data_root_override is not None
        else Path(binding['data_root']).resolve(strict=True)
    )
    _, freq_sha = inspect_batch_grid(data_root)
    if freq_sha != binding['frequency_grid_sha256']:
        raise ValueError(f'{data_root}: association.npz frequency grid does not match frozen plan')
    sidecars: dict[str, dict] = {}
    for pid, expected in binding['parcels'].items():
        sc = load_parcel_sidecar(data_root, pid)
        if sc['sidecar_sha256'] != expected['sidecar_sha256']:
            raise ValueError(
                f'{pid}: ue.npz sidecar digest changed since prepare (plan binding mismatch)'
            )
        sidecars[pid] = sc
    return data_root, sidecars


def resolve_initial_profile(episode: dict, bank: Bank, supported: frozenset[str], seed: int) -> str:
    mode = episode['initial_mode']
    if mode == 'fixed':
        prof = episode['initial_profile']
        if prof not in supported or bank.profiles[prof].max_bits is None:
            raise ValueError(f'initial profile {prof!r} missing from supported quantized bank')
        return prof
    if mode == 'random_feasible':
        first_cap = int(episode['stations'][0]['cap_bits'])
        pool = sorted(
            name
            for name in supported
            if (bits := bank.profiles[name].max_bits) is not None and bits <= first_cap
        )
        if not pool:
            raise ValueError(
                f'no supported quantized profile fits first-station cap_bits={first_cap}'
            )
        stream_id = episode.get('random_stream_id') or episode['episode_id']
        rng = np.random.default_rng(
            derive_seed(seed, stream_id, 0, 'initial_profile', 'benchmark', 0)
        )
        return pool[int(rng.integers(0, len(pool)))]
    raise ValueError(f'unknown initial_mode: {mode!r}')


def _instantiate_policy(
    policy_name: str,
    *,
    threshold: float | None,
    llm_policy: BenchmarkLLMPolicy | None,
) -> tuple[object, bool]:
    if policy_name == 'hold':
        return HoldPolicy(), False
    if policy_name == 'one-eg':
        return OneShotEGPolicy(), True
    if policy_name == 'rule':
        return RuleAdapterPolicy(), False
    if policy_name == 'rule-adaptive':
        return RuleAdapterPolicy(), True
    if policy_name == 'rule-hold':
        if threshold is None or not isfinite(threshold):
            raise ValueError('--policy rule-hold requires a finite --threshold (e.g. 0, 0.5, 1.0)')
        return ThresholdRulePolicy(threshold), True
    if policy_name in ('llm-live', 'llm-replay'):
        if llm_policy is None:
            raise ValueError('internal error: missing BenchmarkLLMPolicy instance')
        return llm_policy, True
    raise ValueError(f'unsupported policy {policy_name!r}; expected one of {POLICY_NAMES}')


def run_benchmark(
    plan_arg: Path,
    bank_root: Path,
    policy_name: str,
    out_path: Path,
    *,
    threshold: float | None = None,
    label: str | None = None,
    trace_path: Path | None = None,
    env_file: Path | None = None,
    mask_intervals: bool = False,
    data_override: Path | None = None,
) -> dict:
    if policy_name == 'llm':
        policy_name = (
            'llm-live'
            if (env_file is not None or trace_path is None or not Path(trace_path).exists())
            else 'llm-replay'
        )
    if policy_name not in POLICY_NAMES:
        raise ValueError(f'unknown policy {policy_name!r}')
    if policy_name != 'rule-hold' and threshold is not None:
        raise ValueError('--threshold applies only to --policy rule-hold')
    if policy_name == 'rule-hold' and (
        threshold is None or not isfinite(threshold) or threshold < 0
    ):
        raise ValueError('--policy rule-hold requires a nonnegative finite --threshold')

    out_path = Path(out_path)
    if out_path.exists():
        raise FileExistsError(f'output already exists: {out_path}')

    _, public_plan_path = resolve_plan_dir(plan_arg)
    plan = verify_signed_json(public_plan_path, expected_kind='lcm_benchmark_public_plan')
    is_formal = bool(plan['is_formal'])
    if mask_intervals and is_formal:
        raise ValueError(
            '--mask-intervals is a development ablation and forbidden on formal suites'
        )

    is_llm = policy_name in ('llm-live', 'llm-replay')
    if not is_llm and (trace_path is not None or env_file is not None):
        raise ValueError('--trace and --env-file apply only to LLM policies')
    if policy_name == 'llm-replay' and env_file is not None:
        raise ValueError('--env-file applies only to llm-live')
    if policy_name == 'llm-replay' and trace_path is None:
        raise ValueError('llm-replay requires --trace')

    torch.set_num_threads(2)
    bank = Bank.discover(bank_root)
    data_root, sidecars = verify_batch_matches_plan(plan, data_override)

    # 校验银行频率网格与数据批次完全一致
    freq_grid = np.asarray(plan['data_binding']['frequency_grid_hz'], dtype=np.float64)
    if bank.frequency_grid_hz is None or not np.allclose(
        freq_grid, np.asarray(bank.frequency_grid_hz, dtype=np.float64), rtol=1e-8, atol=1e-8
    ):
        raise ValueError('model bank frequency_grid_hz does not match frozen data batch')

    fallback = plan['fallback']
    supported = frozenset(bank.profiles.keys())
    if fallback not in supported:
        raise ValueError(f'fallback profile {fallback!r} missing from model bank')
    if (bank.profiles[fallback].config.nt, bank.profiles[fallback].config.nc) != (NT, NC):
        raise ValueError('benchmark simulator expects 32 antennas and 64 subcarriers')

    profile_versions = {k: bank.profiles[k].identity for k in sorted(supported)}
    bank_sha256 = sha256_obj(profile_versions)
    plan_sha256 = plan['content_sha256']

    effective_label = label if label is not None else policy_name
    if not isinstance(effective_label, str) or not effective_label.strip():
        raise ValueError('--label must be a nonempty string')

    # 打开 CSI mmap（仅读取 A/B/C 公开窗口行，绝不接触 private_d.json）
    csi_arrays: dict[str, np.ndarray] = {}
    for pid, sc in sidecars.items():
        csi_file = data_root / 'parcels' / pid / 'csi.npy'
        csi_arrays[pid] = _open_csi(csi_file, (sc['total_rows'], 2, NT, NC), csi_file)

    llm_stream = None
    llm_policy: BenchmarkLLMPolicy | None = None
    resolved_trace_path: Path | None = None
    if is_llm:
        live = policy_name == 'llm-live'
        resolved_trace_path = (
            Path(trace_path)
            if trace_path is not None
            else out_path.with_name(out_path.name + '.llm.jsonl')
        )
        if resolved_trace_path.resolve() == out_path.resolve():
            raise ValueError('--trace and --out must be distinct files')
        if live and resolved_trace_path.exists():
            raise FileExistsError(f'LLM trace file already exists: {resolved_trace_path}')
        if not live and not resolved_trace_path.is_file():
            raise FileNotFoundError(f'LLM trace file not found: {resolved_trace_path}')
        config = Config.read(env_file or DEFAULT_ENV) if live else None
        if live and is_formal and config.timeout != 60.0:
            raise ValueError(
                f'formal suite llm-live requires timeout_seconds=60, got {config.timeout}'
            )
        forbidden = frozenset(sidecars.keys()) | frozenset({'private_d', 'private_scores'})
        if live:
            resolved_trace_path.parent.mkdir(parents=True, exist_ok=True)
        llm_stream = resolved_trace_path.open('x' if live else 'r', encoding='utf-8')

    seed = int(plan['seed'])
    episode_results: list[dict] = []
    try:
        if is_llm:
            llm_policy = BenchmarkLLMPolicy(
                llm_stream,
                plan_sha256=plan_sha256,
                bank_sha256=bank_sha256,
                mask_intervals=mask_intervals,
                config=config,
                forbidden_tokens=forbidden,
            )
        policy_obj, adaptive = _instantiate_policy(
            policy_name, threshold=threshold, llm_policy=llm_policy
        )
        for ep in plan['episodes']:
            init_prof = resolve_initial_profile(ep, bank, supported, seed)
            rules = Rules(
                shortlist=2,
                min_users=MIN_USERS,
                min_blocks=MIN_BLOCKS,
                block_m=BLOCK_M,
                probe_windows=int(ep['probe_quota']),
            )
            session = BenchmarkSession(
                bank.profiles,
                fallback,
                supported,
                rules,
                policy=policy_obj,
                adaptive=adaptive,
                initial_active=init_prof,
                mask_intervals=mask_intervals,
            )
            radio = ReplayRadio(bank, seed, INPUT_NOISE, PILOT_NOISE)
            ep_events: list[dict] = []
            station_records: list[dict] = []
            last_bad = False

            for st in ep['stations']:
                pid = st['parcel_id']
                sc = sidecars[pid]
                csi_arr = csi_arrays[pid]
                cap_bits = int(st['cap_bits'])
                pair_cap_bits = int(st['pair_cap_bits'])
                station_start_confirmed = session.active
                st_win_events: list[dict] = []

                for wspec in st['windows']:
                    local_rows = np.asarray(wspec['local_rows'], dtype=np.int64)
                    expected_uids = np.asarray(wspec['ue_ids'], dtype=np.int64)
                    if not np.array_equal(sc['ids'][local_rows], expected_uids):
                        raise ValueError(f'{pid}: local_rows do not match expected global ue_ids')
                    if not bool(sc['usable'][local_rows].all()):
                        raise ValueError(f'{pid}: planned online window contains unusable UE row')
                    clean = np.asarray(csi_arr[local_rows])
                    if not np.isfinite(clean).all() or not np.any(clean != 0, axis=(1, 2, 3)).all():
                        raise ValueError(f'{pid}: invalid CSI tensor values on planned rows')
                    delays = sc['delays'][local_rows]
                    positions = sc['positions'][local_rows]

                    ack = session.pending if wspec['ack'] else None
                    w = session.begin_window(
                        pid,
                        cap_bits,
                        pair_cap_bits,
                        ack=ack,
                        link_bad=bool(wspec['link_bad']) or (last_bad and pid == session.region),
                        is_last_in_station=bool(wspec['is_last_in_station']),
                    )
                    if bool(wspec['is_last_in_station']) and w.purpose == 'validate':
                        raise RuntimeError('protocol error: new validation started on last window')

                    ev = dict(
                        **asdict(w),
                        anonymous_region=session.anon_region(pid),
                        station_index=int(st['station_index']),
                        window_slot=wspec['window_slot'],
                        is_last_in_station=bool(wspec['is_last_in_station']),
                        local_rows=local_rows.tolist(),
                        ue_indices=expected_uids.tolist(),
                        cap_bits=cap_bits,
                        pair_cap_bits=pair_cap_bits,
                        ack_delivered=bool(wspec['ack']),
                        deliver_delayed_report=bool(wspec['deliver_delayed_report']),
                        service_bits=0,
                        shadow_bits=0,
                        pilot_symbols=0,
                        monitor_pilot_symbols=0,
                        stale_reports_dropped=0,
                        max_service_bits=0,
                        max_pair_bits=0,
                    )
                    evidence = None
                    last_bad = False
                    nmse_ratio = None
                    if w.active is not None:
                        evidence, costs, nmse_ratio = radio.measure(
                            w,
                            clean,
                            expected_uids,
                            delays,
                            positions,
                            rules,
                            bool(wspec['deliver_delayed_report']),
                        )
                        if (
                            costs['max_service_bits'] > cap_bits
                            or costs['max_pair_bits'] > pair_cap_bits
                        ):
                            raise RuntimeError('actual feedback exceeds admitted budget')
                        ev.update(costs)
                        if rules.quality_floor is not None:
                            last_bad = costs['service_quality'] < rules.quality_floor
                    if evidence is not None:
                        ev.update(
                            paired_users=evidence.users,
                            gain_low=evidence.low,
                            gain_high=evidence.high,
                        )
                        if evidence.users < rules.min_users:
                            ev['evidence_issue'] = 'too_few_users'
                        elif ev.get('spatial_blocks', 0) < rules.min_blocks:
                            ev['evidence_issue'] = 'too_few_spatial_blocks'

                    decision = session.finish(
                        evidence,
                        spatial_blocks=ev.get('spatial_blocks'),
                        service_quality=ev.get('service_quality'),
                        service_bits=ev['service_bits'],
                        shadow_bits=ev['shadow_bits'],
                    )
                    # 若站末仍有 previous 未完成复核，绝不当作已确认出区版本
                    confirmed_now = (
                        session.previous if session.previous is not None else session.active
                    )
                    ev.update(
                        decision=decision,
                        next_active=session.active,
                        confirmed_active=confirmed_now,
                        probe_windows_used=session.spent_probes,
                        ticket=asdict(session.pending) if session.pending else None,
                        online_nmse_linear=nmse_ratio,
                    )
                    st_win_events.append(ev)
                    ep_events.append(ev)

                # 站入区有效已确认版本：首窗开始时生效的已确认在役版本（扣除未确认试用）
                entry_effective = st_win_events[0]['active']
                exit_confirmed = st_win_events[-1]['confirmed_active']
                station_records.append(
                    dict(
                        station_index=int(st['station_index']),
                        parcel_code=st['parcel_code'],
                        parcel_id=pid,
                        transit_m=st['transit_m'],
                        is_long_segment=bool(st['is_long_segment']),
                        cap_bits=cap_bits,
                        pair_cap_bits=pair_cap_bits,
                        pre_entry_confirmed=station_start_confirmed,
                        entry_active=entry_effective,
                        exit_confirmed=exit_confirmed,
                        unconfirmed_pending_at_exit=(
                            asdict(session.pending) if session.pending else None
                        ),
                        window_count=len(st_win_events),
                    )
                )

            episode_results.append(
                dict(
                    episode_id=ep['episode_id'],
                    condition=ep['condition'],
                    b_start_group=ep.get('b_start_group'),
                    start_tag=ep.get('start_tag'),
                    category=ep['category'],
                    is_route=bool(ep['is_route']),
                    probe_quota=int(ep['probe_quota']),
                    initial_profile=init_prof,
                    final_confirmed=station_records[-1]['exit_confirmed'],
                    pending_discarded=asdict(session.pending) if session.pending else None,
                    stations=station_records,
                    events=ep_events,
                    proposals=session.proposal_logs,
                )
            )

        if llm_policy is not None:
            if any(c['status'] == 'trace_miss' for c in llm_policy.calls):
                raise ValueError(
                    'LLM replay encountered trace_miss (mismatched or incomplete trace)'
                )
            llm_policy.finalize()
    except BaseException:
        if llm_stream is not None:
            llm_stream.close()
        if is_llm and policy_name == 'llm-live' and resolved_trace_path is not None:
            resolved_trace_path.unlink(missing_ok=True)
        raise
    finally:
        if llm_stream is not None and not llm_stream.closed:
            llm_stream.close()

    llm_meta = None
    if llm_policy is not None and resolved_trace_path is not None:
        status_counts = dict(Counter(c['status'] for c in llm_policy.calls))
        latencies = [
            float(c['latency_ms']) / 1000.0
            for c in llm_policy.calls
            if isinstance(c.get('latency_ms'), (int, float))
        ]
        tokens = sum(
            int(c['usage']['total_tokens'])
            for c in llm_policy.calls
            if isinstance(c.get('usage'), dict) and isinstance(c['usage'].get('total_tokens'), int)
        )
        llm_meta = dict(
            model=llm_policy.model,
            trace_path=str(resolved_trace_path),
            trace_sha256=sha256_file(resolved_trace_path),
            prompt_sha256=fingerprint(PROMPT),
            call_count=len(llm_policy.calls),
            status_counts=status_counts,
            voluntary_hold_count=status_counts.get('policy_hold', 0),
            timeout_hold_count=status_counts.get('policy_timeout', 0),
            total_tokens=tokens,
            total_latency_s=sum(latencies),
            calls=llm_policy.calls,
        )

    run_payload = dict(
        artifact_kind='lcm_benchmark_run',
        schema_version=SCHEMA_VERSION,
        label=effective_label,
        policy=policy_name,
        threshold_db=threshold,
        mask_intervals=bool(mask_intervals),
        suite=plan['suite'],
        is_formal=is_formal,
        seed=seed,
        fallback=fallback,
        public_plan_sha256=plan_sha256,
        bank_sha256=bank_sha256,
        profile_versions=profile_versions,
        settings=dict(
            input_noise=INPUT_NOISE,
            pilot_noise=PILOT_NOISE,
            min_users=MIN_USERS,
            min_blocks=MIN_BLOCKS,
            block_m=BLOCK_M,
        ),
        llm=llm_meta,
        episodes=episode_results,
    )
    write_json_exclusive(out_path, run_payload, sign=True)
    return dict(
        out=str(out_path),
        label=effective_label,
        policy=policy_name,
        suite=plan['suite'],
        episodes=len(episode_results),
        windows=sum(len(ep['events']) for ep in episode_results),
    )
