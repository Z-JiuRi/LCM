"""准备阶段仅读坐标和有效性元数据。在线和私有清单分别发布。"""

import hashlib
from pathlib import Path

import numpy as np

from src.LCMAgent.env.measurement import derive_seed
from src.UniversalNet.dataloader.manifest import _frequency_grid

from .artifacts import digest, file_digest, output_dir, write_json

MAIN = (6, 10, 14, 19, 27, 33, 34, 35, 36, 38, 40, 45, 46, 47, 48, 49, 51, 56, 58, 59)
DEV = (15, 50, 8, 31, 32, 28, 11, 18, 54, 1, 21, 13, 23, 57, 42, 29, 39, 20, 60, 7)
SMALL = (17, 22, 24, 25, 43)
NINE = (40, 19, 36, 45, 46, 47, 48, 58, 59)
NINE_M = (0, 40, 80, 30, 25, 25, 25, 30, 25)
TWENTY = (6, 19, 40, 36, 10, 45, 46, 47, 48, 59, 58, 38, 51, 49, 56, 33, 34, 35, 14, 27)
TWENTY_M = (0, 215, 40, 90, 205, 210, 25, 25, 25, 105, 25, 215, 65, 25, 195, 30, 25, 20, 250, 245)
FALLBACK, WEAK, STRONG, EG4 = (
    "csinet_plus-plain-q01",
    "crnet-plain-q05",
    "crnet-eg-q01",
    "csinet_plus-eg-q04",
)
WIDE, TIGHT = (9000, 18000), (2048, 4096)
SUITES = ("controlled", "route9", "route20", "dev", "stress")


def parcel(k):
    return f"parcel-{k:04d}"


class CapacityError(ValueError):
    pass


def metadata(path):
    with np.load(path, allow_pickle=False) as z:
        ids, valid, pos, delay = (
            z[k] for k in ("ue_indices", "feedback_usable", "ue_positions_m", "tau_ref_s")
        )
    if (
        ids.ndim != 1
        or ids.dtype.kind not in "iu"
        or np.any(ids < 0)
        or len(np.unique(ids)) != len(ids)
        or valid.shape != ids.shape
        or valid.dtype != np.bool_
        or pos.shape != (len(ids), 3)
        or delay.shape != ids.shape
        or not np.isfinite(pos[valid]).all()
        or not np.isfinite(delay[valid]).all()
    ):
        raise ValueError(f"invalid UE metadata: {path}")
    return ids, valid, pos, delay


def far_enough(points, observed, metres):
    if len(observed) == 0:
        return np.ones(len(points), dtype=bool)
    return np.array(
        [np.all(np.sum((observed - p) ** 2, axis=1) >= metres**2) for p in points], dtype=bool
    )


