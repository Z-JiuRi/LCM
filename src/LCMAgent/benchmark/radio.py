"""按冻结行号读入 CSI。评分器的宽带真值不写入策略上下文。"""

import hashlib
from functools import lru_cache
from pathlib import Path

import numpy as np
import torch

from src.UniversalNet.dataloader.manifest import _frequency_grid, _open_csi

from ..engine.session import Window
from ..env.measurement import NC, NT, beam_from_csi, derive_seed, sample_noise
from ..env.replay import ReplayRadio
from .artifacts import file_digest
from .plan import metadata


class Data:
    def __init__(self, plan, bank):
        self.plan = plan
        if not np.allclose(bank.frequency_grid_hz, plan["frequency_grid"], rtol=1e-8, atol=1e-8):
            raise ValueError("bank and data frequency grids differ")
        actual_grid = _frequency_grid(Path(plan["root"]), NC)
        if actual_grid != plan["frequency_grid"]:
            raise ValueError("input frequency grid has changed")
        self.files = {}
        self.fingerprints = {}
        for name, part in plan["parcels"].items():
            root = Path(plan["root"]) / "parcels" / name
            if file_digest(root / "ue.npz") != part["sidecar"]:
                raise ValueError("UE metadata changed")
            ids, valid, pos, delays = metadata(root / "ue.npz")
            st = (root / "csi.npy").stat()
            csi = _open_csi(root / "csi.npy", (len(ids), 2, NT, NC), root)
            online_rows = [i for window in part["windows"] for i in window]
            self.fingerprints[name] = dict(
                size=st.st_size,
                online_sha256=hashlib.sha256(csi[online_rows].tobytes()).hexdigest(),
            )
            self.files[name] = (ids, valid, pos, delays, csi)

    def get(self, name, rows):
        ids, valid, pos, delays, csi = self.files[name]
        r = np.asarray(rows)
        if (
            r.ndim != 1
            or r.dtype.kind not in "iu"
            or np.any(r < 0)
            or np.any(r >= len(ids))
            or len(np.unique(r)) != len(r)
            or not valid[r].all()
        ):
            raise ValueError("invalid frozen rows")
        clean = csi[r]
        if not np.isfinite(clean).all() or not np.any(clean != 0, axis=(1, 2, 3)).all():
            raise ValueError("invalid usable CSI")
        return clean, ids[r], delays[r], pos[r]

    def positions(self, region, rows):
        return self.files[region][2][rows, :2]


def beam_metrics(h, decoded, physical, bits):
    beams = beam_from_csi(decoded)
    power = np.abs(np.sum(h * beams, axis=1, dtype=np.complex128)) ** 2
    utility = np.log1p(power / 0.1) / np.log(2.0)
    return dict(
        u64=utility.mean(axis=1).astype(float),
        u8=utility[:, ::8].mean(axis=1).astype(float),
        error=np.sum(np.abs(physical - h).astype(float) ** 2, axis=(1, 2)),
        energy=np.sum(np.abs(h).astype(float) ** 2, axis=(1, 2)),
        bits=bits,
    )


class Judge:
    def __init__(self, bank, data, seed):
        self.radio = ReplayRadio(bank, seed, 0.01, 0.1)
        self.grid = np.array(bank.frequency_grid_hz)
        self.data = data
        self.seed = seed
        # 所有策略与候选共享同一冻结观测。缓存按位置批次有限保留。
        self.prepared = lru_cache(maxsize=64)(self._prepare)

    def _prepare(self, name, rows, opportunity):
        clean, ids, delays, _ = self.data.get(name, list(rows))
        restore = np.exp(-2j * np.pi * delays[:, None, None] * self.grid).astype(np.complex64)
        h = (clean[:, 0] + 1j * clean[:, 1]) * restore
        noise = np.stack(
            [
                sample_noise(
                    (NT, NC), 0.01, derive_seed(self.seed, name, i, "input", "ue", opportunity)
                )
                for i in ids
            ]
        )
        measured = h + noise
        rms = np.sqrt(np.mean(abs(measured) ** 2, axis=(1, 2), keepdims=True))
        taps = np.fft.ifft(np.fft.ifftshift(measured, axes=-1), axis=-1)
        delay = np.mean(abs(taps) ** 2, axis=1).argmax(axis=-1) / (
            NC * (self.grid[1] - self.grid[0])
        )
        align = np.exp(2j * np.pi * delay[:, None, None] * self.grid).astype(np.complex64)
        x = measured / rms * align
        return torch.from_numpy(np.stack((x.real, x.imag), axis=1)), h, rms, align.conj()

    def batch(self, name, model, rows, opportunity):
        x, h, rms, unalign = self.prepared(name, tuple(rows), opportunity)
        window = Window(1, name, model, 1, None, "service", "hold", "none")
        decoded, bits, _ = self.radio.report(model, window, x)
        return beam_metrics(h, decoded, decoded * rms * unalign, bits)

    def evaluate(self, name, model, rows, opportunity):
        chunks = [
            self.batch(name, model, rows[i : i + 32], opportunity) for i in range(0, len(rows), 32)
        ]
        return {k: np.concatenate([c[k] for c in chunks]) for k in chunks[0]}
