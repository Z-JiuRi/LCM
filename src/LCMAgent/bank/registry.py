"""模型库登记：发现 UniversalNet 训练产物，生成不可变的 profile 卡片，并按身份严格加载。

每个子目录 ``root/<name>/`` 应包含 ``args.json``、``metrics.json`` 和
``checkpoints/best_nmse.pth``，即 UniversalNet 地块清单训练（``.npy``）的输出。

- 缺文件的目录记入 ``Bank.skipped``，包括缺少 checkpoint 的评估目录。
- 三件套齐全但校验失败的目录，汇总所有错误后抛出 ``BankError``，不静默略过。
- 先验来自验证集，核对 metrics 的 split、checkpoint 的选模依据和实际加载的数据集合。
- 防同形错配：args、checkpoint、metrics 三方的配置、数据清单、频率网格、选模指标和样本数逐项核对；
  加载时再核对文件哈希和 encoder/decoder 状态哈希。
- 全库 (nt, nc) 与频率网格必须一致，网格须为 nc 个升序等距、零中心频点；
  float 档的 ``max_bits`` 为 None，只作离线参照。
- ``Profile.val_source`` 是验证集来源指纹；val 先验只在同一来源的 profile 之间可比，
  由调用方（如回放入围）决定是否强制一致，发现阶段不拒收。
"""

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path

import torch

from src.UniversalNet.models.feedback import FeedbackConfig, FeedbackModel

__all__ = ['Bank', 'BankError', 'Profile', 'max_report_bits', 'state_hash']

_REQUIRED = ('args.json', 'metrics.json', 'checkpoints/best_nmse.pth')
_NMSE_TOLERANCE_DB = 1e-3
_GRID_RTOL = _GRID_ATOL = 1e-8


class BankError(ValueError):
    """模型库目录或权重不满足登记约定。"""


def max_report_bits(config):
    """单条报告的最坏逻辑比特数；float 档返回 None。

    与 FeedbackModel.evaluate_batch 的计数公式一致：plain 为 code_dim·b；
    EG 按 max_clusters 个簇计，另加簇数字段与每簇的峰值、相位字段。
    """
    if not config.quant_bits:
        return None
    code_bits = config.code_dim * config.quant_bits
    if config.mode == 'plain':
        return code_bits
    grid = config.nt * config.angle_oversample * config.nc * config.delay_oversample
    peak_bits = (grid - 1).bit_length()
    count_bits = (config.max_clusters - 1).bit_length()
    return count_bits + config.max_clusters * (code_bits + peak_bits + config.phase_bits)


def state_hash(state):
    """按名称排序，对每个张量的名称、dtype、形状和原始字节取 SHA-256。"""
    digest = hashlib.sha256()
    for name in sorted(state):
        tensor = state[name].detach().cpu().contiguous()
        header = json.dumps([name, str(tensor.dtype), list(tensor.shape)], separators=(',', ':'))
        data = tensor.reshape(-1).view(torch.uint8).numpy().tobytes()
        for chunk in (header.encode(), data):
            digest.update(len(chunk).to_bytes(8, 'big'))
            digest.update(chunk)
    return digest.hexdigest()


