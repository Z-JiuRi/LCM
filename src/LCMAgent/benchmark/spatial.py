"""25 m 空间块划分、主轴端留出 D、5 m/25 m 距离过滤与确定性抽样。"""

import hashlib
import math
from dataclasses import dataclass

import numpy as np

from ..env.measurement import derive_seed
from .common import (
    BLOCK_M,
    D_BUFFER_M,
    MIN_BLOCKS,
    SENSITIVITY_DIST_M,
    WINDOW_SIZE,
)


@dataclass(frozen=True)
class BlockGroup:
    bx: int
    by: int
    local_rows: tuple[int, ...]


def principal_axis(xy: np.ndarray) -> np.ndarray:
    """计算二维有效位置的第一主轴，最大绝对值分量取正，同值或各向同性取 +x。"""
    pts = np.asarray(xy, dtype=np.float64)
    if pts.ndim != 2 or pts.shape[1] != 2 or len(pts) == 0:
        raise ValueError('xy must be a nonempty [N, 2] array')
    if not np.isfinite(pts).all():
        raise ValueError('xy contains nonfinite coordinates')
    if len(pts) == 1:
        return np.array([1.0, 0.0], dtype=np.float64)
    centered = pts - pts.mean(axis=0, keepdims=True)
    cov = (centered.T @ centered) / len(pts)
    scale = max(1.0, float(np.abs(cov).max()))
    if abs(cov[0, 0] - cov[1, 1]) <= 1e-12 * scale and abs(cov[0, 1]) <= 1e-12 * scale:
        return np.array([1.0, 0.0], dtype=np.float64)
    eigvals, eigvecs = np.linalg.eigh(cov)
    if abs(float(eigvals[1] - eigvals[0])) <= 1e-12 * max(1.0, abs(float(eigvals[1]))):
        return np.array([1.0, 0.0], dtype=np.float64)
    axis = eigvecs[:, 1].astype(np.float64)
    norm = float(np.linalg.norm(axis))
    if norm <= 0:
        return np.array([1.0, 0.0], dtype=np.float64)
    axis = axis / norm
    if abs(axis[0]) >= abs(axis[1]) - 1e-12:
        if axis[0] < 0:
            axis = -axis
    elif axis[1] < 0:
        axis = -axis
    return axis


def _build_blocks(
    local_rows: np.ndarray, xy: np.ndarray, block_m: float = BLOCK_M
) -> list[BlockGroup]:
    bcoords = np.floor(xy / block_m).astype(np.int64)
    buckets: dict[tuple[int, int], list[int]] = {}
    for row, (bx, by) in zip(local_rows.tolist(), bcoords.tolist()):
        buckets.setdefault((int(bx), int(by)), []).append(int(row))
    return [
        BlockGroup(bx, by, tuple(sorted(rows)))
        for (bx, by), rows in sorted(buckets.items(), key=lambda kv: kv[0])
    ]


def _allocate_balanced_groups(
    blocks: list[BlockGroup], n_groups: int, min_blocks: int = MIN_BLOCKS
) -> tuple[list[list[BlockGroup]], list[int]]:
    ordered = sorted(blocks, key=lambda b: (-len(b.local_rows), b.bx, b.by))
    groups: list[list[BlockGroup]] = [[] for _ in range(n_groups)]
    counts = [0] * n_groups
    for blk in ordered:
        under = [g for g in range(n_groups) if len(groups[g]) < min_blocks]
        candidates = under if under else list(range(n_groups))
        target = min(candidates, key=lambda g: (counts[g], g))
        groups[target].append(blk)
        counts[target] += len(blk.local_rows)
    for g in range(n_groups):
        groups[g].sort(key=lambda b: (b.bx, b.by))
    return groups, counts


