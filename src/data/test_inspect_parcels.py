"""CPU-only checks for deterministic parcel splits; no remote access or RT."""
import unittest
import numpy as np
from src.data.inspect_parcels import order_key, parcel_roles


class ParcelSplitTests(unittest.TestCase):
    def test_spatial_roles_are_disjoint_and_cover_valid_rows(self):
        x, y = np.meshgrid(np.arange(2.5, 102.5, 5), np.arange(2.5, 52.5, 5))
        pos = np.column_stack([x.ravel(), y.ravel(), np.full(x.size, 1.5)])
        valid = np.ones(len(pos), dtype=bool)
        valid[0] = False
        axis, cuts, masks = parcel_roles(pos, valid)
        self.assertEqual(axis, 0)
        self.assertEqual(cuts, [50., 75.])
        stacked = np.stack(list(masks.values()))
        np.testing.assert_array_equal(stacked.sum(axis=0), valid.astype(int))
        self.assertTrue(all(mask.any() for mask in masks.values()))
        for key in ('collect', 'validate', 'service'):
            self.assertTrue(np.all(np.abs(pos[masks[key], axis, None] - cuts) >= 5))

    def test_rule_uses_coordinates_not_input_order(self):
        pos = np.array([[x, y, 1.5] for x in range(0, 100, 5) for y in range(0, 50, 5)])
        valid = np.ones(len(pos), dtype=bool)
        _, _, first = parcel_roles(pos, valid)
        permutation = np.random.default_rng(17).permutation(len(pos))
        _, _, second = parcel_roles(pos[permutation], valid[permutation])
        for key in first:
            np.testing.assert_array_equal(first[key][permutation], second[key])

    def test_empty_or_degenerate_parcel_fails_explicitly(self):
        with self.assertRaises(ValueError):
            parcel_roles(np.zeros((3, 3)), np.zeros(3, dtype=bool))
        with self.assertRaises(ValueError):
            parcel_roles(np.zeros((3, 3)), np.ones(3, dtype=bool))

    def test_hash_order_is_stable(self):
        self.assertEqual(order_key('parcel-0001'), order_key('parcel-0001'))
        self.assertNotEqual(order_key('parcel-0001'), order_key('parcel-0002'))


if __name__ == '__main__':
    unittest.main()
