"""读取 split,path 清单，按集合加载地块 CSI 或已预处理的张量。"""

from dataclasses import dataclass
import hashlib
from pathlib import Path

import numpy as np
import torch

from .dataloader import make_loader, read_tensor, shape_tensor


@dataclass(frozen=True)
class Manifest:
    path: Path
    text: str
    shards: tuple
    suffix: str

    def paths(self):
        result = {}
        for _, split, shard in self.shards:
            result.setdefault(split, []).append(str(shard))
        return result


def read_manifest(path):
    path = Path(path).resolve(strict=True)
    content = path.read_text(encoding="utf-8-sig")
    shards, seen = [], set()
    for number, raw in enumerate(content.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        split, sep, filename = line.partition(",")
        split, filename = split.strip(), filename.strip()
        location = f"{path}:{number}"
        if split not in ("train", "val", "test") or not sep or not filename:
            raise ValueError(f"{location}: expected train,val or test followed by a comma and a path")
        shard = (path.parent / filename).resolve()
        if not shard.is_file() or shard.suffix.lower() not in (".npy", ".pt"):
            raise ValueError(f"{location}: invalid CSI .npy or .pt path {shard}")
        if shard in seen:
            raise ValueError(f"{location}: duplicate shard {shard}")
        seen.add(shard)
        shards.append((location, split, shard))
    suffixes = {shard.suffix.lower() for _, _, shard in shards}
    if len(suffixes) != 1:
        raise ValueError(f"{path}: list one or more CSI files of a single format (.npy or .pt)")
    return Manifest(path, content, tuple(shards), suffixes.pop())


def read_tensors(manifest, splits):
    """按集合读取所需 .pt 分片，每个文件只读一次；返回 {split: [(path, tensor), ...]}。"""
    if manifest.suffix != ".pt":
        raise ValueError(f"{manifest.path}: expected preprocessed .pt files")
    paths = manifest.paths()
    tensors = {}
    for split in splits:
        if split not in paths:
            raise ValueError(f"{manifest.path}: split {split} has no tensor files")
        tensors[split] = [(Path(path), read_tensor(Path(path))) for path in paths[split]]
    return tensors


def tensor_shape(tensors):
    """第一个所需分片为四维时返回其 (channel, nt, nc)；展平张量返回 None。"""
    first = next(iter(tensors.values()))[0][1]
    return tuple(int(n) for n in first.shape[1:]) if first.ndim == 4 else None


def load_tensors(manifest, tensors, shape, batch_size, workers, pin_memory):
    loaders = {}
    for split, items in tensors.items():
        shaped = [shape_tensor(tensor, shape, path) for path, tensor in items]
        tensor = shaped[0] if len(shaped) == 1 else torch.cat(shaped)
        if not len(tensor):
            raise ValueError(f"{manifest.path}: split {split} has no usable data")
        loaders[split] = make_loader(tensor, split, batch_size, workers, pin_memory)
    return loaders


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
    manifest = path if isinstance(path, Manifest) else read_manifest(path)
    if manifest.suffix != ".npy":
        raise ValueError(f"{manifest.path}: expected parcel .npy files")
    shards = {split: [] for split in splits}
    seen_rows = {}
    batch_ids = {}
    frequency_grid = None

    for location, label, shard in manifest.shards:
        sidecar_path = shard.with_name("ue.npz")
        if not sidecar_path.is_file():
            raise ValueError(
                f"{location}: {shard.name} is read as parcel CSI, which needs {sidecar_path} "
                "with feedback_usable and ue_indices; list preprocessed [N,2,nt,nc] tensors "
                "as .pt files instead")
        try:
            with np.load(sidecar_path, allow_pickle=False) as sidecar:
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
            seen_rows[key] = f"{location} ({label})"
        if label in shards:
            shards[label].append((location, shard, valid))
        else:
            # 检查未使用 split 的 NPY 文件头，避免提前读取其 CSI 行。
            _open_csi(shard, (len(valid), 2, nt, nc), location)

    loaders, statistics = {}, {}
    for split, entries in shards.items():
        count = sum(int(valid.sum()) for _, _, valid in entries)
        if not count:
            raise ValueError(f"{manifest.path}: split {split} has no usable data")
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
        loaders[split] = make_loader(torch.from_numpy(data), split, batch_size, workers, pin_memory)
        statistics[split] = {
            "shards": len(entries),
            "rows": sum(len(valid) for _, _, valid in entries),
            "usable_rows": count,
        }
    return loaders, manifest.text, statistics, frequency_grid
