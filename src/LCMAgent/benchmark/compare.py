"""Benchmark compare 与 calibrate 子命令：簇 bootstrap 配对检验与开发阈值校准。"""

import statistics
from pathlib import Path

import numpy as np

from ..env.measurement import derive_seed
from .common import (
    BOOTSTRAP_RESAMPLES,
    BOOTSTRAP_SEED,
    CALIBRATION_GRID_DB,
    SCHEMA_VERSION,
    sha256_file,
    verify_signed_json,
    write_json_exclusive,
)


def _load_verified_bundle(scores_arg: Path) -> dict:
    sdir = Path(scores_arg)
    bundle_path = sdir / 'bundle.json' if sdir.is_dir() else sdir
    if not bundle_path.is_file():
        raise FileNotFoundError(f'score bundle not found: {bundle_path}')
    bundle = verify_signed_json(bundle_path, expected_kind='lcm_benchmark_scores')
    d_pos_path = bundle_path.parent / bundle['d_positions_file']
    if not d_pos_path.is_file():
        raise FileNotFoundError(f'missing per-position D file: {d_pos_path}')
    if sha256_file(d_pos_path) != bundle['d_positions_sha256']:
        raise ValueError(
            f'{d_pos_path}: sha256 mismatch against bundle.json (tampered or truncated)'
        )
    return bundle


def _classify_verdict(
    rel_u_ci95: list[float],
    shadow_ci95: list[float],
    left_validations: int,
    right_validations: int,
    left_shadow_total: int,
    right_shadow_total: int,
) -> str:
    if rel_u_ci95[0] > -0.5 and shadow_ci95[1] < 0.0:
        return 'quality_preserved_cost_reduced'
    if (
        left_validations == 0
        and right_validations == 0
        and left_shadow_total == 0
        and right_shadow_total == 0
        and rel_u_ci95[0] >= -0.5
        and rel_u_ci95[1] <= 0.5
    ):
        return 'zero_cost_equivalent'
    return 'inconclusive_or_not_superior'


def _bootstrap_group(
    rel_u_vec: np.ndarray,
    abs_u_vec: np.ndarray,
    shadow_vec: np.ndarray,
    sample_idx: np.ndarray,
    left_validations: int,
    right_validations: int,
    left_shadow_total: int,
    right_shadow_total: int,
) -> dict:
    boot_rel = rel_u_vec[sample_idx].mean(axis=1)
    boot_abs = abs_u_vec[sample_idx].mean(axis=1)
    boot_sh = shadow_vec[sample_idx].mean(axis=1)
    rel_ci = [float(x) for x in np.quantile(boot_rel, [0.025, 0.975]).tolist()]
    abs_ci = [float(x) for x in np.quantile(boot_abs, [0.025, 0.975]).tolist()]
    sh_ci = [float(x) for x in np.quantile(boot_sh, [0.025, 0.975]).tolist()]
    return dict(
        cluster_count=int(len(rel_u_vec)),
        bootstrap_resamples=int(len(sample_idx)),
        mean_utility_rel_diff_pct=float(rel_u_vec.mean()),
        utility_rel_diff_ci95_pct=rel_ci,
        mean_utility_abs_diff=float(abs_u_vec.mean()),
        utility_abs_diff_ci95=abs_ci,
        mean_shadow_bits_diff=float(shadow_vec.mean()),
        shadow_bits_diff_ci95=sh_ci,
        left_total_validations=int(left_validations),
        right_total_validations=int(right_validations),
        left_total_shadow_bits=int(left_shadow_total),
        right_total_shadow_bits=int(right_shadow_total),
        verdict=_classify_verdict(
            rel_ci,
            sh_ci,
            left_validations,
            right_validations,
            left_shadow_total,
            right_shadow_total,
        ),
    )


