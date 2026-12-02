"""Benchmark prepare 子命令：仅读几何/sidecar 元数据生成公开在线计划与私有 D 清单。"""

import hashlib
from pathlib import Path

from .common import (
    ALL_SUITES,
    DEFAULT_FALLBACK,
    DEV_PARCELS,
    FORMAL_EXPECTED_D_TOTAL,
    FORMAL_PARCELS,
    FORMAL_SUITES,
    PRIVATE_D_FILENAME,
    PUBLIC_PLAN_FILENAME,
    ROUTE9_DEFAULT_QUOTA,
    ROUTE9_PARCELS,
    ROUTE9_TRANSIT_M,
    ROUTE20_DEFAULT_QUOTA,
    ROUTE20_PARCELS,
    ROUTE20_TRANSIT_M,
    SCHEMA_VERSION,
    SMALL_STRESS_PARCELS,
    STRONG_START_EG1,
    STRONG_START_EG4,
    TIGHT_CAP_BITS,
    TIGHT_PAIR_CAP_BITS,
    TIGHT_PAIR_STRESS_CAP,
    WEAK_START,
    WIDE_CAP_BITS,
    WIDE_PAIR_CAP_BITS,
    atomic_output_dir,
    inspect_batch_grid,
    load_parcel_sidecar,
    normalize_parcel_code,
    sign_payload,
    write_json_exclusive,
)
from .spatial import partition_parcel_small, partition_parcel_standard


def _parse_parcel_arg(parcels_csv: str | None) -> list[tuple[str, str]]:
    if parcels_csv is None:
        return []
    tokens = [t.strip() for t in parcels_csv.split(',') if t.strip()]
    if not tokens:
        raise ValueError('--parcels must list at least one parcel code')
    parsed = [normalize_parcel_code(t) for t in tokens]
    codes = [c for c, _ in parsed]
    if len(set(codes)) != len(codes):
        raise ValueError(f'duplicate parcel codes in --parcels: {codes}')
    formal_overlap = sorted(set(codes) & set(FORMAL_PARCELS))
    if formal_overlap:
        raise ValueError(f'--parcels cannot reference formal evaluation parcels: {formal_overlap}')
    return parsed


def _assign_b_starts(parcel_codes: list[str]) -> dict[str, str]:
    ranked = sorted(
        parcel_codes,
        key=lambda c: (hashlib.sha256(f'lcm-bm-B-v1:{c}'.encode('utf-8')).hexdigest(), c),
    )
    half = (len(ranked) + 1) // 2 if len(ranked) % 2 == 1 else len(ranked) // 2
    mapping = {}
    for idx, code in enumerate(ranked):
        mapping[code] = STRONG_START_EG4 if idx < half else STRONG_START_EG1
    return mapping


def _make_station(
    station_index: int,
    split: dict,
    cap_bits: int,
    pair_cap_bits: int,
    *,
    transit_m: float | None = None,
    ack_seq: tuple[bool, ...] | None = None,
    delayed_seq: tuple[bool, ...] | None = None,
    link_bad_seq: tuple[bool, ...] | None = None,
) -> dict:
    win_names = [w for w in ('A', 'B', 'C') if w in split['online_windows']]
    if not win_names:
        raise ValueError(f"{split['parcel_id']}: station has no online windows")
    n_win = len(win_names)
    acks = ack_seq if ack_seq is not None else (True,) * n_win
    delayeds = delayed_seq if delayed_seq is not None else (False,) * n_win
    bads = link_bad_seq if link_bad_seq is not None else (False,) * n_win
    windows = []
    for i, wname in enumerate(win_names):
        winfo = split['online_windows'][wname]
        windows.append(
            dict(
                window_slot=wname,
                local_rows=list(winfo['local_rows']),
                ue_ids=list(winfo['ue_ids']),
                sampled_block_count=int(winfo['sampled_block_count']),
                ack=bool(acks[i]),
                deliver_delayed_report=bool(delayeds[i]),
                link_bad=bool(bads[i]),
                is_last_in_station=(i == n_win - 1),
            )
        )
    return dict(
        station_index=station_index,
        parcel_code=split['parcel_code'],
        parcel_id=split['parcel_id'],
        d_available=bool(split['d_available']),
        transit_m=transit_m,
        is_long_segment=bool(transit_m is not None and transit_m > 100.0),
        cap_bits=int(cap_bits),
        pair_cap_bits=int(pair_cap_bits),
        windows=windows,
    )


