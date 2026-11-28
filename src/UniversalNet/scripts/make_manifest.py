"""由地块数据清单 JSON 生成训练入口的 TXT 清单（每行 split,path）。

默认映射 base_train→train、base_select→val、final→test；其余组（base_recheck、develop、
outside-parcels）不写入。只读 JSON，不读 CSI；打印各 split 的地块数与 JSON 记录的有效行数，
实际计数以训练入口读盘时的 feedback_usable 为准。

python src/UniversalNet/scripts/make_manifest.py \
  --parcels docs/设计草案/地块实验/地块数据清单.json \
  --data-root /nfs5/zxd/Huawei/LCM/data/csi/city-1km-batch28-run01 --output splits.txt
"""
import argparse
import json
import sys
from pathlib import Path

DEFAULT_MAP = (('train', 'base_train'), ('val', 'base_select'), ('test', 'final'))


def build_lines(parcels, data_root, mapping=DEFAULT_MAP):
    data_root = Path(data_root).absolute()
    usable = {item['parcel']: item.get('usable') for item in parcels['parcels']}
    lines, counts, seen = [], {}, set()
    for split, group in mapping:
        if group not in parcels['splits']:
            raise ValueError(f'Group {group!r} not in parcel manifest')
        names = parcels['splits'][group]['parcels']
        for name in names:
            if name in seen:
                raise ValueError(f'Parcel {name} appears in more than one selected group')
            seen.add(name)
            lines.append(f'{split},{data_root / "parcels" / name / "csi.npy"}')
        counts[split] = (group, len(names), sum(usable.get(n) or 0 for n in names))
    return lines, counts


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--parcels', required=True, help='地块数据清单 JSON')
    p.add_argument('--data-root', required=True, help='CSI 批次目录（含 parcels/）')
    p.add_argument('--output', required=True, help='输出 TXT；已存在时拒绝覆盖')
    args = p.parse_args(argv)
    with open(args.parcels, encoding='utf-8') as f:
        parcels = json.load(f)
    lines, counts = build_lines(parcels, args.data_root)
    try:
        with open(args.output, 'x', encoding='utf-8') as f:
            f.write(f'# generated from {args.parcels}\n')
            f.write('\n'.join(lines) + '\n')
    except FileExistsError:
        sys.exit(f'error: {args.output} exists')
    for split, (group, n, rows) in counts.items():
        print(f'{split}: {group}, {n} parcels, {rows} usable rows recorded in JSON')


if __name__ == '__main__':
    main()