def compare_runs(scores_arg: Path, left_label: str, right_label: str, out_path: Path) -> dict:
    out_path = Path(out_path)
    if out_path.exists():
        raise FileExistsError(f'output already exists: {out_path}')
    if left_label == right_label:
        raise ValueError('--left and --right must refer to distinct run labels')

    bundle = _load_verified_bundle(scores_arg)
    runs = bundle['runs']
    for name in (left_label, right_label):
        if name not in runs:
            raise ValueError(
                f'run label {name!r} not found in score bundle; available: {sorted(runs)}'
            )
    left = runs[left_label]
    right = runs[right_label]
    suite = bundle['suite']

    if suite in ('controlled', 'dev'):
        l_map = {(e['stations'][0]['parcel_code'], e['condition']): e for e in left['episodes']}
        r_map = {(e['stations'][0]['parcel_code'], e['condition']): e for e in right['episodes']}
        if set(l_map.keys()) != set(r_map.keys()):
            raise ValueError('episode mismatch between left and right runs')

        parcels = sorted({p for p, _ in l_map.keys()})
        for p in parcels:
            for c in ('A', 'B', 'C'):
                if (p, c) not in l_map:
                    raise ValueError(f'incomplete 3-condition parcel {p}: missing condition {c}')

        per_episode_diffs: list[dict] = []
        vecs: dict[str, dict[str, list]] = {
            c: dict(rel=[], abs=[], sh=[], l_val=0, r_val=0, l_sh=0, r_sh=0, parcels=[])
            for c in ('A', 'B', 'B_eg4', 'B_eg1', 'C')
        }

        for p in parcels:
            for c in ('A', 'B', 'C'):
                le = l_map[(p, c)]
                re = r_map[(p, c)]
                ls = le['stations'][0]
                rs = re['stations'][0]
                if ls['d_metrics'] is None or rs['d_metrics'] is None:
                    raise ValueError(f'parcel {p} condition {c}: missing D metrics')
                u_l = float(ls['d_metrics']['utility_64_out'])
                u_r = float(rs['d_metrics']['utility_64_out'])
                same_exit = ls['exit_confirmed'] == rs['exit_confirmed']
                rel_diff = 0.0 if same_exit else float(100.0 * (u_l / u_r - 1.0))
                abs_diff = 0.0 if same_exit else float(u_l - u_r)
                sh_l = int(ls['costs']['shadow_bits'])
                sh_r = int(rs['costs']['shadow_bits'])
                sh_diff = sh_l - sh_r
                val_l = int(ls['costs']['validations'])
                val_r = int(rs['costs']['validations'])

                rec = dict(
                    episode_id=le['episode_id'],
                    parcel_code=p,
                    condition=c,
                    b_start_group=le.get('b_start_group'),
                    entry_active=ls['entry_active'],
                    left_exit=ls['exit_confirmed'],
                    right_exit=rs['exit_confirmed'],
                    left_d_utility_64=u_l,
                    right_d_utility_64=u_r,
                    utility_rel_diff_pct=rel_diff,
                    utility_abs_diff=abs_diff,
                    left_shadow_bits=sh_l,
                    right_shadow_bits=sh_r,
                    shadow_bits_diff=sh_diff,
                    left_service_bits=int(ls['costs']['service_bits']),
                    right_service_bits=int(rs['costs']['service_bits']),
                    left_d_bits_per_report=float(ls['d_metrics']['mean_bits_per_report']),
                    right_d_bits_per_report=float(rs['d_metrics']['mean_bits_per_report']),
                    d_bits_per_report_diff=float(
                        ls['d_metrics']['mean_bits_per_report']
                        - rs['d_metrics']['mean_bits_per_report']
                    ),
                    left_validations=val_l,
                    right_validations=val_r,
                    validations_diff=val_l - val_r,
                )
                per_episode_diffs.append(rec)

                targets = [c]
                if c == 'B':
                    if le.get('b_start_group') == 'csinet_plus-eg-q04':
                        targets.append('B_eg4')
                    elif le.get('b_start_group') == 'crnet-eg-q01':
                        targets.append('B_eg1')
                for t in targets:
                    vecs[t]['rel'].append(rel_diff)
                    vecs[t]['abs'].append(abs_diff)
                    vecs[t]['sh'].append(sh_diff)
                    vecs[t]['l_val'] += val_l
                    vecs[t]['r_val'] += val_r
                    vecs[t]['l_sh'] += sh_l
                    vecs[t]['r_sh'] += sh_r
                    vecs[t]['parcels'].append(p)

        m_all = len(parcels)
        rng_main = np.random.default_rng(
            derive_seed(BOOTSTRAP_SEED, suite, m_all, 'compare', 'parcel_cluster', 0)
        )
        joint_idx = rng_main.integers(0, m_all, size=(BOOTSTRAP_RESAMPLES, m_all))

        groups_out: dict[str, dict] = {}
        for c in ('A', 'B', 'C'):
            v = vecs[c]
            groups_out[c] = _bootstrap_group(
                np.asarray(v['rel'], dtype=np.float64),
                np.asarray(v['abs'], dtype=np.float64),
                np.asarray(v['sh'], dtype=np.float64),
                joint_idx,
                v['l_val'],
                v['r_val'],
                v['l_sh'],
                v['r_sh'],
            )

        for sub in ('B_eg4', 'B_eg1'):
            v = vecs[sub]
            if not v['rel']:
                continue
            m_sub = len(v['rel'])
            rng_sub = np.random.default_rng(
                derive_seed(BOOTSTRAP_SEED, suite, m_sub, 'compare', sub, 0)
            )
            sub_idx = rng_sub.integers(0, m_sub, size=(BOOTSTRAP_RESAMPLES, m_sub))
            groups_out[sub] = _bootstrap_group(
                np.asarray(v['rel'], dtype=np.float64),
                np.asarray(v['abs'], dtype=np.float64),
                np.asarray(v['sh'], dtype=np.float64),
                sub_idx,
                v['l_val'],
                v['r_val'],
                v['l_sh'],
                v['r_sh'],
            )

        # 三条件等权：同一地块 A/B/C 一起抽样
        rel_abc = (
            np.asarray(vecs['A']['rel'], dtype=np.float64)
            + np.asarray(vecs['B']['rel'], dtype=np.float64)
            + np.asarray(vecs['C']['rel'], dtype=np.float64)
        ) / 3.0
        abs_abc = (
            np.asarray(vecs['A']['abs'], dtype=np.float64)
            + np.asarray(vecs['B']['abs'], dtype=np.float64)
            + np.asarray(vecs['C']['abs'], dtype=np.float64)
        ) / 3.0
        sh_abc = (
            np.asarray(vecs['A']['sh'], dtype=np.float64)
            + np.asarray(vecs['B']['sh'], dtype=np.float64)
            + np.asarray(vecs['C']['sh'], dtype=np.float64)
        ) / 3.0
        groups_out['equal_weight_abc'] = _bootstrap_group(
            rel_abc,
            abs_abc,
            sh_abc,
            joint_idx,
            vecs['A']['l_val'] + vecs['B']['l_val'] + vecs['C']['l_val'],
            vecs['A']['r_val'] + vecs['B']['r_val'] + vecs['C']['r_val'],
            vecs['A']['l_sh'] + vecs['B']['l_sh'] + vecs['C']['l_sh'],
            vecs['A']['r_sh'] + vecs['B']['r_sh'] + vecs['C']['r_sh'],
        )

        payload = dict(
            artifact_kind='lcm_benchmark_comparison',
            schema_version=SCHEMA_VERSION,
            suite=suite,
            is_formal=bundle['is_formal'],
            public_plan_sha256=bundle['public_plan_sha256'],
            bank_sha256=bundle['bank_sha256'],
            scores_sha256=bundle['content_sha256'],
            left=left_label,
            right=right_label,
            inferential_ci_applicable=True,
            non_inferiority_margin_pct=-0.5,
            groups=groups_out,
            per_episode=per_episode_diffs,
        )
    else:
        # 连续路线与压力测试：逐题、逐站描述性对比，不将站数当作独立样本量
        ep_comparisons: list[dict] = []
        for le, re in zip(left['episodes'], right['episodes']):
            if le['episode_id'] != re['episode_id']:
                raise ValueError('episode mismatch in route/stress comparison')
            st_diffs: list[dict] = []
            for ls, rs in zip(le['stations'], re['stations']):
                u_l = None if ls['d_metrics'] is None else float(ls['d_metrics']['utility_64_out'])
                u_r = None if rs['d_metrics'] is None else float(rs['d_metrics']['utility_64_out'])
                same_exit = ls['exit_confirmed'] == rs['exit_confirmed']
                rel_d = (
                    0.0
                    if (u_l is not None and u_r is not None and same_exit)
                    else float(100.0 * (u_l / u_r - 1.0))
                    if (u_l is not None and u_r is not None)
                    else None
                )
                st_diffs.append(
                    dict(
                        station_index=ls['station_index'],
                        parcel_code=ls['parcel_code'],
                        d_available=ls['d_available'],
                        transit_m=ls['transit_m'],
                        is_long_segment=ls['is_long_segment'],
                        left_exit=ls['exit_confirmed'],
                        right_exit=rs['exit_confirmed'],
                        left_d_utility_64=u_l,
                        right_d_utility_64=u_r,
                        d_utility_rel_diff_pct=rel_d,
                        left_ac_utility_64=ls['ac_utility_64'],
                        right_ac_utility_64=rs['ac_utility_64'],
                        shadow_bits_diff=int(
                            ls['costs']['shadow_bits'] - rs['costs']['shadow_bits']
                        ),
                        service_bits_diff=int(
                            ls['costs']['service_bits'] - rs['costs']['service_bits']
                        ),
                        validations_diff=int(
                            ls['costs']['validations'] - rs['costs']['validations']
                        ),
                    )
                )
            d_rel_vals = [
                s['d_utility_rel_diff_pct']
                for s in st_diffs
                if s['d_utility_rel_diff_pct'] is not None
            ]
            ep_comparisons.append(
                dict(
                    episode_id=le['episode_id'],
                    condition=le['condition'],
                    category=le['category'],
                    is_route=le['is_route'],
                    mean_station_d_rel_diff_pct=(
                        float(statistics.mean(d_rel_vals)) if d_rel_vals else None
                    ),
                    total_shadow_bits_diff=sum(s['shadow_bits_diff'] for s in st_diffs),
                    total_service_bits_diff=sum(s['service_bits_diff'] for s in st_diffs),
                    total_validations_diff=sum(s['validations_diff'] for s in st_diffs),
                    left_route_summary=le.get('route_summary'),
                    right_route_summary=re.get('route_summary'),
                    stations=st_diffs,
                )
            )
        payload = dict(
            artifact_kind='lcm_benchmark_comparison',
            schema_version=SCHEMA_VERSION,
            suite=suite,
            is_formal=bundle['is_formal'],
            public_plan_sha256=bundle['public_plan_sha256'],
            bank_sha256=bundle['bank_sha256'],
            scores_sha256=bundle['content_sha256'],
            left=left_label,
            right=right_label,
            inferential_ci_applicable=False,
            note=(
                'Route/stress stations have sequential state dependence; '
                'descriptive comparison only.'
            ),
            episodes=ep_comparisons,
        )

    write_json_exclusive(out_path, payload, sign=True)
    return dict(
        out=str(out_path),
        suite=suite,
        left=left_label,
        right=right_label,
        inferential_ci_applicable=payload['inferential_ci_applicable'],
    )