def _sample_online_group(
    parcel_id: str,
    group_index: int,
    blocks: list[BlockGroup],
    seed: int,
    window_size: int = WINDOW_SIZE,
) -> list[int]:
    """按块字典序组织，置换块并每块随机取一点，其余按本地行升序均匀无放回补齐。"""
    lex_blocks = sorted(blocks, key=lambda b: (b.bx, b.by))
    all_rows = sorted({r for b in lex_blocks for r in b.local_rows})
    if len(all_rows) < window_size:
        raise ValueError(
            f'{parcel_id} group {group_index}: only {len(all_rows)} rows (< {window_size})'
        )
    rng = np.random.default_rng(derive_seed(seed, parcel_id, group_index, 'sample', 'abc', 0))
    perm = rng.permutation(len(lex_blocks)).tolist()
    chosen: list[int] = []
    for idx in perm[:window_size]:
        blk_rows = lex_blocks[idx].local_rows
        pick = int(blk_rows[int(rng.integers(0, len(blk_rows)))])
        chosen.append(pick)
    need = window_size - len(chosen)
    if need > 0:
        chosen_set = set(chosen)
        remaining = np.asarray([r for r in all_rows if r not in chosen_set], dtype=np.int64)
        extra = rng.choice(remaining, size=need, replace=False).tolist()
        chosen.extend(int(r) for r in extra)
    return chosen


def partition_parcel_standard(
    parcel_code: str,
    parcel_id: str,
    ids: np.ndarray,
    usable: np.ndarray,
    positions: np.ndarray,
    *,
    seed: int = 42,
    block_m: float = BLOCK_M,
    min_blocks: int = MIN_BLOCKS,
    window_size: int = WINDOW_SIZE,
    buffer_m: float = D_BUFFER_M,
) -> dict:
    """标准四组划分（D 主轴端留出 + 5m 过滤 + A/B/C 容量均衡互斥块）。"""
    usable_rows = np.flatnonzero(usable)
    if len(usable_rows) < 4 * window_size:
        raise ValueError(
            f'{parcel_id}: insufficient usable UEs ({len(usable_rows)} < {4 * window_size})'
        )
    xy_all = positions[:, :2].astype(np.float64)
    usable_xy = xy_all[usable_rows]
    axis = principal_axis(usable_xy)
    blocks = _build_blocks(usable_rows, usable_xy, block_m=block_m)
    if len(blocks) < 4 * min_blocks:
        raise ValueError(
            f'{parcel_id}: insufficient spatial blocks ({len(blocks)} < {4 * min_blocks})'
        )

    take_large = (hashlib.sha256(f'lcm-bm-v2:{parcel_code}'.encode('utf-8')).digest()[0] % 2) == 1

    def sort_key(blk: BlockGroup) -> tuple[float, int, int]:
        cx = (blk.bx + 0.5) * block_m
        cy = (blk.by + 0.5) * block_m
        proj = float(cx * axis[0] + cy * axis[1])
        return (-proj if take_large else proj, blk.bx, blk.by)

    projected = sorted(blocks, key=sort_key)
    n_d_blocks = max(min_blocks, math.ceil(len(blocks) / 4))
    d_blocks = sorted(projected[:n_d_blocks], key=lambda b: (b.bx, b.by))
    rest_blocks = projected[n_d_blocks:]

    d_rows = sorted(r for b in d_blocks for r in b.local_rows)
    if len(d_blocks) < min_blocks or len(d_rows) < window_size:
        raise ValueError(
            f'{parcel_id}: D capacity failed ({len(d_blocks)} blocks, {len(d_rows)} rows)'
        )

    d_xy = xy_all[d_rows]
    filtered_blocks: list[BlockGroup] = []
    removed_5m = 0
    min_cross_dist = float('inf')
    for blk in rest_blocks:
        kept: list[int] = []
        for r in blk.local_rows:
            dists = np.hypot(d_xy[:, 0] - xy_all[r, 0], d_xy[:, 1] - xy_all[r, 1])
            dmin = float(dists.min())
            if dmin < buffer_m:
                removed_5m += 1
            else:
                kept.append(r)
                if dmin < min_cross_dist:
                    min_cross_dist = dmin
        if kept:
            filtered_blocks.append(BlockGroup(blk.bx, blk.by, tuple(sorted(kept))))

    if len(filtered_blocks) < 3 * min_blocks:
        raise ValueError(f'{parcel_id}: online blocks ({len(filtered_blocks)}) < {3 * min_blocks}')

    abc_groups, abc_counts = _allocate_balanced_groups(filtered_blocks, 3, min_blocks=min_blocks)
    for g, name in enumerate(('A', 'B', 'C')):
        if len(abc_groups[g]) < min_blocks or abc_counts[g] < window_size:
            raise ValueError(
                f'{parcel_id}: group {name} capacity failed '
                f'({len(abc_groups[g])} blocks, {abc_counts[g]} rows)'
            )

    windows = {}
    for g, name in enumerate(('A', 'B', 'C')):
        sampled_rows = _sample_online_group(
            parcel_id, g, abc_groups[g], seed=seed, window_size=window_size
        )
        sampled_xy = xy_all[sampled_rows]
        sampled_b = np.unique(np.floor(sampled_xy / block_m).astype(np.int64), axis=0)
        if len(sampled_b) < min_blocks:
            raise ValueError(f'{parcel_id}: sampled group {name} covered < {min_blocks} blocks')
        windows[name] = dict(
            group_index=g,
            pool_blocks=[[b.bx, b.by] for b in abc_groups[g]],
            pool_count=int(abc_counts[g]),
            local_rows=sampled_rows,
            ue_ids=[int(ids[r]) for r in sampled_rows],
            sampled_block_count=int(len(sampled_b)),
        )

    return dict(
        parcel_code=parcel_code,
        parcel_id=parcel_id,
        d_available=True,
        principal_axis=[float(axis[0]), float(axis[1])],
        d_end='large' if take_large else 'small',
        total_blocks=len(blocks),
        removed_lt_5m_count=int(removed_5m),
        min_online_pool_to_d_m=None if not math.isfinite(min_cross_dist) else float(min_cross_dist),
        online_windows=windows,
        private_d=dict(
            parcel_code=parcel_code,
            parcel_id=parcel_id,
            d_available=True,
            blocks=[[b.bx, b.by] for b in d_blocks],
            block_count=len(d_blocks),
            local_rows=d_rows,
            ue_ids=[int(ids[r]) for r in d_rows],
            positions_xy=[[float(xy_all[r, 0]), float(xy_all[r, 1])] for r in d_rows],
        ),
    )


