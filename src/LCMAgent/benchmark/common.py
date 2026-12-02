"""Benchmark 常量、确定性摘要、原子写入与批次 sidecar 核验。"""

import hashlib
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from src.UniversalNet.dataloader.manifest import _frequency_grid

from ..env.measurement import NC

SCHEMA_VERSION = 1

FORMAL_PARCELS = (
    '0006',
    '0010',
    '0014',
    '0019',
    '0027',
    '0033',
    '0034',
    '0035',
    '0036',
    '0038',
    '0040',
    '0045',
    '0046',
    '0047',
    '0048',
    '0049',
    '0051',
    '0056',
    '0058',
    '0059',
)

DEV_PARCELS = (
    '0015',
    '0050',
    '0008',
    '0031',
    '0032',
    '0028',
    '0011',
    '0018',
    '0054',
    '0001',
    '0021',
    '0013',
    '0023',
    '0057',
    '0042',
    '0029',
    '0039',
    '0020',
    '0060',
    '0007',
)

SMALL_STRESS_PARCELS = ('0017', '0022', '0024', '0025', '0043')

ROUTE9_PARCELS = ('0040', '0019', '0036', '0045', '0046', '0047', '0048', '0058', '0059')
ROUTE9_TRANSIT_M = (None, 40.0, 80.0, 30.0, 25.0, 25.0, 25.0, 30.0, 25.0)
ROUTE9_DEFAULT_QUOTA = 12

ROUTE20_PARCELS = (
    '0006',
    '0019',
    '0040',
    '0036',
    '0010',
    '0045',
    '0046',
    '0047',
    '0048',
    '0059',
    '0058',
    '0038',
    '0051',
    '0049',
    '0056',
    '0033',
    '0034',
    '0035',
    '0014',
    '0027',
)
ROUTE20_TRANSIT_M = (
    None,
    215.0,
    40.0,
    90.0,
    205.0,
    210.0,
    25.0,
    25.0,
    25.0,
    105.0,
    25.0,
    215.0,
    65.0,
    25.0,
    195.0,
    30.0,
    25.0,
    20.0,
    250.0,
    245.0,
)
ROUTE20_DEFAULT_QUOTA = 24

FORMAL_SUITES = frozenset({'controlled', 'route9', 'route20'})
ALL_SUITES = ('controlled', 'route9', 'route20', 'dev', 'stress')

DEFAULT_FALLBACK = 'csinet_plus-plain-q01'
WEAK_START = 'crnet-plain-q05'
STRONG_START_EG4 = 'csinet_plus-eg-q04'
STRONG_START_EG1 = 'crnet-eg-q01'

WIDE_CAP_BITS = 9000
WIDE_PAIR_CAP_BITS = 18000
TIGHT_CAP_BITS = 2048
TIGHT_PAIR_CAP_BITS = 4096
TIGHT_PAIR_STRESS_CAP = 9000

WINDOW_SIZE = 16
STATION_WINDOWS = 3
MIN_BLOCKS = 4
MIN_USERS = 8
BLOCK_M = 25.0
D_BUFFER_M = 5.0
SENSITIVITY_DIST_M = 25.0
INPUT_NOISE = 0.01
PILOT_NOISE = 0.1
PILOT_STEP = 8
PILOT_SYMBOLS = 4
CALIBRATION_GRID_DB = (0.0, 0.5, 1.0)
SUSTAINED_REPORTS_N = (16, 64, 256)
BOOTSTRAP_RESAMPLES = 10000
BOOTSTRAP_SEED = 20261203
FORMAL_EXPECTED_D_TOTAL = 1230

PUBLIC_PLAN_FILENAME = 'public_plan.json'
PRIVATE_D_FILENAME = 'private_d.json'


def canonical_json(obj) -> str:
    return json.dumps(
        obj, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':')
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_obj(obj) -> str:
    return sha256_bytes(canonical_json(obj).encode('utf-8'))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def sign_payload(payload: dict) -> dict:
    body = {k: v for k, v in payload.items() if k != 'content_sha256'}
    return {**body, 'content_sha256': sha256_obj(body)}


def verify_signed_json(path: Path, expected_kind: str | None = None) -> dict:
    try:
        raw = path.read_text(encoding='utf-8')
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise ValueError(f'{path}: invalid or unreadable JSON: {exc}') from exc
    if not isinstance(data, dict) or not isinstance(data.get('content_sha256'), str):
        raise ValueError(f'{path}: missing integrity signature content_sha256')
    recorded = data['content_sha256']
    body = {k: v for k, v in data.items() if k != 'content_sha256'}
    if sha256_obj(body) != recorded:
        raise ValueError(f'{path}: content_sha256 mismatch (tampered or corrupted file)')
    if expected_kind is not None and data.get('artifact_kind') != expected_kind:
        raise ValueError(
            f'{path}: expected artifact_kind={expected_kind!r}, got {data.get("artifact_kind")!r}'
        )
    return data


