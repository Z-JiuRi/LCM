"""地块数据测试（合成磁盘数据，不需要真实 CSI 或 torch）：清单校验、分片哈希、抽样与用户分配。"""

import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from src.manager.core.config import RunConfig, with_changes
from src.manager.core.types import ManagerError, RowSet
from src.manager.env.parcels import (
    ParcelStore,
    assert_disjoint,
    choose_rows,
    export_rows,
    load_manifest,
    make_episode_plan,
)
from src.manager.tests.fixtures import make_fixture


class DataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = make_fixture(self.root)
        self.manifest = load_manifest(self.path)
        self.store = ParcelStore(self.root, self.manifest)
        self.addCleanup(self.store.close)

    def test_manifest_roles_disjoint(self):
        pools = {
            r: self.store.parcel_rows('parcel-0000', r)
            for r in ('collect', 'validate', 'service', 'buffer')
        }
        assert_disjoint(pools)
        self.assertEqual(sum(map(len, pools.values())), 160)
        bad = json.loads(self.path.read_text())
        bad['splits']['base_train']['parcels'] = ['parcel-0000']
        self.path.write_text(json.dumps(bad))
        with self.assertRaises(ManagerError) as ctx:
            load_manifest(self.path)
        self.assertEqual(ctx.exception.code, 'split_mismatch')

    def test_unknown_schema_duplicate_parcels_rejected(self):
        bad = json.loads(self.path.read_text())
        bad['schema_version'] = 2
        self.path.write_text(json.dumps(bad))
        with self.assertRaises(ManagerError):
            load_manifest(self.path)
        bad['schema_version'] = 1
        bad['parcels'].append(bad['parcels'][0])
        self.path.write_text(json.dumps(bad))
        with self.assertRaises(ManagerError):
            load_manifest(self.path)

    def test_parcel_rows_hash(self):
        rows = self.store.parcel_rows('parcel-0000', 'collect')
        expected = self.manifest['parcels'][0]['within_parcel']['row_index_hashes']['collect']
        self.assertEqual(rows.split_hash, expected)
        np.testing.assert_array_equal(rows.source_ids, rows.rows + 10000)
        np.testing.assert_array_equal(
            self.store.read_physical(rows), np.ones((len(rows), 32, 64)) * (1 + 2j)
        )
        self.manifest['parcels'][0]['within_parcel']['row_index_hashes']['collect'] = 'tampered'
        store = ParcelStore(self.root, self.manifest)
        self.addCleanup(store.close)
        with self.assertRaises(ManagerError) as ctx:
            store.parcel_rows('parcel-0000', 'collect')
        self.assertEqual(ctx.exception.code, 'split_mismatch')

    def test_failed_constructor_releases_mmap(self):
        bad = dict(self.manifest.data)
        bad['total_rows'] += 1
        with self.assertRaises(ManagerError):
            ParcelStore(self.root, bad)
        with ParcelStore(self.root, self.manifest) as store:
            self.assertEqual(len(store.parcel_rows('parcel-0000')), 160)
        self.assertIsNone(store._h)

    def test_report_hash_rejected(self):
        (self.root / 'report.json').write_text('{"status": "complete"}')
        with self.assertRaises(ManagerError):
            ParcelStore(self.root, self.manifest)

    def test_small_parcel_fails(self):
        pool = self.store.parcel_rows('parcel-0000', 'collect')
        with self.assertRaises(ManagerError) as ctx:
            choose_rows(pool, len(pool) + 1, 17, 'train')
        self.assertEqual(ctx.exception.code, 'insufficient_users')
        cfg = with_changes(
            RunConfig(workspace=str(self.root)),
            parcel_id='parcel-0000',
            train_users=79,
            audit_users=16,
        )
        with self.assertRaises(ManagerError):
            make_episode_plan(self.store, cfg)

    def test_repair_not_new_user(self):
        train = choose_rows(self.store.parcel_rows('parcel-0000', 'collect'), 32, 17, 'train')
        repair = choose_rows(train, 16, 17, 'repair')
        assert_disjoint(dict(train=train, repair=repair))
        with self.assertRaises(ManagerError):
            assert_disjoint(dict(train=train, audit=repair))
        self.assertEqual(len(set(train.rows).union(repair.rows)), 32)

    def test_round_robin_group_selection(self):
        pool = RowSet(
            ('large',) * 6 + ('small',) * 2, 'validate', np.arange(8), np.arange(100, 108)
        )
        selected = choose_rows(pool, 4, 17, 'validation')
        self.assertEqual(selected.parcel_ids.count('large'), 2)
        self.assertEqual(selected.parcel_ids.count('small'), 2)
        np.testing.assert_array_equal(selected.rows, choose_rows(pool, 4, 17, 'validation').rows)

    def test_episode_plan_export_and_disjoint(self):
        cfg = with_changes(RunConfig(workspace=str(self.root)), parcel_id='parcel-0000')
        plan = make_episode_plan(self.store, cfg)
        self.assertEqual(len(plan.train), 32)
        self.assertEqual(len(plan.audit), 16)
        self.assertFalse(
            set(plan.target_validation[0].rows).intersection(plan.target_validation[1].rows)
        )
        self.assertTrue(set(plan.target_post.rows).issubset(plan.target_service.rows))
        target = self.root / 'rows.json'
        export_rows(plan, target)
        with self.assertRaises(ManagerError):
            export_rows(plan, target)
        self.assertEqual(json.loads(target.read_text())['train']['rows'], plan.train.rows.tolist())