def partition_parcel_small(
    parcel_code: str,
    parcel_id: str,
    ids: np.ndarray,
    usable: np.ndarray,
    positions: np.ndarray,
    *,
    seed: int = 42,
    block_m: float = BLOCK_M,
    min_blocks: int = MIN_BLOCKS,
    window_size: int = WINDOW_SIZE,
) -> dict:
    """小地块压力测试划分：若能满足标准四组则保留 D，否则优先分配最多三个互斥在线组，D 标缺失。"""
    try:
        return partition_parcel_standard(
            parcel_code,
            parcel_id,
            ids,
            usable,
            positions,
            seed=seed,
            block_m=block_m,
            min_blocks=min_blocks,
            window_size=window_size,
        )
    except ValueError as std_err:
        reason = str(std_err)

    usable_rows = np.flatnonzero(usable)
    if len(usable_rows) == 0:
        return dict(
            parcel_code=parcel_code,
            parcel_id=parcel_id,
            d_available=False,
            d_missing_reason='no_usable_ues',
            total_blocks=0,
            online_windows={},
            private_d=dict(
                parcel_code=parcel_code,
                parcel_id=parcel_id,
                d_available=False,
                d_missing_reason='no_usable_ues',
                blocks=[],
                block_count=0,
                local_rows=[],
                ue_ids=[],
                positions_xy=[],
            ),
        )

    xy_all = positions[:, :2].astype(np.float64)
    blocks = _build_blocks(usable_rows, xy_all[usable_rows], block_m=block_m)
    # 尝试 n_groups = 3, 2, 1，寻找最多可满足每组 >= min_blocks 且 >= window_size 的互斥组数
    chosen_groups: list[list[BlockGroup]] = []
    for k in (3, 2, 1):
        if len(blocks) < k * min_blocks or len(usable_rows) < k * window_size:
            continue
        cand_groups, cand_counts = _allocate_balanced_groups(blocks, k, min_blocks=min_blocks)
        if all(
            len(cand_groups[g]) >= min_blocks and cand_counts[g] >= window_size for g in range(k)
        ):
            chosen_groups = cand_groups
            break

    windows = {}
    names = ('A', 'B', 'C')
    if chosen_groups:
        for g, grp in enumerate(chosen_groups):
            sampled_rows = _sample_online_group(
                parcel_id, g, grp, seed=seed, window_size=window_size
            )
            sampled_xy = xy_all[sampled_rows]
            sampled_b = np.unique(np.floor(sampled_xy / block_m).astype(np.int64), axis=0)
            windows[names[g]] = dict(
                group_index=g,
                pool_blocks=[[b.bx, b.by] for b in grp],
                pool_count=int(sum(len(b.local_rows) for b in grp)),
                local_rows=sampled_rows,
                ue_ids=[int(ids[r]) for r in sampled_rows],
                sampled_block_count=int(len(sampled_b)),
            )
    else:
        # 连单个 4 块 16 点窗口都不满足时，形成 1 个有限证据窗口以测试证据不足保持逻辑
        take_n = min(window_size, len(usable_rows))
        rng = np.random.default_rng(derive_seed(seed, parcel_id, 0, 'sample', 'abc', 0))
        sampled_rows = sorted(
            int(r) for r in rng.choice(usable_rows, size=take_n, replace=False).tolist()
        )
        sampled_xy = xy_all[sampled_rows]
        sampled_b = np.unique(np.floor(sampled_xy / block_m).astype(np.int64), axis=0)
        windows['A'] = dict(
            group_index=0,
            pool_blocks=[[b.bx, b.by] for b in blocks],
            pool_count=int(len(usable_rows)),
            local_rows=sampled_rows,
            ue_ids=[int(ids[r]) for r in sampled_rows],
            sampled_block_count=int(len(sampled_b)),
        )

    return dict(
        parcel_code=parcel_code,
        parcel_id=parcel_id,
        d_available=False,
        d_missing_reason=reason,
        total_blocks=len(blocks),
        online_windows=windows,
        private_d=dict(
            parcel_code=parcel_code,
            parcel_id=parcel_id,
            d_available=False,
            d_missing_reason=reason,
            blocks=[],
            block_count=0,
            local_rows=[],
            ue_ids=[],
            positions_xy=[],
        ),
    )