def partition(k, valid, pos, seed, *, small=False):
    rows = np.flatnonzero(valid)
    xy = pos[rows, :2]
    if len(xy) < 2:
        raise CapacityError("fewer than two usable positions")
    cells, member = np.unique(np.floor(xy / 25).astype(int), axis=0, return_inverse=True)
    groups = {i: rows[member == i] for i in range(len(cells))}
    val, vec = np.linalg.eigh(np.cov(xy.T))
    axis = np.array([1.0, 0.0]) if val[0] == val[1] else vec[:, -1]
    axis *= np.sign(axis[np.argmax(abs(axis))])
    side = -1 if hashlib.sha256(f"lcm-bm-v2:{k:04d}".encode()).digest()[0] % 2 else 1
    projection = ((cells + 0.5) * 25) @ axis * side
    order = sorted(groups, key=lambda i: (projection[i], *cells[i]))
    end = order[: max(4, (len(cells) + 3) // 4)]
    drows = np.sort(np.concatenate([groups[i] for i in end]))
    if small:
        end = []
        drows = np.array([], dtype=int)
    elif len(cells) < 16 or len(drows) < 16:
        raise CapacityError("D or block count below minimum")
    bins = {
        i: rr[far_enough(pos[rr, :2], pos[drows, :2], 5)]
        for i, rr in groups.items()
        if i not in end
    }
    bins = {i: rr for i, rr in bins.items() if len(rr)}
    num_groups = min(3, len(bins) // 4) if small else 3
    if not num_groups:
        raise CapacityError("insufficient independent online blocks")
    slots = [[] for _ in range(num_groups)]
    counts = [0] * num_groups
    for i in sorted(bins, key=lambda i: (-len(bins[i]), *cells[i])):
        choices = [g for g, b in enumerate(slots) if len(b) < 4] or list(range(num_groups))
        g = min(choices, key=lambda g: (counts[g], g))
        slots[g].append(i)
        counts[g] += len(bins[i])
    windows = []
    capacity = []
    for g, blocks in enumerate(slots):
        if len(blocks) < 4 or counts[g] < 16:
            if small:
                continue
            raise CapacityError("online group below four blocks or sixteen positions")
        rng = np.random.default_rng(derive_seed(seed, parcel(k), g, "sample", "abc", 0))
        shuffled = rng.permutation(sorted(blocks))[:16]
        picks = [int(rng.choice(bins[i])) for i in shuffled]
        rest = np.setdiff1d(np.concatenate([bins[i] for i in blocks]), picks)
        picks.extend(rng.choice(rest, 16 - len(picks), replace=False).tolist())
        windows.append(picks)
        capacity.append([len(blocks), counts[g]])
    if not windows:
        raise CapacityError("no usable online window")
    return windows, drows.tolist(), capacity


def cases(suite, ids, quota):
    def station(k, cap=WIDE, dist=0, *, ack=True, stale=False):
        return dict(parcel=parcel(k), cap=cap[0], pair=cap[1], distance=dist, ack=ack, stale=stale)

    def case(key, condition, initial, stations, limit):
        return dict(id=key, condition=condition, initial=initial, stations=stations, quota=limit)

    if suite in ("controlled", "dev"):
        ordered = sorted(
            ids, key=lambda k: hashlib.sha256(f"lcm-bm-B-v1:{k:04d}".encode()).digest()
        )
        first = set(ordered[: (len(ids) + 1) // 2])
        return [
            case(f"{parcel(k)}-{name}", name, m, [station(k, cap)], 3)
            for k in ids
            for name, m, cap in (
                ("A", WEAK, WIDE),
                ("B", EG4 if k in first else STRONG, WIDE),
                ("C", WEAK, TIGHT),
            )
        ]
    if suite in ("route9", "route20"):
        nine = suite == "route9"
        lengths = NINE_M if nine else TWENTY_M
        return [
            case(
                f"{schedule}-{m}",
                schedule,
                m,
                [
                    station(k, TIGHT if schedule == "step" and 3 <= j < 6 else WIDE, lengths[j])
                    for j, k in enumerate(ids)
                ],
                quota if quota is not None else (12 if nine else 24),
            )
            for schedule in (("wide", "step") if nine else ("wide",))
            for m in (("random", WEAK, STRONG) if nine else ("random",))
        ]
    playable = [k for k in DEV if k in ids]
    result = [case(f"small-{k}", "small", WEAK, [station(k)], 3) for k in SMALL if k in ids]
    if len(playable) >= 3:
        a, b, c = playable[:3]
        result.extend(
            [
                case("budget", "budget", WEAK, [station(a), station(b, TIGHT), station(c)], 9),
                case("ack", "ack", WEAK, [station(a, ack=False, stale=True)], 3),
                case("dual", "dual", WEAK, [station(a, (9000, 9000))], 3),
            ]
        )
    return result


def prepare(data, suite, out, *, seed=42, parcels=None, quota=None):
    if suite not in SUITES or (parcels is not None and suite != "dev") or seed < 0:
        raise ValueError("invalid suite, parcels or seed")
    if quota is not None and (quota < 0 or suite not in ("route9", "route20")):
        raise ValueError("quota requires a route and a nonnegative value")
    root = Path(data).resolve(strict=True)
    grid = _frequency_grid(root, 64)
    if grid is None:
        raise ValueError("missing frequency grid")
    keys = {
        "controlled": MAIN,
        "route9": NINE,
        "route20": TWENTY,
        "dev": DEV,
        "stress": DEV[:4] + SMALL,
    }[suite]
    if parcels is not None:
        keys = tuple(parcels)
        if not keys or not set(keys) <= set(DEV):
            raise ValueError("development parcels must be in the development list")
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate parcel")
    parts = {}
    private = {}
    skipped = {}
    seen = set()
    for k in keys:
        name = parcel(k)
        side = root / "parcels" / name / "ue.npz"
        ids, valid, pos, _ = metadata(side)
        if seen.intersection(ids.tolist()):
            raise ValueError("overlapping global UE identities")
        seen.update(ids.tolist())
        try:
            windows, drows, capacity = partition(
                k, valid, pos, seed, small=suite == "stress" and k in SMALL
            )
        except CapacityError as error:
            if suite not in ("dev", "stress"):
                raise
            skipped[name] = str(error)
            continue
        parts[name] = dict(windows=windows, capacity=capacity, sidecar=file_digest(side))
        private[name] = drows
    selected = [k for k in keys if parcel(k) in parts]
    episodes = cases(suite, selected, quota)
    if not episodes:
        raise CapacityError("no usable cases")
    if suite in ("controlled", "route20") and sum(map(len, private.values())) != 1230:
        raise CapacityError("formal parcel set differs from the verified 1230 scoring positions")
    plan = dict(
        suite=suite,
        root=str(root),
        seed=seed,
        frequency_grid=list(grid),
        parcels=parts,
        skipped=skipped,
        cases=episodes,
        private_digest=digest(private),
    )
    with output_dir(out) as tmp:
        write_json(tmp / "plan.json", plan)
        write_json(tmp / "private.json", dict(plan=digest(plan), rows=private))
    return plan