def _summarize_c_precision(c_probes: list[dict]) -> dict:
    usable = [p for p in c_probes if p['usable']]
    widths = [float(p['width']) for p in usable]
    blocks = [int(p['spatial_blocks']) for p in c_probes if p.get('spatial_blocks') is not None]
    straddle_cnt = sum(1 for p in usable if p['straddles_2pct'])
    usable_cnt = len(usable)
    med_blocks = float(statistics.median(blocks)) if blocks else None
    straddle_ratio = float(straddle_cnt / usable_cnt) if usable_cnt > 0 else None
    precision_limited = bool(
        usable_cnt > 0
        and straddle_ratio is not None
        and straddle_ratio >= 0.5
        and med_blocks is not None
        and med_blocks <= 5.0
    )
    return dict(
        first_probe_count=len(c_probes),
        usable_interval_count=usable_cnt,
        mean_interval_width=float(statistics.mean(widths)) if widths else None,
        median_interval_width=float(statistics.median(widths)) if widths else None,
        spatial_blocks=blocks,
        median_spatial_blocks=med_blocks,
        straddle_2pct_count=straddle_cnt,
        straddle_2pct_ratio=straddle_ratio,
        reject_count=sum(1 for p in c_probes if p.get('decision') == 'reject'),
        inconclusive_count=sum(1 for p in c_probes if p.get('decision') == 'inconclusive'),
        prepare_count=sum(1 for p in c_probes if p.get('decision') == 'prepare'),
        precision_limited=precision_limited,
    )