def _file_hash(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def _clean_state(state):
    """发现与加载共用的权重口径：去掉 THOP 统计键，其余键严格匹配。"""
    return {k: v for k, v in state.items() if not k.endswith(('total_ops', 'total_params'))}


def _finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _check_grid_shape(grid, nc, where):
    """频率网格须为 nc 个升序等距频点，下标 nc//2 为 0 Hz（中心化约定）。"""
    if grid is None:
        return
    if len(grid) != nc:
        raise BankError(f'{where}: frequency grid has {len(grid)} points, model expects nc={nc}')
    spacing = grid[1] - grid[0] if nc > 1 else 1.0
    if spacing <= 0 or any(
        abs(f - (i - nc // 2) * spacing) > _GRID_ATOL + _GRID_RTOL * abs(f)
        for i, f in enumerate(grid)
    ):
        raise BankError(f'{where}: frequency grid must be ascending, uniform and zero-centered')


def _split_state(state, prefix):
    return {k[len(prefix) :]: v for k, v in state.items() if k.startswith(prefix)}


def _grid(value, where):
    if value is None:
        return None
    if (
        not isinstance(value, (list, tuple))
        or not value
        or not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            for v in value
        )
    ):
        raise BankError(f'{where}: frequency_grid_hz must be a nonempty list of finite numbers')
    return tuple(float(v) for v in value)


def _same_grid(a, b):
    if a is None or b is None:
        return a is b
    return len(a) == len(b) and all(
        abs(x - y) <= _GRID_ATOL + _GRID_RTOL * abs(y) for x, y in zip(a, b)
    )


@dataclass(frozen=True)
class Profile:
    """一个端到端编解码对的不可变卡片。"""

    name: str
    directory: Path
    checkpoint: Path
    checkpoint_sha256: str
    config: FeedbackConfig
    spec: dict
    max_bits: int | None
    val_nmse_db: float
    val_samples: int
    best_epoch: int
    frequency_grid_hz: tuple | None
    manifest_sha256: str
    val_source: str
    encoder_hash: str
    decoder_hash: str
    identity: str

    @property
    def quant_bits(self):
        return self.config.quant_bits

    @property
    def is_float(self):
        return self.config.quant_bits == 0


def _read_json(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise BankError(f'{path}: cannot read JSON: {error}') from error
    if not isinstance(value, dict):
        raise BankError(f'{path}: expected a JSON object')
    return value


def _build_profile(directory):
    """读取并交叉核对一个目录；任何不一致都抛 BankError。"""
    name = directory.name
    args = _read_json(directory / 'args.json')
    metrics = _read_json(directory / 'metrics.json')
    checkpoint_path = directory / 'checkpoints' / 'best_nmse.pth'
    try:
        checkpoint = torch.load(checkpoint_path, weights_only=True, map_location='cpu')
    except Exception as error:  # torch 对坏文件会抛多种异常
        raise BankError(f'{checkpoint_path}: cannot load checkpoint: {error}') from error
    if not isinstance(checkpoint, dict) or not isinstance(checkpoint.get('state_dict'), dict):
        raise BankError(f'{checkpoint_path}: missing state_dict')

    if 'feedback_config' not in args or 'feedback_config' not in checkpoint:
        raise BankError(f'{name}: not a parcel feedback run (no feedback_config)')
    if args.get('evaluate'):
        raise BankError(f'{name}: evaluation-only run cannot provide a profile')
    if metrics.get('split') != 'val':
        raise BankError(
            f'{name}: prior must come from validation, metrics split is {metrics.get("split")!r}'
        )
    if checkpoint.get('selection_split') != 'validation':
        raise BankError(f'{name}: checkpoint was not selected on validation')
    counts = checkpoint.get('data_counts')
    if not isinstance(counts, dict) or 'val' not in counts or 'test' in counts:
        raise BankError(f'{name}: training data counts must cover val and exclude test')

    if args['feedback_config'] != checkpoint['feedback_config']:
        raise BankError(f'{name}: args.json and checkpoint feedback_config differ')
    try:
        config = FeedbackConfig.from_spec(checkpoint['feedback_config'])
    except (TypeError, ValueError) as error:
        raise BankError(f'{name}: invalid feedback_config: {error}') from error
    for key in ('manifest_text', 'data_paths', 'data_counts'):
        if args.get(key) != checkpoint.get(key):
            raise BankError(f'{name}: args.json and checkpoint disagree on {key}')
    grid = _grid(checkpoint.get('frequency_grid_hz'), f'{name} checkpoint')
    if not _same_grid(grid, _grid(args.get('frequency_grid_hz'), f'{name} args.json')):
        raise BankError(f'{name}: args.json and checkpoint frequency grids differ')
    if not isinstance(checkpoint.get('manifest_text'), str):
        raise BankError(f'{name}: checkpoint lacks the training manifest text')

    _check_grid_shape(grid, config.nc, name)

    nmse = metrics.get('nmse_db')
    best = checkpoint.get('best_nmse')
    if (
        not _finite_number(nmse)
        or not isinstance(best, dict)
        or not _finite_number(best.get('nmse'))
    ):
        raise BankError(f'{name}: missing finite validation NMSE in metrics or checkpoint')
    if abs(float(nmse) - float(best['nmse'])) > _NMSE_TOLERANCE_DB:
        raise BankError(
            f'{name}: metrics.json NMSE {nmse:.6f} dB does not match the checkpoint '
            f'selection NMSE {best["nmse"]:.6f} dB'
        )
    val_rows = counts['val'].get('usable_rows') if isinstance(counts['val'], dict) else None
    if type(metrics.get('samples')) is not int or metrics['samples'] != val_rows:
        raise BankError(f'{name}: metrics.json samples do not match the checkpoint val rows')

    state = _clean_state(checkpoint['state_dict'])
    model = FeedbackModel(config)
    try:
        model.load_state_dict(state, strict=True)
    except RuntimeError as error:
        raise BankError(f'{name}: weights do not match feedback_config: {error}') from error
    encoder_hash = state_hash(_split_state(state, 'codec.encoder.'))
    decoder_hash = state_hash(_split_state(state, 'codec.decoder.'))
    spec = config.as_spec()
    checkpoint_sha = _file_hash(checkpoint_path)
    manifest_sha = hashlib.sha256(checkpoint['manifest_text'].encode('utf-8')).hexdigest()
    paths = checkpoint.get('data_paths')
    val_paths = paths.get('val') if isinstance(paths, dict) else None
    if (
        not isinstance(val_paths, list)
        or not val_paths
        or not all(isinstance(v, str) for v in val_paths)
    ):
        raise BankError(f'{name}: checkpoint lacks validation data paths')
    # 验证集来源指纹：比较 val 先验前应确认各 profile 用的是同一批验证数据
    val_source = hashlib.sha256(
        json.dumps(
            [sorted(val_paths), counts['val']], sort_keys=True, separators=(',', ':')
        ).encode()
    ).hexdigest()
    identity = hashlib.sha256(
        json.dumps(
            [spec, checkpoint_sha, encoder_hash, decoder_hash, manifest_sha],
            sort_keys=True,
            separators=(',', ':'),
        ).encode()
    ).hexdigest()
    epoch = checkpoint.get('epoch', best.get('epoch'))
    return Profile(
        name=name,
        directory=directory,
        checkpoint=checkpoint_path,
        checkpoint_sha256=checkpoint_sha,
        config=config,
        spec=spec,
        max_bits=max_report_bits(config),
        val_nmse_db=float(nmse),
        val_samples=val_rows,
        best_epoch=int(epoch) if isinstance(epoch, int) else -1,
        frequency_grid_hz=grid,
        manifest_sha256=manifest_sha,
        val_source=val_source,
        encoder_hash=encoder_hash,
        decoder_hash=decoder_hash,
        identity=identity,
    )


class Bank:
    """已登记 profile 的只读集合。用 Bank.discover(root) 构造。"""

    def __init__(self, root, profiles, skipped, frequency_grid_hz):
        self.root = root
        self.profiles = profiles
        self.skipped = skipped
        self.frequency_grid_hz = frequency_grid_hz

    @classmethod
    def discover(cls, root):
        root = Path(root).resolve()
        if not root.is_dir():
            raise BankError(f'{root}: model bank root is not a directory')
        profiles, skipped, errors = {}, {}, []
        for directory in sorted(p for p in root.iterdir() if p.is_dir()):
            missing = [item for item in _REQUIRED if not (directory / item).is_file()]
            if missing:
                skipped[directory.name] = 'missing ' + ', '.join(missing)
                continue
            try:
                profiles[directory.name] = _build_profile(directory)
            except BankError as error:
                errors.append(str(error))
        by_file = {}
        for profile in profiles.values():
            other = by_file.setdefault(profile.checkpoint_sha256, profile.name)
            if other != profile.name:
                errors.append(f'{profile.name}: same checkpoint as {other}')
        shapes = {(p.config.nt, p.config.nc) for p in profiles.values()}
        if len(shapes) > 1:
            errors.append(f'profiles use different CSI shapes (nt, nc): {sorted(shapes)}')
        grids = [(p.name, p.frequency_grid_hz) for p in profiles.values()]
        if grids and not all(_same_grid(g, grids[0][1]) for _, g in grids):
            mixed = ', '.join(f'{n}={"none" if g is None else "grid"}' for n, g in grids)
            errors.append(f'profiles use different frequency grids ({mixed})')
        if errors:
            raise BankError('invalid model bank:\n  ' + '\n  '.join(errors))
        if not profiles:
            raise BankError(f'{root}: no complete profiles found')
        return cls(root, profiles, skipped, grids[0][1])

    def load(self, name):
        """严格加载并返回 CPU、eval 模式的 FeedbackModel，同时复核卡片身份。"""
        try:
            profile = self.profiles[name]
        except KeyError:
            raise BankError(f'unknown profile {name!r}') from None
        if _file_hash(profile.checkpoint) != profile.checkpoint_sha256:
            raise BankError(f'{name}: checkpoint changed after discovery')
        checkpoint = torch.load(profile.checkpoint, weights_only=True, map_location='cpu')
        config = FeedbackConfig.from_spec(checkpoint['feedback_config'])
        if config != profile.config:
            raise BankError(f'{name}: checkpoint configuration differs from the profile')
        model = FeedbackModel(config)
        model.load_state_dict(_clean_state(checkpoint['state_dict']), strict=True)
        if (
            state_hash(model.codec.encoder.state_dict()) != profile.encoder_hash
            or state_hash(model.codec.decoder.state_dict()) != profile.decoder_hash
        ):
            raise BankError(f'{name}: loaded weights differ from the registered identity')
        model.eval()
        model.profile_name = profile.name
        model.profile_identity = profile.identity
        return model
