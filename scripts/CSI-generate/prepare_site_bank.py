"""从全量 1 km CSI 抽取各站源地块，冻结共享空间划分和训练清单。"""

import argparse
from collections import defaultdict
import hashlib
from itertools import product
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory

import numpy as np

BLOCK_M = 25.0
BUFFER_M = 5.0
SPLITS = ("train", "val", "test")
RATIOS = np.array([0.70, 0.15, 0.15])
MIN_BLOCKS = (1, 2, 2)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def area_centroid(footprint):
    """求带洞多边形的面积质心，外环和内环的方向均不影响结果。"""
    def moment(ring):
        a = np.asarray(ring, dtype=float)
        b = np.roll(a, -1, axis=0)
        cross = a[:, 0] * b[:, 1] - b[:, 0] * a[:, 1]
        signed = cross.sum()
        if not np.isfinite(signed) or signed == 0:
            raise ValueError("地块轮廓面积异常")
        area = abs(signed) / 2
        return area, area * ((a + b) * cross[:, None]).sum(axis=0) / (3 * signed)

    area, weighted = moment(footprint["outer"])
    for hole in footprint.get("holes", []):
        hole_area, hole_weighted = moment(hole)
        area -= hole_area
        weighted -= hole_weighted
    if area <= 0:
        raise ValueError("地块面积异常")
    return weighted / area


def load_inputs(source):
    report = json.loads((source / "report.json").read_text())
    sectors = report["sectors"]
    if report["status"] != "complete" or len(sectors) != 18:
        raise ValueError("需要已完整导出的 18 扇区 CSI")
    raw = report["raw_sectors"]
    if [(r["index"], r["sector"]["id"]) for r in raw] != [
        (i, s["id"]) for i, s in enumerate(sectors)
    ]:
        raise ValueError("原始扇区缺失或顺序不一致")
    if report["geometry_manifest"]["ue_stats"]["grid_spacing_m"] != 2.5:
        raise ValueError("需要 2.5 米批次")
    with np.load(source / "association.npz", allow_pickle=False) as z:
        if z["sector_ids"].tolist() != [s["id"] for s in sectors]:
            raise ValueError("关联表和报告的扇区顺序不一致")
        owner = z["serving_sector_index"]
        usable = z["feedback_usable"]
        grid = z["frequencies_hz"]
        if (usable.dtype != np.bool_ or owner.shape != usable.shape
                or len(usable) != report["counts"]["ue_candidates"]
                or usable.sum() != report["counts"]["feedback_samples"]
                or np.any((owner[usable] < 0) | (owner[usable] >= len(sectors)))
                or grid.shape != (64,) or not np.isfinite(grid).all()
                or not np.array_equal(grid, report["frequencies_hz"])):
            raise ValueError("关联表的 UE 行、扇区或频率网格异常")
    catalog = json.loads((source / "parcel-catalog.json").read_text())
    parcels = {}
    for group in catalog["groups"]:
        if group["kind"] != "parcel":
            continue
        name = group["directory"]
        if name != f"parcel-{group['index']:04d}" or name in parcels:
            raise ValueError("地块目录或编号异常")
        parcels[name] = area_centroid(group["footprint"])
    if len(parcels) != 61:
        raise ValueError("需要 1 km 当前场景的 61 个有编号地块")
    return sectors, parcels, owner, usable


def choose_parcels(sectors, parcels, seed):
    by_site = defaultdict(list)
    for index, sector in enumerate(sectors):
        by_site[sector["site_id"]].append((index, sector))
    expected = [f"BS-1K-{i:03d}" for i in range(1, 7)]
    if sorted(by_site) != expected or any(len(items) != 3 for items in by_site.values()):
        raise ValueError("需要六个基站，每站三个扇区")

    selections = {}
    for site in expected:
        options = []
        for index, sector in sorted(by_site[site], key=lambda item: item[1]["id"]):
            candidates = []
            for name, center in parcels.items():
                dx, dy = center - np.asarray(sector["position_m"][:2])
                angle = (np.degrees(np.arctan2(dy, dx)) - sector["azimuth_deg"] + 180) % 360 - 180
                if abs(angle) <= 60:
                    candidates.append((float(np.hypot(dx, dy)), name))
            nearest = sorted(candidates)[:3]
            if len(nearest) != 3:
                raise ValueError(f"{sector['id']} 方向内不足三个地块")
            options.append(dict(index=index, sector_id=sector["id"], candidates=[
                dict(parcel=name, distance_m=distance) for distance, name in nearest
            ]))
        triples = [t for t in product(*[[r["parcel"] for r in o["candidates"]] for o in options])
                   if len(set(t)) == 3]
        if not triples:
            raise ValueError(f"{site} 的三个最近候选无法联合选出不同地块")
        rng = random.Random(f"lcm-site-v1/{seed}/{site}")
        for option, chosen in zip(options, rng.choice(triples), strict=True):
            option["selected"] = chosen
        selections[site] = options
    return selections


