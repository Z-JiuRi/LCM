"""按地块清单逐分片载入有效 CSI，复用现有 TensorDataset 批接口。"""

import hashlib
from pathlib import Path

import numpy as np
import torch
from torch.utils.data import DataLoader, TensorDataset

from .dataloader import PreFetcher


def _frequency_grid(root, nc):
    association = root / "association.npz"
    if not association.is_file():
        return None
    with np.load(association, allow_pickle=False) as archive:
        frequencies = archive["frequencies_hz"]
    if frequencies.shape != (nc,) or not np.isfinite(frequencies).all():
        raise ValueError(f"expected {nc} finite frequency offsets in {association}")
    spacing = frequencies[1] - frequencies[0] if nc > 1 else 1.
    expected = (np.arange(nc) - nc // 2) * spacing
    if spacing <= 0 or not np.allclose(frequencies, expected, rtol=1e-8, atol=1e-8):
        raise ValueError(f"expected an ascending uniform centered frequency grid in {association}")
    return frequencies.tolist()


def _open_csi(shard, shape, location):
    try:
        csi = np.load(shard, mmap_mode="r", allow_pickle=False)
    except (OSError, ValueError) as error:
        raise ValueError(f"{location}: cannot load {shard}: {error}") from error
    if not isinstance(csi, np.ndarray):
        csi.close()
        raise ValueError(f"{location}: expected a NumPy array in {shard}")
    if csi.shape != shape or csi.dtype != np.float32:
        raise ValueError(f"{location}: {shard} must be float32 with shape {shape}, "
                         f"got {csi.dtype} {csi.shape}")
    return csi


def load_manifest(path, splits, nt, nc, batch_size, workers, pin_memory):
    manifest = Path(path).resolve(strict=True)
    content = manifest.read_text(encoding="utf-8-sig")
    shards = {split: [] for split in splits}
    seen_paths, seen_rows = set(), {}
    batch_ids = {}
    frequency_grid = None

    for number, raw in enumerate(content.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        label, sep, filename = line.partition(",")
        label, filename = label.strip(), filename.strip()
        location = f"{manifest}:{number}"
        if label not in ("train", "val", "test") or not sep or not filename:
            raise ValueError(f"{location}: expected train,val or test followed by a comma and a path")
        shard = (manifest.parent / filename).resolve()
        if not shard.is_file() or shard.suffix.lower() != ".npy":
            raise ValueError(f"{location}: invalid CSI .npy path {shard}")
        if shard in seen_paths:
            raise ValueError(f"{location}: duplicate shard {shard}")
        seen_paths.add(shard)
        try:
            with np.load(shard.with_name("ue.npz"), allow_pickle=False) as sidecar:
                valid = sidecar["feedback_usable"]
                ue_ids = sidecar["ue_indices"]
        except (OSError, ValueError, KeyError) as error:
            raise ValueError(f"{location}: invalid ue.npz for {shard}: {error}") from error
        if valid.ndim != 1 or valid.dtype != np.bool_:
            raise ValueError(f"{location}: feedback_usable must be a one-dimensional bool array in {shard}")
        if ue_ids.shape != valid.shape or ue_ids.dtype.kind not in ("u", "i") or np.any(ue_ids < 0):
            raise ValueError(f"{location}: invalid ue_indices in {shard}")

        parent = shard.parent.parent
        root = parent.parent if parent.name == "parcels" else parent
        if root not in batch_ids:
            report = root / "report.json"
            # Identical reports preserve the batch identity when the directory is copied.
            batch_ids[root] = hashlib.sha256(report.read_bytes()).digest() if report.is_file() else root
            try:
                grid = _frequency_grid(root, nc)
            except (ValueError, KeyError, OSError, TypeError) as error:
                raise ValueError(f"{location}: invalid frequency grid: {error}") from error
            if grid is not None:
                if frequency_grid is not None and not np.allclose(grid, frequency_grid, rtol=1e-8, atol=1e-8):
                    raise ValueError(f"{location}: frequency grid differs across data batches")
                frequency_grid = grid
        batch_id = batch_ids[root]
        for row in ue_ids[valid]:
            key = (batch_id, int(row))
            if key in seen_rows:
                raise ValueError(f"{location}: duplicate UE {row} in {shard}, already in {seen_rows[key]}")
            seen_rows[key] = f"{manifest}:{number} ({label})"
        if label in shards:
            shards[label].append((location, shard, valid))
        else:
            # 检查未使用 split 的 NPY 文件头，避免提前读取其 CSI 行。
            _open_csi(shard, (len(valid), 2, nt, nc), location)

    loaders, statistics = {}, {}
    for split, entries in shards.items():
        count = sum(int(valid.sum()) for _, _, valid in entries)
        if not count:
            raise ValueError(f"{manifest}: split {split} has no usable data")
        data = np.empty((count, 2, nt, nc), dtype=np.float32)
        start = 0
        for location, shard, valid in entries:
            csi = _open_csi(shard, (len(valid), 2, nt, nc), location)
            selected = csi[valid]
            if not np.isfinite(selected).all() or not np.any(selected != 0, axis=(1, 2, 3)).all():
                raise ValueError(f"{location}: usable rows must be finite and nonzero in {shard}")
            end = start + len(selected)
            data[start:end] = selected
            start = end
        loader = DataLoader(
            TensorDataset(torch.from_numpy(data)), batch_size=batch_size,
            shuffle=split == "train", num_workers=workers, pin_memory=pin_memory,
        )
        loaders[split] = PreFetcher(loader) if pin_memory else loader
        statistics[split] = {
            "shards": len(entries),
            "rows": sum(len(valid) for _, _, valid in entries),
            "usable_rows": count,
        }
    return loaders, content, statistics, frequency_grid