def calibrate_thresholds(scores_arg: Path, out_path: Path) -> dict:
    out_path = Path(out_path)
    if out_path.exists():
        raise FileExistsError(f'output already exists: {out_path}')

    bundle = _load_verified_bundle(scores_arg)
    if bundle['is_formal'] or bundle['suite'] != 'dev':
        raise ValueError(
            f"calibrate only accepts development suite ('dev'), got suite={bundle['suite']!r} "
            f"(is_formal={bundle['is_formal']})"
        )

    by_threshold: dict[float, dict] = {}
    for run in bundle['runs'].values():
        if run['policy'] != 'rule-hold' or run.get('mask_intervals'):
            continue
        t = run.get('threshold_db')
        if t is None:
            continue
        key = round(float(t), 6)
        if key in by_threshold:
            raise ValueError(f'duplicate rule-hold run for threshold {key} dB in score bundle')
        by_threshold[key] = run

    missing_grid = [g for g in CALIBRATION_GRID_DB if round(g, 6) not in by_threshold]
    if missing_grid:
        raise ValueError(
            f'calibrate requires rule-hold runs for all grid thresholds {CALIBRATION_GRID_DB}; '
            f'missing: {missing_grid}'
        )

    cond_names = ('A', 'B', 'C')
    max_util = {}
    for c in cond_names:
        vals = []
        for g in CALIBRATION_GRID_DB:
            r = by_threshold[round(g, 6)]
            if c not in r['condition_summaries']:
                raise ValueError(f'threshold {g}: missing summary for condition {c}')
            vals.append(float(r['condition_summaries'][c]['mean_d_utility_64']))
        max_util[c] = max(vals)

    grid_records: list[dict] = []
    qualifying: list[tuple[float, int]] = []
    for g in CALIBRATION_GRID_DB:
        r = by_threshold[round(g, 6)]
        cond_detail = {}
        meets_all = True
        total_shadow = 0
        for c in cond_names:
            csum = r['condition_summaries'][c]
            u = float(csum['mean_d_utility_64'])
            loss_pct = float(100.0 * (max_util[c] - u) / max(max_util[c], 1e-12))
            ok = loss_pct <= 0.5 + 1e-12
            meets_all = meets_all and ok
            sh = int(csum['total_shadow_bits'])
            total_shadow += sh
            cond_detail[c] = dict(
                mean_d_utility_64=u,
                loss_from_grid_max_pct=loss_pct,
                within_0p5pct=ok,
                total_shadow_bits=sh,
                validations=int(csum['total_validations']),
                confirms=int(csum['total_confirms']),
            )
        if meets_all:
            qualifying.append((g, total_shadow))
        grid_records.append(
            dict(
                threshold_db=g,
                label=r['label'],
                qualifies_all_conditions=meets_all,
                total_shadow_bits=total_shadow,
                conditions=cond_detail,
                c_precision=_summarize_c_precision(r.get('c_first_probes', [])),
            )
        )

    if qualifying:
        selected_t, _ = min(qualifying, key=lambda item: (item[1], item[0]))
        status = 'calibrated'
    else:
        selected_t = None
        status = 'calibration_constraint_unmet'

    base_c_precision = _summarize_c_precision(by_threshold[0.0].get('c_first_probes', []))
    payload = dict(
        artifact_kind='lcm_benchmark_calibration',
        schema_version=SCHEMA_VERSION,
        suite=bundle['suite'],
        public_plan_sha256=bundle['public_plan_sha256'],
        bank_sha256=bundle['bank_sha256'],
        scores_sha256=bundle['content_sha256'],
        grid_db=list(CALIBRATION_GRID_DB),
        tolerance_pct=0.5,
        status=status,
        selected_threshold_db=selected_t,
        condition_grid_max_utility_64=max_util,
        grid_results=grid_records,
        c_scene_precision=base_c_precision,
    )
    write_json_exclusive(out_path, payload, sign=True)
    return dict(
        out=str(out_path),
        status=status,
        selected_threshold_db=selected_t,
        c_precision_limited=base_c_precision['precision_limited'],
    )
