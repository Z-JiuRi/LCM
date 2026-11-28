"""Read-only parcel inventory and proposed experiment split; no RT or training.

Run from the repository root:
  python -m src.data.inspect_parcels --data-root /absolute/path/to/run
Only --output writes a NEW local JSON report; source arrays are never modified.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path

import numpy as np

SPLIT_SEED = "WirelessTrust-parcel-v1:20261106"


def order_key(parcel_id: str) -> str:
    return hashlib.sha256(f"{SPLIT_SEED}:{parcel_id}".encode()).hexdigest()


def parcel_roles(positions: np.ndarray, valid: np.ndarray):
    """Split valid rows into spatial strips using position ONLY, never CSI scores.

50/25/25 percent of distinct coordinate levels along the wider horizontal axis;
exclude points less than 5 m from either internal split boundary.
"""
    points = positions[valid, :2]
    if not len(points):
        raise ValueError("Parcel has no usable positions")
    axis = int(np.argmax(np.ptp(points, axis=0)))
    levels = np.unique(points[:, axis])
    if len(levels) < 4:
        raise ValueError("Too few distinct positions to form three spatial strips")
    k1, k2 = len(levels) // 2, 3 * len(levels) // 4
    cuts = [(levels[k - 1] + levels[k]) / 2 for k in (k1, k2)]
    v = positions[:, axis]
    buffer = valid & ((np.abs(v - cuts[0]) < 5) | (np.abs(v - cuts[1]) < 5))
    keep = valid & ~buffer
    masks = {
        "collect": keep & (v < cuts[0]),
        "validate": keep & (v >= cuts[0]) & (v < cuts[1]),
        "service": keep & (v >= cuts[1]),
        "buffer": buffer,
    }
    return axis, cuts, masks


def inspect(root: Path) -> dict:
    root = root.resolve()
    report = json.loads((root / "report.json").read_text(encoding="utf-8"))
    if report.get("status") != "complete":
        raise ValueError("Source run is not complete")
    catalog = json.loads((root / "parcel-catalog.json").read_text(encoding="utf-8"))
    h = np.load(root / "serving_csi.npy", mmap_mode="r", allow_pickle=False)
    pos = np.load(root / "ue_positions.npy", allow_pickle=False)
    ids = np.load(root / "source_ue_indices.npy", allow_pickle=False)
    labels = np.load(root / "ue_parcel_index.npy", allow_pickle=False)
    with np.load(root / "association.npz", allow_pickle=False) as a:
        valid = a["feedback_usable"].copy()
        frequencies = a["frequencies_hz"].copy()
    if h.shape != (len(pos), 1, 32, 64) or h.dtype != np.complex64:
        raise ValueError("Expected complex64 CSI [N,1,32,64]")
    if valid.dtype != np.dtype(bool) or valid.shape != (len(h),):
        raise ValueError("Invalid usability mask")
    if len(np.unique(ids)) != len(ids) or not np.isfinite(pos).all():
        raise ValueError("Duplicate source IDs or invalid positions")
    rows, seen = [], []
    for group in catalog["groups"]:
        name = group["directory"]
        if Path(name).name != name or name in (".", ".."):
            raise ValueError("Invalid parcel directory")
        folder = root / "parcels" / name
        with np.load(folder / "ue.npz", allow_pickle=False) as a:
            indices = a["ue_indices"].copy()
            ok = a["feedback_usable"].copy()
            p = a["ue_positions_m"].copy()
            np.testing.assert_array_equal(ok, valid[indices])
            np.testing.assert_array_equal(a["source_ue_indices"], ids[indices])
            np.testing.assert_array_equal(p, pos[indices])
            np.testing.assert_array_equal(labels[indices], group["group_index"])
            stored = np.load(folder / "csi.npy", mmap_mode="r", allow_pickle=False)
            if stored.shape != (len(indices), 2, 32, 64):
                raise ValueError(f"Invalid parcel CSI shape: {name}")
            errors = []
            # Three deterministic samples per group, not a full raw-path audit.
            usable_rows = np.flatnonzero(ok)
            selected = usable_rows[np.linspace(0, len(usable_rows) - 1,
                                              min(3, len(usable_rows)), dtype=int)]
            for j in selected:
                normalized = stored[j, 0] + 1j * stored[j, 1]
                restored = normalized * a["rms"][j] * np.exp(
                    -2j * np.pi * frequencies[None, :] * a["tau_ref_s"][j])
                raw = h[indices[j], 0]
                error = float(np.sum(abs(restored - raw) ** 2) / np.sum(abs(raw) ** 2))
                if not np.isfinite(error) or error > 1e-10:
                    raise ValueError(f"Parcel/raw CSI mismatch: {name}")
                errors.append(error)
        seen.extend(indices.tolist())
        row = {"parcel": name, "role": group.get("role"), "kind": group["kind"],
               "total": len(indices), "usable": int(ok.sum()),
               "sampled_restore_nmse_max": max(errors) if errors else None}
        if group["kind"] == "parcel":
            axis, cuts, masks = parcel_roles(p, ok)
            row["within_parcel"] = {
                "axis": "xy"[axis], "cuts_m": [float(c) for c in cuts],
                "counts": {k: int(v.sum()) for k, v in masks.items()},
                "row_index_hashes": {k: hashlib.sha256(
                    np.asarray(indices[v], dtype="<i8").tobytes()).hexdigest()
                    for k, v in masks.items()},
            }
        rows.append(row)
    if sorted(seen) != list(range(len(h))):
        raise ValueError("Parcel row mapping is not a one-to-one cover of the run")
    grouped = defaultdict(list)
    for row in rows:
        if row["kind"] == "parcel":
            grouped[row["role"]].append(row["parcel"])
    sets = {k: [] for k in ["base_train", "base_select", "base_recheck", "develop", "final"]}
    for role, names in sorted(grouped.items()):
        names.sort(key=order_key)
        n = len(names)
        n_dev = max(1, round(n * .2)) if n >= 3 else 0
        n_final = n_dev
        sets["develop"].extend(names[:n_dev])
        sets["final"].extend(names[n_dev:n_dev + n_final])
        base = names[n_dev + n_final:]
        # Reserve whole parcels for base checkpoint choice and old-task recheck.
        if len(base) >= 3:
            sets["base_select"].append(base[0])
            sets["base_recheck"].append(base[1])
            base = base[2:]
        sets["base_train"].extend(base)
    lookup = {r["parcel"]: r for r in rows}
    splits = {}
    for key, names in sets.items():
        names.sort()
        splits[key] = {"parcels": names, "parcel_count": len(names),
                       "usable": sum(lookup[n]["usable"] for n in names)}
        if key in ("base_recheck", "develop", "final"):
            splits[key]["within_counts"] = dict(Counter({
                k: sum(lookup[n]["within_parcel"]["counts"][k] for n in names)
                for k in ["collect", "validate", "service", "buffer"]}))
    return {
        "schema_version": 1, "split_seed": SPLIT_SEED,
        "data_root_at_inspection": str(root),
        "report_sha256": hashlib.sha256((root / "report.json").read_bytes()).hexdigest(),
        "note": "Read-only inventory and proposed split; not model results or spatial independence proof.",
        "total_rows": len(h), "usable_rows": int(valid.sum()),
        "parcel_count": sum(r["kind"] == "parcel" for r in rows),
        "outside_policy": "Retain all outside-parcels rows for a separate roads/parks evaluation, not base training.",
        "within_parcel_rule": "Wider x/y axis (x on ties), distinct-level 50/25/25 cuts, exclude distance <5m from cuts; valid rows only.",
        "splits": splits, "parcels": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--output", type=Path, help="Write a NEW JSON file instead of stdout")
    args = parser.parse_args()
    result = inspect(args.data_root)
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8") as f:
            f.write(text)
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
