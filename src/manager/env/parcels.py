"""真实地块数据的只读访问与用户分配。

- load_manifest / ParcelStore：读取地块清单与完整 CSI 批次（内存映射，只读），逐项核对计数与哈希。
- choose_rows：按固定种子、按地块轮转抽取用户，不放回、不足即失败。
- make_episode_plan：为一轮实验冻结 train / audit / 验证 / 服务 / 上线后检查用户，并检查互不重叠。
准确信道只通过 ParcelStore.read_physical 读取，只给模拟器、离线准备和评分使用。
"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from src.data.inspect_parcels import parcel_roles

from ..core.types import EpisodePlan, ManagerError, RowSet


def _hash(rows):
    """行号数组（小端 int64）的 SHA-256。"""
    return hashlib.sha256(np.asarray(rows, dtype='<i8').tobytes()).hexdigest()


@dataclass(frozen=True)
class SplitManifest:
    """地块清单内容及其文件哈希；支持按键读取。"""

    data: dict
    sha256: str

    def __getitem__(self, key):
        return self.data[key]

    def get(self, key, default=None):
        return self.data.get(key, default)


def load_manifest(path):
    """读取地块清单；拒绝未知版本、重复地块、未知分组或分组之间重叠。"""
    try:
        raw = Path(path).read_bytes()
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise ManagerError('io_error', str(exc)) from exc
    if data.get('schema_version') != 1:
        raise ManagerError('invalid_input', 'Unknown split manifest schema')
    names = [p['parcel'] for p in data['parcels']]
    if len(set(names)) != len(names):
        raise ManagerError('split_mismatch', 'Duplicate parcels')
    assigned = set()
    for group, entry in data['splits'].items():
        if group not in ('base_train', 'base_select', 'base_recheck', 'develop', 'final'):
            raise ManagerError('split_mismatch', 'Unknown split group')
        members = entry['parcels']
        if (
            len(set(members)) != len(members)
            or assigned.intersection(members)
            or set(members) - set(names)
        ):
            raise ManagerError('split_mismatch', 'Overlapping or unknown split parcels')
        assigned.update(members)
    return SplitManifest(data, hashlib.sha256(raw).hexdigest())


class ParcelStore:
    """完整 CSI 批次的只读视图；构造时校验所有元数据，失败会释放内存映射。"""

    def __init__(self, root, manifest):
        self._h = None
        try:
            self._open(root, manifest)
        except Exception:
            self.close()
            raise

    def _open(self, root, manifest):
        """打开批次：核对 report 状态与哈希、数组形状/类型、有效用户数与清单一致。"""
        self.root = Path(root).resolve()
        self.manifest = load_manifest(manifest) if isinstance(manifest, (str, Path)) else manifest
        self._parcels = {p['parcel']: p for p in self.manifest['parcels']}
        try:
            report = (self.root / 'report.json').read_bytes()
            if json.loads(report).get('status') != 'complete':
                raise ManagerError('split_mismatch', 'Incomplete source run')
            if hashlib.sha256(report).hexdigest() != self.manifest['report_sha256']:
                raise ManagerError('split_mismatch', 'Source report hash mismatch')
            self._h = np.load(self.root / 'serving_csi.npy', mmap_mode='r', allow_pickle=False)
            self._positions = np.load(self.root / 'ue_positions.npy', allow_pickle=False)
            self._ids = np.load(self.root / 'source_ue_indices.npy', allow_pickle=False)
            with np.load(self.root / 'association.npz', allow_pickle=False) as a:
                self._valid = a['feedback_usable'].copy()
        except (OSError, ValueError, KeyError) as exc:
            raise ManagerError('io_error', str(exc)) from exc
        n = len(self._h)
        if self._h.shape != (n, 1, 32, 64) or self._h.dtype != np.complex64:
            raise ManagerError('invalid_input', 'Expected complex64 [N,1,32,64] physical CSI')
        if self._valid.shape != (n,) or self._valid.dtype != bool or self._ids.shape != (n,):
            raise ManagerError('invalid_input', 'Invalid association or source IDs')
        if not np.issubdtype(self._ids.dtype, np.integer) or len(np.unique(self._ids)) != n:
            raise ManagerError('split_mismatch', 'Duplicate/noninteger source IDs')
        if (
            self._positions.ndim != 2
            or len(self._positions) != n
            or not np.isfinite(self._positions).all()
        ):
            raise ManagerError('nonfinite', 'Invalid positions')
        if (
            n != self.manifest['total_rows']
            or int(self._valid.sum()) != self.manifest['usable_rows']
        ):
            raise ManagerError('split_mismatch', 'Source counts differ from manifest')
        self._cache = {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def close(self):
        """释放只读内存映射（Windows 上删除测试夹具前必须先释放）。"""
        if getattr(self, '_h', None) is not None:
            self._h._mmap.close()
            self._h = None

    def parcel_rows(self, parcel_id, role=None):
        """返回一个地块的全部有效用户，或其中某一片（collect/validate/service/buffer）。

        取分片时重新调用 parcel_roles 切分，并与清单中的计数和行号哈希比对；结果按 (地块, 片) 缓存。
        """
        if (
            parcel_id not in self._parcels
            or Path(parcel_id).name != parcel_id
            or parcel_id in ('.', '..')
        ):
            raise ManagerError('invalid_input', 'Unknown parcel')
        if role not in (None, 'collect', 'validate', 'service', 'buffer'):
            raise ManagerError('invalid_input', 'Unknown within-parcel role')
        cache_key = (parcel_id, role)
        if cache_key in self._cache:
            return self._cache[cache_key]
        try:
            with np.load(self.root / 'parcels' / parcel_id / 'ue.npz', allow_pickle=False) as a:
                rows = np.asarray(a['ue_indices'])
                ok, pos, ids = a['feedback_usable'], a['ue_positions_m'], a['source_ue_indices']
                if (
                    rows.ndim != 1
                    or not np.issubdtype(rows.dtype, np.integer)
                    or len(np.unique(rows)) != len(rows)
                    or np.any(rows < 0)
                    or np.any(rows >= len(self._h))
                ):
                    raise ManagerError('split_mismatch', 'Invalid global parcel rows')
                if not (
                    np.array_equal(ok, self._valid[rows])
                    and np.array_equal(pos, self._positions[rows])
                    and np.array_equal(ids, self._ids[rows])
                ):
                    raise ManagerError('split_mismatch', 'Parcel metadata differs from source')
                entry = self._parcels[parcel_id]
                if len(rows) != entry['total'] or int(ok.sum()) != entry['usable']:
                    raise ManagerError('split_mismatch', 'Parcel counts mismatch')
                if role is not None:
                    _, _, masks = parcel_roles(pos, ok)
                    for name, mask in masks.items():
                        expected = entry['within_parcel']
                        if (
                            int(mask.sum()) != expected['counts'][name]
                            or _hash(rows[mask]) != expected['row_index_hashes'][name]
                        ):
                            raise ManagerError(
                                'split_mismatch', 'Within-parcel row hash/count mismatch'
                            )
                    ok = masks[role]
                chosen = np.asarray(rows[ok], dtype=np.int64)
        except (OSError, ValueError, KeyError) as exc:
            raise ManagerError('split_mismatch', str(exc)) from exc
        result = RowSet(
            tuple(parcel_id for _ in chosen),
            role or 'all',
            chosen,
            self._ids[chosen].astype(np.int64),
            _hash(chosen),
        )
        self._cache[cache_key] = result
        return result

    def group_rows(self, group, role=None):
        """合并一个划分组（如 base_recheck）里所有地块的用户；重复导出视为错误。"""
        if group not in self.manifest['splits']:
            raise ManagerError('invalid_input', 'Unknown parcel group')
        pools = [self.parcel_rows(p, role) for p in self.manifest['splits'][group]['parcels']]
        if not pools or not sum(map(len, pools)):
            raise ManagerError('insufficient_users', 'Group has no valid users')
        rows = np.concatenate([p.rows for p in pools])
        ids = np.concatenate([p.source_ids for p in pools])
        if len(np.unique(rows)) != len(rows) or len(np.unique(ids)) != len(ids):
            raise ManagerError('split_mismatch', 'Duplicate exported users')
        return RowSet(
            tuple(x for p in pools for x in p.parcel_ids), role or 'all', rows, ids, _hash(rows)
        )

    def read_physical(self, rows):
        """按全局行号读取准确信道 complex64[N, NT, NC]；只允许有效用户且值有限。"""
        if isinstance(rows, RowSet):
            if rows.role not in ('all', 'collect', 'validate', 'service', 'buffer'):
                raise ManagerError('invalid_input', 'Unauthorized row role')
            rows = rows.rows
        rows = np.asarray(rows)
        if (
            rows.ndim != 1
            or not np.issubdtype(rows.dtype, np.integer)
            or np.any(rows < 0)
            or np.any(rows >= len(self._h))
        ):
            raise ManagerError('invalid_input', 'Invalid physical row indices')
        if not self._valid[rows].all():
            raise ManagerError('invalid_input', 'Unusable CSI row')
        h = np.asarray(self._h[rows, 0], dtype=np.complex64)
        if not np.isfinite(h).all():
            raise ManagerError('nonfinite', 'Nonfinite physical CSI')
        return h


def choose_rows(pool, count, seed, purpose, excluded=()):
    """从用户池中确定性地抽取 count 个用户。

    同一地块内按 SHA-256(seed:purpose:行号) 排序，地块之间轮转取用，保证小地块也有覆盖；
    excluded 中的用户不参与；可用人数不足时报 insufficient_users，不截短。
    """
    if type(count) is not int or count < 0:
        raise ManagerError('invalid_input', 'Count must be nonnegative integer')
    if (
        len(pool.rows) != len(pool.source_ids)
        or len(np.unique(pool.rows)) != len(pool)
        or len(np.unique(pool.source_ids)) != len(pool)
    ):
        raise ManagerError('split_mismatch', 'Invalid/duplicate pool users')
    parcels = pool.parcel_ids
    if len(parcels) == 1:
        parcels = parcels * len(pool)
    if len(parcels) != len(pool):
        raise ManagerError('invalid_input', 'parcel_ids must identify each row')
    excluded = set(
        np.asarray(excluded.rows if isinstance(excluded, RowSet) else excluded).reshape(-1).tolist()
    )
    groups = {}
    for i, row in enumerate(pool.rows):
        if int(row) not in excluded:
            groups.setdefault(parcels[i], []).append(i)
    key = lambda value: hashlib.sha256(f'{seed}:{purpose}:{value}'.encode()).hexdigest()
    for indices in groups.values():
        indices.sort(key=lambda i: (key(int(pool.rows[i])), int(pool.rows[i])))
    names = sorted(groups, key=key)
    order = []
    for j in range(max((len(v) for v in groups.values()), default=0)):
        order.extend(groups[p][j] for p in names if j < len(groups[p]))
    if len(order) < count:
        raise ManagerError(
            'insufficient_users', f'{purpose}: requested {count}, available {len(order)}'
        )
    take = np.asarray(order[:count], dtype=np.int64)
    rows = pool.rows[take].astype(np.int64)
    return RowSet(
        tuple(parcels[i] for i in take),
        pool.role,
        rows,
        pool.source_ids[take].astype(np.int64),
        _hash(rows),
    )


def assert_disjoint(named_sets):
    """检查各用途用户互不重叠；唯一例外是 repair 必须是 train 的子集（复测不是新用户）。"""
    items = list(named_sets.items())
    for i, (name, rows) in enumerate(items):
        if len(np.unique(rows.rows)) != len(rows) or len(np.unique(rows.source_ids)) != len(rows):
            raise ManagerError('split_mismatch', 'Repeated users within ' + name)
        for other, pool in items[i + 1 :]:
            overlap = set(rows.rows).intersection(pool.rows) or set(rows.source_ids).intersection(
                pool.source_ids
            )
            if not overlap:
                continue
            # 复测只替换已有训练用户的标签，不产生新用户
            if {name, other} == {'train', 'repair'}:
                train, repair = (rows, pool) if name == 'train' else (pool, rows)
                if set(repair.rows).issubset(train.rows) and set(repair.source_ids).issubset(
                    train.source_ids
                ):
                    continue
            raise ManagerError('split_mismatch', f'User overlap: {name}/{other}')


def make_episode_plan(store, cfg):
    """为一轮实验冻结用户分配。

    训练/审计取自目标地块 collect 片；每个候选一组验证用户（目标地块 validate 片 + 保留检查组
    validate 片，各候选之间不复用）；服务用户为目标地块与保留组的 service 片全部用户，
    上线后检查用户从服务片中预先选定。development 只能用开发组地块，final 只能用最终组。
    """
    allowed = 'final' if cfg.run.mode == 'final' else 'develop'
    if cfg.run.parcel_id not in store.manifest['splits'][allowed]['parcels']:
        raise ManagerError('split_mismatch', 'Target parcel is not in the permitted split')
    collect = store.parcel_rows(cfg.run.parcel_id, 'collect')
    train = choose_rows(collect, cfg.budget.train_users, cfg.run.seed, 'train')
    audit = choose_rows(collect, cfg.budget.audit_users, cfg.run.seed, 'audit', train.rows)
    target = store.parcel_rows(cfg.run.parcel_id, 'validate')
    retained = store.group_rows('base_recheck', 'validate')
    tv, rv, used_t, used_r = [], [], [], []
    for attempt in range(cfg.budget.candidate_limit):
        tv.append(
            choose_rows(
                target,
                cfg.budget.validation_users,
                cfg.run.seed,
                f'target-validation-{attempt}',
                used_t,
            )
        )
        rv.append(
            choose_rows(
                retained,
                cfg.budget.validation_users,
                cfg.run.seed,
                f'retained-validation-{attempt}',
                used_r,
            )
        )
        used_t.extend(tv[-1].rows.tolist())
        used_r.extend(rv[-1].rows.tolist())
    ts = store.parcel_rows(cfg.run.parcel_id, 'service')
    rs = store.group_rows('base_recheck', 'service')
    # 服务顺序只冻结一次；每个服务窗口都服务全部预分配用户
    ts = choose_rows(ts, len(ts), cfg.run.seed, 'target-service')
    rs = choose_rows(rs, len(rs), cfg.run.seed, 'retained-service')
    tp = choose_rows(ts, cfg.budget.post_users, cfg.run.seed, 'target-post')
    rp = choose_rows(rs, cfg.budget.post_users, cfg.run.seed, 'retained-post')
    assert_disjoint(
        dict(
            train=train,
            audit=audit,
            target_service=ts,
            retained_service=rs,
            **{f'target_validate_{i}': p for i, p in enumerate(tv)},
            **{f'retained_validate_{i}': p for i, p in enumerate(rv)},
        )
    )
    return EpisodePlan(
        cfg.run.exp_name, cfg.run.parcel_id, train, audit, tuple(tv), tuple(rv), ts, rs, tp, rp
    )


def export_rows(plan, path):
    """把用户分配写成新的 rows.json（不覆盖已有文件）。"""

    def encode(pool):
        return dict(
            parcel_ids=list(pool.parcel_ids),
            role=pool.role,
            rows=pool.rows.tolist(),
            source_ids=pool.source_ids.tolist(),
            split_hash=pool.split_hash,
        )

    record = dict(episode_id=plan.episode_id, parcel_id=plan.parcel_id)
    for name in (
        'train',
        'audit',
        'target_service',
        'retained_service',
        'target_post',
        'retained_post',
    ):
        record[name] = encode(getattr(plan, name))
    for name in ('target_validation', 'retained_validation'):
        record[name] = [encode(p) for p in getattr(plan, name)]
    try:
        with Path(path).open('x', encoding='utf-8') as f:
            json.dump(record, f, indent=2, ensure_ascii=False)
            f.write('\n')
    except OSError as exc:
        raise ManagerError('io_error', str(exc)) from exc