def pooled_rows(source, selections, owner, usable):
    arrays = {}
    for name in sorted({o["selected"] for opts in selections.values() for o in opts}):
        with np.load(source / "parcels" / name / "ue.npz", allow_pickle=False) as z:
            fields = {k: z[k] for k in z.files}
        ids = fields["ue_indices"]
        if (ids.ndim != 1 or ids.dtype.kind not in "iu" or np.any(ids < 0)
                or np.any(ids >= len(owner)) or len(np.unique(ids)) != len(ids)
                or not np.array_equal(fields["serving_sector_index"], owner[ids])
                or not np.array_equal(fields["feedback_usable"], usable[ids])):
            raise ValueError(f"{name} 侧车与全批次的 UE 或归属不一致")
        arrays[name] = fields

    pools = {}
    for site, opts in selections.items():
        site_indices = [o["index"] for o in opts]
        parts = {}
        for name in sorted(o["selected"] for o in opts):
            data = arrays[name]
            parts[name] = np.flatnonzero(data["feedback_usable"] &
                                          np.isin(data["serving_sector_index"], site_indices))
        counts = [sum(int(np.count_nonzero(arrays[name]["serving_sector_index"][rows] == i))
                      for name, rows in parts.items()) for i in site_indices]
        if min(counts) == 0:
            raise ValueError(f"{site} 抽中地块 {list(parts)} 的站内三扇区可用位置数为 {counts}")
        pools[site] = parts
    return arrays, pools


def near_grid_edges(xy, cells, cell_ids):
    """预计算不同 25 m 方块间小于 5 m 的 UE 对，供多个划分共用。"""
    by_cell = defaultdict(list)
    for index, cid in enumerate(cell_ids):
        by_cell[int(cid)].append(index)
    ids = {tuple(pos): idx for idx, pos in enumerate(cells)}
    edges = []
    for cid, points in by_cell.items():
        x, y = cells[cid]
        for dx, dy in ((0, 1), (1, -1), (1, 0), (1, 1)):
            adjacent = ids.get((x + dx, y + dy))
            if adjacent is None:
                continue
            other = np.asarray(by_cell[adjacent])
            for start in range(0, len(points), 128):
                a = np.asarray(points[start:start+128])
                ds = xy[a, None, :] - xy[other][None, :, :]
                p, q = np.nonzero(np.sum(ds * ds, axis=-1) < BUFFER_M**2)
                if len(p):
                    edges.append(np.column_stack((a[p], other[q])))
    return np.concatenate(edges) if edges else np.empty((0, 2), dtype=int)


def spatial_split(xy, site_slices, seed):
    cells, cell_ids = np.unique(np.floor(xy / BLOCK_M).astype(int), axis=0, return_inverse=True)
    edges = near_grid_edges(xy, cells, cell_ids)
    rng = np.random.default_rng(seed)
    best = None
    # 每个方块在全库只有一个角色。优先保留 test，再保留 val，剔除跨集近邻。
    for _ in range(512):
        roles = rng.choice(3, size=len(cells), p=RATIOS)[cell_ids]
        left, right = edges.T
        cross = roles[left] != roles[right]
        rejected = np.where(roles[left[cross]] < roles[right[cross]], left[cross], right[cross])
        assigned = roles.copy()
        assigned[rejected] = -1
        loss = 0.0
        for region in site_slices.values():
            roles_site = assigned[region]
            blocks = cell_ids[region]
            n = np.array([np.count_nonzero(roles_site == role) for role in range(3)])
            nblocks = [len(np.unique(blocks[roles_site == role])) for role in range(3)]
            if any(actual < limit for actual, limit in zip(nblocks, MIN_BLOCKS)):
                break
            loss += float(np.abs(n / n.sum() - RATIOS).sum() + 0.5 * (1 - n.sum() / len(blocks)))
        else:
            if best is None or loss < best[0]:
                best = (loss, assigned)
    if best is None:
        capacity = {site: (region.stop - region.start, len(np.unique(cell_ids[region])))
                    for site, region in site_slices.items()}
        raise ValueError(f"冻结抽签后，无满足 5 m 缓冲和空间块下限的联合划分；各站 UE/块数 {capacity}")
    return best[1], cell_ids


