"""测试共用的合成夹具：小规模地块数据集、固定的用户分配、随机信道仓库、测试模型配置。"""

import hashlib
import json
from pathlib import Path

import numpy as np

from src.data.inspect_parcels import parcel_roles
from src.manager.core.types import EpisodePlan, RowSet
from src.manager.env.measurement import sample_noise

CONFIG = dict(
    encoder='transnet',
    decoder='transnet',
    channel=2,
    nt=32,
    nc=64,
    cr=16,
    d_model=64,
    dim_feedforward=128,
    hidden=2,
    num_blocks=0,
)


def make_fixture(root, count=160):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    n = count * 2
    positions = np.zeros((n, 3), dtype=np.float64)
    positions[:, 0] = np.tile(np.arange(count) * 20.0, 2)
    positions[count:, 1] = 100.0
    valid = np.ones(n, dtype=bool)
    ids = np.arange(n, dtype=np.int64) + 10000
    np.save(root / 'serving_csi.npy', np.ones((n, 1, 32, 64), np.complex64) * (1 + 2j))
    np.save(root / 'ue_positions.npy', positions)
    np.save(root / 'source_ue_indices.npy', ids)
    np.savez(root / 'association.npz', feedback_usable=valid)
    report = b'{"status":"complete"}'
    (root / 'report.json').write_bytes(report)
    parcels = []
    for i in range(2):
        name = f'parcel-{i:04d}'
        rows = np.arange(i * count, (i + 1) * count, dtype=np.int64)
        folder = root / 'parcels' / name
        folder.mkdir(parents=True)
        np.savez(
            folder / 'ue.npz',
            ue_indices=rows,
            feedback_usable=valid[rows],
            ue_positions_m=positions[rows],
            source_ue_indices=ids[rows],
        )
        axis, cuts, masks = parcel_roles(positions[rows], valid[rows])
        parcels.append(
            dict(
                parcel=name,
                kind='parcel',
                role='synthetic',
                total=count,
                usable=count,
                within_parcel=dict(
                    axis='xy'[axis],
                    cuts_m=cuts,
                    counts={k: int(v.sum()) for k, v in masks.items()},
                    row_index_hashes={
                        k: hashlib.sha256(rows[v].astype('<i8').tobytes()).hexdigest()
                        for k, v in masks.items()
                    },
                ),
            )
        )
    groups = {
        k: {'parcels': []}
        for k in ('base_train', 'base_select', 'base_recheck', 'develop', 'final')
    }
    groups['develop']['parcels'] = ['parcel-0000']
    groups['base_recheck']['parcels'] = ['parcel-0001']
    manifest = dict(
        schema_version=1,
        total_rows=n,
        usable_rows=n,
        parcels=parcels,
        report_sha256=hashlib.sha256(report).hexdigest(),
        splits=groups,
    )
    path = root / 'manifest.json'
    path.write_text(json.dumps(manifest), encoding='utf-8')
    return path


def pool(start, n, role):
    rows = np.arange(start, start + n, dtype=np.int64)
    return RowSet(('fixture',) * n, role, rows, rows + 1000)


def plan():
    return EpisodePlan(
        'fixture',
        'fixture',
        pool(0, 32, 'collect'),
        pool(32, 16, 'collect'),
        (pool(48, 8, 'validate'), pool(56, 8, 'validate')),
        (pool(64, 8, 'validate'), pool(72, 8, 'validate')),
        pool(80, 16, 'service'),
        pool(96, 16, 'service'),
        pool(80, 8, 'service'),
        pool(96, 8, 'service'),
    )


class Store:
    def __init__(self):
        self.h = sample_noise((112, 32, 64), 1.0, 333)
        self.reads = 0

    def read_physical(self, rows):
        self.reads += 1
        return self.h[np.asarray(rows)]