def filter_d_25m(
    d_xy: np.ndarray,
    online_xy: np.ndarray,
    *,
    min_dist_m: float = SENSITIVITY_DIST_M,
    block_m: float = BLOCK_M,
    min_blocks: int = MIN_BLOCKS,
    min_points: int = WINDOW_SIZE,
) -> dict:
    """相对于实际选入的在线位置过滤 D（>= 25 m），返回保留掩码、点数、块数及稀疏标记。"""
    d_pts = np.asarray(d_xy, dtype=np.float64)
    on_pts = np.asarray(online_xy, dtype=np.float64)
    if len(d_pts) == 0:
        return dict(
            mask=[],
            retained_points=0,
            retained_blocks=0,
            sparse=True,
            min_cross_distance_m=None,
        )
    if len(on_pts) == 0:
        b = np.unique(np.floor(d_pts / block_m).astype(np.int64), axis=0)
        sparse = len(d_pts) < min_points or len(b) < min_blocks
        return dict(
            mask=[True] * len(d_pts),
            retained_points=int(len(d_pts)),
            retained_blocks=int(len(b)),
            sparse=bool(sparse),
            min_cross_distance_m=None,
        )
    diff_x = d_pts[:, None, 0] - on_pts[None, :, 0]
    diff_y = d_pts[:, None, 1] - on_pts[None, :, 1]
    min_dists = np.hypot(diff_x, diff_y).min(axis=1)
    mask = min_dists >= min_dist_m
    kept_pts = d_pts[mask]
    kept_blocks = (
        0
        if len(kept_pts) == 0
        else int(len(np.unique(np.floor(kept_pts / block_m).astype(np.int64), axis=0)))
    )
    retained_n = int(mask.sum())
    return dict(
        mask=mask.tolist(),
        retained_points=retained_n,
        retained_blocks=kept_blocks,
        sparse=bool(retained_n < min_points or kept_blocks < min_blocks),
        min_cross_distance_m=float(min_dists.min()),
    )