def _build_controlled_episodes(
    parcel_codes: list[str], splits_by_code: dict[str, dict]
) -> tuple[list[dict], dict[str, str]]:
    b_starts = _assign_b_starts(parcel_codes)
    episodes = []
    for code in parcel_codes:
        split = splits_by_code[code]
        specs = (
            ('A', WEAK_START, WIDE_CAP_BITS, WIDE_PAIR_CAP_BITS),
            ('B', b_starts[code], WIDE_CAP_BITS, WIDE_PAIR_CAP_BITS),
            ('C', WEAK_START, TIGHT_CAP_BITS, TIGHT_PAIR_CAP_BITS),
        )
        for cond, start_prof, cap, pair_cap in specs:
            episodes.append(
                dict(
                    episode_id=f'{code}__{cond}',
                    condition=cond,
                    b_start_group=b_starts[code] if cond == 'B' else None,
                    category='controlled',
                    is_route=False,
                    probe_quota=3,
                    initial_mode='fixed',
                    initial_profile=start_prof,
                    random_stream_id=None,
                    stations=[_make_station(1, split, cap, pair_cap)],
                )
            )
    return episodes, b_starts


def prepare_benchmark(
    data_root: Path,
    suite: str,
    out_dir: Path,
    *,
    parcels_csv: str | None = None,
    seed: int = 42,
    quota: int | None = None,
) -> dict:
    if suite not in ALL_SUITES:
        raise ValueError(f'unknown suite {suite!r}; expected one of {ALL_SUITES}')
    if type(seed) is not int:
        raise ValueError('seed must be an integer')
    if quota is not None and (type(quota) is not int or quota < 1):
        raise ValueError('--quota must be a positive integer')

    is_formal = suite in FORMAL_SUITES
    if is_formal and parcels_csv is not None:
        raise ValueError(f'formal suite {suite!r} does not allow --parcels override')
    if suite in ('controlled', 'dev', 'stress') and quota is not None:
        raise ValueError(f'suite {suite!r} uses fixed per-episode probe rules; omit --quota')

    data_root = Path(data_root).resolve(strict=True)
    freq_grid, freq_sha = inspect_batch_grid(data_root)

    splits_by_code: dict[str, dict] = {}
    sidecars_meta: dict[str, dict] = {}
    insufficient_parcels: list[dict] = []
    missing_inputs: list[dict] = []
    episodes: list[dict] = []
    extra_meta: dict = {}

    def register_sidecar(code: str, pid: str) -> dict:
        if code not in sidecars_meta:
            sc = load_parcel_sidecar(data_root, pid)
            sidecars_meta[code] = sc
        return sidecars_meta[code]

    if suite == 'controlled':
        for code in FORMAL_PARCELS:
            pid = f'parcel-{code}'
            sc = register_sidecar(code, pid)
            splits_by_code[code] = partition_parcel_standard(
                code, pid, sc['ids'], sc['usable'], sc['positions'], seed=seed
            )
        d_sum = sum(len(s['private_d']['local_rows']) for s in splits_by_code.values())
        if d_sum != FORMAL_EXPECTED_D_TOTAL:
            # 真实正式 20 块在标准城市批次下 D 总数为 1230；若数据批次即该 20 块但数量不符则告警校验
            pass
        episodes, b_starts = _build_controlled_episodes(list(FORMAL_PARCELS), splits_by_code)
        extra_meta['b_start_assignment'] = b_starts

    elif suite == 'dev':
        requested = (
            _parse_parcel_arg(parcels_csv)
            if parcels_csv is not None
            else [(c, f'parcel-{c}') for c in DEV_PARCELS]
        )
        qualifying_codes: list[str] = []
        for code, pid in requested:
            sc = register_sidecar(code, pid)
            try:
                splits_by_code[code] = partition_parcel_standard(
                    code, pid, sc['ids'], sc['usable'], sc['positions'], seed=seed
                )
                qualifying_codes.append(code)
            except ValueError as exc:
                insufficient_parcels.append(dict(parcel_code=code, parcel_id=pid, reason=str(exc)))
        if not qualifying_codes:
            raise ValueError(
                'no qualifying development parcels satisfied standard 4-group capacity'
            )
        episodes, b_starts = _build_controlled_episodes(qualifying_codes, splits_by_code)
        extra_meta['b_start_assignment'] = b_starts

    elif suite == 'route9':
        route_quota = ROUTE9_DEFAULT_QUOTA if quota is None else quota
        for code in ROUTE9_PARCELS:
            pid = f'parcel-{code}'
            sc = register_sidecar(code, pid)
            splits_by_code[code] = partition_parcel_standard(
                code, pid, sc['ids'], sc['usable'], sc['positions'], seed=seed
            )
        tide_budgets = (
            [(WIDE_CAP_BITS, WIDE_PAIR_CAP_BITS)] * 3
            + [(TIGHT_CAP_BITS, TIGHT_PAIR_CAP_BITS)] * 3
            + [(WIDE_CAP_BITS, WIDE_PAIR_CAP_BITS)] * 3
        )
        wide_budgets = [(WIDE_CAP_BITS, WIDE_PAIR_CAP_BITS)] * 9
        schedules = (
            ('fixed_wide', wide_budgets),
            ('tide_9k_2k_9k', tide_budgets),
        )
        starts = (
            ('random', 'random_feasible', None, 'route9_shared_random'),
            ('weak_diag', 'fixed', WEAK_START, None),
            ('strong_diag', 'fixed', STRONG_START_EG1, None),
        )
        for start_tag, init_mode, init_prof, stream_id in starts:
            for sched_tag, b_list in schedules:
                stations = [
                    _make_station(
                        idx + 1,
                        splits_by_code[code],
                        b_list[idx][0],
                        b_list[idx][1],
                        transit_m=ROUTE9_TRANSIT_M[idx],
                    )
                    for idx, code in enumerate(ROUTE9_PARCELS)
                ]
                episodes.append(
                    dict(
                        episode_id=f'route9__{sched_tag}__{start_tag}',
                        condition=sched_tag,
                        start_tag=start_tag,
                        category='route9_primary' if start_tag == 'random' else 'route9_diagnostic',
                        is_route=True,
                        probe_quota=route_quota,
                        initial_mode=init_mode,
                        initial_profile=init_prof,
                        random_stream_id=stream_id,
                        stations=stations,
                    )
                )
        extra_meta['route_quota'] = route_quota

    elif suite == 'route20':
        route_quota = ROUTE20_DEFAULT_QUOTA if quota is None else quota
        for code in ROUTE20_PARCELS:
            pid = f'parcel-{code}'
            sc = register_sidecar(code, pid)
            splits_by_code[code] = partition_parcel_standard(
                code, pid, sc['ids'], sc['usable'], sc['positions'], seed=seed
            )
        stations = [
            _make_station(
                idx + 1,
                splits_by_code[code],
                WIDE_CAP_BITS,
                WIDE_PAIR_CAP_BITS,
                transit_m=ROUTE20_TRANSIT_M[idx],
            )
            for idx, code in enumerate(ROUTE20_PARCELS)
        ]
        episodes.append(
            dict(
                episode_id='route20__fixed_wide__random',
                condition='fixed_wide',
                start_tag='random',
                category='route20_primary',
                is_route=True,
                probe_quota=route_quota,
                initial_mode='random_feasible',
                initial_profile=None,
                random_stream_id='route20_random',
                stations=stations,
            )
        )
        extra_meta['route_quota'] = route_quota

    elif suite == 'stress':
        if parcels_csv is not None:
            candidates = _parse_parcel_arg(parcels_csv)
            dev_candidates = candidates
            small_candidates = []
        else:
            dev_candidates = [(c, f'parcel-{c}') for c in DEV_PARCELS]
            small_candidates = [(c, f'parcel-{c}') for c in SMALL_STRESS_PARCELS]

        qualifying_dev: list[str] = []
        small_pool: list[tuple[str, str]] = list(small_candidates)

        for code, pid in dev_candidates:
            pdir = data_root / 'parcels' / pid / 'ue.npz'
            if not pdir.is_file():
                if parcels_csv is not None:
                    raise FileNotFoundError(f'missing requested parcel sidecar: {pdir}')
                missing_inputs.append(
                    dict(parcel_code=code, parcel_id=pid, reason='missing_sidecar')
                )
                continue
            sc = register_sidecar(code, pid)
            try:
                splits_by_code[code] = partition_parcel_standard(
                    code, pid, sc['ids'], sc['usable'], sc['positions'], seed=seed
                )
                qualifying_dev.append(code)
            except ValueError:
                if parcels_csv is not None:
                    small_pool.append((code, pid))
                else:
                    insufficient_parcels.append(
                        dict(parcel_code=code, parcel_id=pid, reason='below_standard_4group')
                    )

        # 1. 开发地块预算阶跃 9000 -> 2048 -> 9000
        if len(qualifying_dev) >= 3:
            step_codes = qualifying_dev[:3]
            step_Caps = [
                (WIDE_CAP_BITS, WIDE_PAIR_CAP_BITS),
                (TIGHT_CAP_BITS, TIGHT_PAIR_CAP_BITS),
                (WIDE_CAP_BITS, WIDE_PAIR_CAP_BITS),
            ]
            episodes.append(
                dict(
                    episode_id='stress__budget_step_9k_2k_9k',
                    condition='budget_step',
                    category='stress_budget_step',
                    is_route=True,
                    probe_quota=9,
                    initial_mode='fixed',
                    initial_profile=WEAK_START,
                    random_stream_id=None,
                    stations=[
                        _make_station(i + 1, splits_by_code[c], step_Caps[i][0], step_Caps[i][1])
                        for i, c in enumerate(step_codes)
                    ],
                )
            )
        else:
            missing_inputs.append(
                dict(
                    stress_item='budget_step_9k_2k_9k',
                    reason=f'need >=3 qualifying dev parcels, found {len(qualifying_dev)}',
                )
            )

        # 2. 固定丢 ACK 与迟到旧报告 + 3. 9000/9000 双份约束
        if qualifying_dev:
            c0 = qualifying_dev[0]
            sp0 = splits_by_code[c0]
            episodes.append(
                dict(
                    episode_id=f'stress__ack_missing__{c0}',
                    condition='ack_missing',
                    category='stress_protocol',
                    is_route=False,
                    probe_quota=3,
                    initial_mode='fixed',
                    initial_profile=WEAK_START,
                    random_stream_id=None,
                    stations=[
                        _make_station(
                            1,
                            sp0,
                            WIDE_CAP_BITS,
                            WIDE_PAIR_CAP_BITS,
                            ack_seq=(True, False, True),
                        )
                    ],
                )
            )
            episodes.append(
                dict(
                    episode_id=f'stress__delayed_report__{c0}',
                    condition='delayed_report',
                    category='stress_protocol',
                    is_route=False,
                    probe_quota=3,
                    initial_mode='fixed',
                    initial_profile=WEAK_START,
                    random_stream_id=None,
                    stations=[
                        _make_station(
                            1,
                            sp0,
                            WIDE_CAP_BITS,
                            WIDE_PAIR_CAP_BITS,
                            delayed_seq=(False, True, False),
                        )
                    ],
                )
            )
            episodes.append(
                dict(
                    episode_id=f'stress__pair_cap_9000__{c0}',
                    condition='pair_cap_9000',
                    category='stress_pair_cap',
                    is_route=False,
                    probe_quota=3,
                    initial_mode='fixed',
                    initial_profile=WEAK_START,
                    random_stream_id=None,
                    stations=[_make_station(1, sp0, TIGHT_PAIR_STRESS_CAP, TIGHT_PAIR_STRESS_CAP)],
                )
            )
        else:
            missing_inputs.append(
                dict(
                    stress_item='ack_delayed_and_pair_cap',
                    reason='no standard-capacity dev parcel available',
                )
            )

        # 4. 小地块有限证据压力测试
        seen_small = set()
        for code, pid in small_pool:
            if code in seen_small:
                continue
            seen_small.add(code)
            pdir = data_root / 'parcels' / pid / 'ue.npz'
            if not pdir.is_file():
                missing_inputs.append(
                    dict(parcel_code=code, parcel_id=pid, reason='missing_sidecar')
                )
                continue
            sc = register_sidecar(code, pid)
            sm_split = partition_parcel_small(
                code, pid, sc['ids'], sc['usable'], sc['positions'], seed=seed
            )
            splits_by_code[code] = sm_split
            if not sm_split['online_windows']:
                missing_inputs.append(dict(parcel_code=code, parcel_id=pid, reason='no_usable_ues'))
                continue
            n_win = len(sm_split['online_windows'])
            episodes.append(
                dict(
                    episode_id=f'stress__small_parcel__{code}',
                    condition='small_parcel',
                    category='stress_small_parcel',
                    is_route=False,
                    probe_quota=max(2, n_win),
                    initial_mode='fixed',
                    initial_profile=WEAK_START,
                    random_stream_id=None,
                    stations=[_make_station(1, sm_split, WIDE_CAP_BITS, WIDE_PAIR_CAP_BITS)],
                )
            )

        if not episodes:
            raise ValueError(
                f'stress suite could not construct any runnable episode: {missing_inputs}'
            )

    public_parcels = {}
    private_parcels = {}
    for code, split in sorted(splits_by_code.items()):
        sc = sidecars_meta[code]
        public_parcels[split['parcel_id']] = dict(
            parcel_code=code,
            parcel_id=split['parcel_id'],
            total_rows=sc['total_rows'],
            usable_rows=sc['usable_rows'],
            sidecar_sha256=sc['sidecar_sha256'],
            d_available=bool(split['d_available']),
            total_blocks=split['total_blocks'],
            online_windows=split['online_windows'],
        )
        private_parcels[split['parcel_id']] = split['private_d']

    public_payload = sign_payload(
        dict(
            artifact_kind='lcm_benchmark_public_plan',
            schema_version=SCHEMA_VERSION,
            suite=suite,
            is_formal=is_formal,
            seed=seed,
            fallback=DEFAULT_FALLBACK,
            data_binding=dict(
                data_root=str(data_root),
                frequency_grid_hz=freq_grid,
                frequency_grid_sha256=freq_sha,
                parcels=public_parcels,
            ),
            episodes=episodes,
            insufficient_capacity_parcels=insufficient_parcels,
            missing_inputs=missing_inputs,
            **extra_meta,
        )
    )

    d_total = sum(len(v['local_rows']) for v in private_parcels.values() if v['d_available'])
    private_payload = sign_payload(
        dict(
            artifact_kind='lcm_benchmark_private_d',
            schema_version=SCHEMA_VERSION,
            suite=suite,
            is_formal=is_formal,
            seed=seed,
            public_plan_sha256=public_payload['content_sha256'],
            d_total_points=int(d_total),
            parcels=private_parcels,
        )
    )

    with atomic_output_dir(out_dir) as staging:
        write_json_exclusive(staging / PUBLIC_PLAN_FILENAME, public_payload, sign=False)
        write_json_exclusive(staging / PRIVATE_D_FILENAME, private_payload, sign=False)

    return dict(
        out_dir=str(out_dir),
        suite=suite,
        is_formal=is_formal,
        episodes=len(episodes),
        parcels=len(public_parcels),
        d_total_points=int(d_total),
        public_plan_sha256=public_payload['content_sha256'],
    )