def write_split(stage, source, site, split, by_parcel, arrays):
    folder = stage / "parcels" / f"{site}-{split}"
    folder.mkdir(parents=True)
    chunks, fields = [], defaultdict(list)
    for name, rows in by_parcel.items():
        if not len(rows):
            continue
        target = source / "parcels" / name / "csi.npy"
        data = np.load(target, mmap_mode="r", allow_pickle=False)
        if data.shape != (len(arrays[name]["ue_indices"]), 2, 32, 64) or data.dtype != np.float32:
            raise ValueError(f"{target} 的 CSI 形状或类型异常")
        chunks.append(data[rows])
        for key, value in arrays[name].items():
            fields[key].append(value[rows])
    csi = np.concatenate(chunks)
    if not np.isfinite(csi).all() or not np.any(csi != 0, axis=(1, 2, 3)).all():
        raise ValueError(f"{site} {split} 含无效 CSI")
    np.save(folder / "csi.npy", csi, allow_pickle=False)
    np.savez(folder / "ue.npz", **{key: np.concatenate(v) for key, v in fields.items()})
    return folder / "csi.npy", np.concatenate(fields["serving_sector_index"])


def prepare(source, output, seed):
    report_hash = digest(source / "report.json")
    association_hash = digest(source / "association.npz")
    identity = dict(source=str(source), report_sha256=report_hash,
                    association_sha256=association_hash, seed=seed, schema=1)
    if output.exists():
        saved = json.loads((output / "selection.json").read_text())
        if saved["inputs"] != identity:
            raise ValueError("已有划分与本次输入批次或种子不同")
        if any((output / name).resolve() != (source / name).resolve()
               for name in ("report.json", "association.npz")):
            raise ValueError("已有划分的来源链接已改变")
        for rel, expected in saved["files"].items():
            if digest(output / rel) != expected:
                raise ValueError(f"已完成的划分文件已改变：{rel}")
        return saved["sites"]

    sectors, parcels, owner, usable = load_inputs(source)
    selections = choose_parcels(sectors, parcels, seed)
    arrays, pools = pooled_rows(source, selections, owner, usable)
    xy_chunks, ue_chunks, site_slices = [], [], {}
    start = 0
    for site, parts in pools.items():
        for name, rows in parts.items():
            ue_chunks.append(arrays[name]["ue_indices"][rows])
            xy_chunks.append(arrays[name]["ue_positions_m"][rows, :2])
        stop = start + sum(map(len, parts.values()))
        site_slices[site] = slice(start, stop)
        start = stop
    if len(np.unique(np.concatenate(ue_chunks))) != start:
        raise ValueError("不同站或分片重复用了同一原始 UE")
    print(json.dumps(selections, ensure_ascii=False), flush=True)
    assigned, cell_ids = spatial_split(np.concatenate(xy_chunks), site_slices, seed)
    files = {}
    results = {}
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f".{output.name}-", dir=output.parent) as work:
        stage = Path(work) / "dataset"
        stage.mkdir()
        # 重用原始报告字节与频率网格，确保训练加载器跨派生分片识别同一批次。
        for filename in ("association.npz", "report.json"):
            (stage / filename).symlink_to(source / filename)
        for site, parts in pools.items():
            region = site_slices[site]
            assigned_site = assigned[region]
            stats = {}
            results[site] = dict(draws=selections[site], splits=stats,
                                 buffer_excluded=int(np.count_nonzero(assigned_site == -1)))
            for role, split in enumerate(SPLITS):
                by_parcel = {}
                cursor = region.start
                for name, rows in parts.items():
                    by_parcel[name] = rows[assigned[cursor:cursor+len(rows)] == role]
                    cursor += len(rows)
                path, sector_ids = write_split(stage, source, site, split, by_parcel, arrays)
                manifest = stage / f"{site}.txt"
                with manifest.open("a") as stream:
                    stream.write(f"{split},{path.relative_to(stage)}\n")
                for p in (path, path.with_name("ue.npz")):
                    files[str(p.relative_to(stage))] = digest(p)
                stats[split] = dict(rows=len(sector_ids),
                                    blocks=len(np.unique(cell_ids[region][assigned_site == role])),
                                    per_sector={o["sector_id"]: int(np.count_nonzero(sector_ids == o["index"]))
                                                for o in selections[site]})
            files[manifest.name] = digest(manifest)
        (stage / "selection.json").write_text(json.dumps(
            dict(inputs=identity, sites=results, files=files, block_m=BLOCK_M,
                 buffer_m=BUFFER_M, target_ratios=RATIOS.tolist()),
            indent=2, ensure_ascii=False,
        ) + "\n", encoding="utf-8")
        stage.rename(output)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    result = prepare(args.source.resolve(strict=True), args.output.absolute(), args.seed)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