def write_json_exclusive(path: Path, payload: dict, *, sign: bool = True) -> Path:
    path = Path(path)
    if path.exists():
        raise FileExistsError(f'output already exists: {path}')
    final_obj = sign_payload(payload) if sign else payload
    encoded = (json.dumps(final_obj, indent=2, ensure_ascii=False, allow_nan=False) + '\n').encode(
        'utf-8'
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.tmp-', dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(encoded)
            f.flush()
        if path.exists():
            raise FileExistsError(f'output already exists: {path}')
        os.link(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return path


@contextmanager
def atomic_output_dir(target: Path):
    target = Path(target)
    if target.exists():
        raise FileExistsError(f'output directory already exists: {target}')
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f'.{target.name}.staging-', dir=str(target.parent)))
    try:
        yield staging
        if target.exists():
            raise FileExistsError(f'output directory already exists: {target}')
        staging.rename(target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def normalize_parcel_code(token: str) -> tuple[str, str]:
    text = token.strip()
    if not text:
        raise ValueError('empty parcel identifier')
    if text.startswith('parcel-'):
        code = text[len('parcel-') :]
        if not code:
            raise ValueError(f'invalid parcel identifier: {token!r}')
        return code, text
    if text.isdigit() and len(text) <= 4:
        code = text.zfill(4)
        return code, f'parcel-{code}'
    return text, f'parcel-{text}'


def array_digest(arr: np.ndarray) -> str:
    contig = np.ascontiguousarray(arr)
    digest = hashlib.sha256()
    header = canonical_json([str(contig.dtype), list(contig.shape)]).encode('utf-8')
    digest.update(len(header).to_bytes(8, 'big'))
    digest.update(header)
    digest.update(contig.tobytes())
    return digest.hexdigest()


def inspect_batch_grid(data_root: Path) -> tuple[list[float], str]:
    data_root = Path(data_root).resolve(strict=True)
    grid = _frequency_grid(data_root, NC)
    if grid is None:
        raise ValueError(f'{data_root}: missing association.npz frequency grid')
    grid_arr = np.asarray(grid, dtype=np.float64)
    return [float(x) for x in grid], array_digest(grid_arr)


def load_parcel_sidecar(data_root: Path, parcel_id: str) -> dict:
    """只读加载并校验单个地块的 ue.npz，绝不打开 csi.npy。"""
    data_root = Path(data_root).resolve(strict=True)
    parcel_dir = data_root / 'parcels' / parcel_id
    ue_path = (parcel_dir / 'ue.npz').resolve(strict=True)
    with np.load(ue_path, allow_pickle=False) as archive:
        required = ('ue_indices', 'feedback_usable', 'tau_ref_s', 'ue_positions_m')
        missing = [k for k in required if k not in archive]
        if missing:
            raise ValueError(f'{ue_path}: missing keys {missing}')
        ids = np.asarray(archive['ue_indices'])
        usable = np.asarray(archive['feedback_usable'])
        delays = np.asarray(archive['tau_ref_s'])
        positions = np.asarray(archive['ue_positions_m'])
    if (
        ids.ndim != 1
        or ids.dtype.kind not in 'iu'
        or np.any(ids < 0)
        or len(np.unique(ids)) != len(ids)
    ):
        raise ValueError(f'{ue_path}: invalid or duplicate ue_indices')
    n = len(ids)
    if usable.dtype != np.bool_ or usable.shape != (n,):
        raise ValueError(f'{ue_path}: invalid feedback_usable')
    if delays.shape != (n,) or positions.shape != (n, 3):
        raise ValueError(f'{ue_path}: invalid tau_ref_s or ue_positions_m shape')
    usable_idx = np.flatnonzero(usable)
    if len(usable_idx) > 0:
        if (
            not np.isfinite(delays[usable_idx]).all()
            or not np.isfinite(positions[usable_idx]).all()
        ):
            raise ValueError(f'{ue_path}: nonfinite delay or position on usable rows')
    fingerprint = sha256_obj(
        dict(
            total_rows=int(n),
            usable_rows=int(usable.sum()),
            ids_sha256=array_digest(ids.astype(np.int64)),
            usable_sha256=array_digest(usable),
            delays_sha256=array_digest(delays.astype(np.float64)),
            positions_sha256=array_digest(positions.astype(np.float64)),
        )
    )
    return dict(
        parcel_id=parcel_id,
        parcel_dir=parcel_dir,
        total_rows=int(n),
        usable_rows=int(usable.sum()),
        ids=ids.astype(np.int64),
        usable=usable,
        delays=delays,
        positions=positions,
        sidecar_sha256=fingerprint,
    )


def resolve_plan_dir(plan_arg: Path) -> tuple[Path, Path]:
    p = Path(plan_arg)
    if p.is_dir():
        return p, p / PUBLIC_PLAN_FILENAME
    if p.is_file() and p.name == PUBLIC_PLAN_FILENAME:
        return p.parent, p
    raise ValueError(f'invalid --plan path (expected directory or {PUBLIC_PLAN_FILENAME}): {p}')
