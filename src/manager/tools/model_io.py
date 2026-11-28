"""与 UniversalNet 对接的模型读写，不依赖原项目的命令行入口。

- 直接调用 src.UniversalNet.models 的工厂构建模型，不复制模型代码，不导入原 utils（会解析 CLI）。
- ModelSpec 是普通字典：原 UniversalNet 参数名 + transform_id / preprocess_id + metadata；
  build_model 也接受 ModelRef / 登记说明里嵌套的 model_config。
- 对外的码字、重建结果都是 NumPy 数组；模型身份用包含 buffer 的 state_dict 哈希表示。
"""

import hashlib
import json
import os
import uuid
from copy import deepcopy
from pathlib import Path

import numpy as np
import torch

from src.UniversalNet.models import universal_csi

from ..core.checks import as_row_ids, require_shape
from ..core.constants import TRANSFORM_ID
from ..core.types import FeedbackBatch, ManagerError, ModelRef

_CONFIG_KEYS = (
    'encoder',
    'decoder',
    'channel',
    'nt',
    'nc',
    'cr',
    'd_model',
    'dim_feedforward',
    'hidden',
    'num_blocks',
)


def _config(spec):
    """从 spec（或其中的 model_config）取出结构参数并校验；缺 hidden/num_blocks 时用原默认值。"""
    raw = dict(spec.get('model_config', spec))
    for key in ('encoder', 'decoder', 'channel', 'nt', 'nc', 'cr', 'd_model', 'dim_feedforward'):
        if key not in raw:
            raise ManagerError('incompatible_model', 'Missing model argument: ' + key)
    raw.setdefault('hidden', 16)
    raw.setdefault('num_blocks', 2)
    cfg = {key: raw[key] for key in _CONFIG_KEYS}
    for key in ('encoder', 'decoder'):
        if not isinstance(cfg[key], str) or not cfg[key]:
            raise ManagerError('incompatible_model', 'Invalid architecture name')
        cfg[key] = cfg[key].lower()
    for key in _CONFIG_KEYS[2:]:
        if type(cfg[key]) is not int or cfg[key] < (0 if key == 'num_blocks' else 1):
            raise ManagerError('incompatible_model', 'Invalid model argument: ' + key)
    if cfg['channel'] != 2 or cfg['channel'] * cfg['nt'] * cfg['nc'] % cfg['cr']:
        raise ManagerError(
            'incompatible_model', 'Expected complex two-channel input and integral code size'
        )
    return cfg


def _transform(spec):
    """从 spec 中取预处理编号（兼容 transform_id / preprocess_id / preprocess 三种写法）。"""
    value = spec.get('transform_id', spec.get('preprocess_id', spec.get('preprocess')))
    if isinstance(value, dict):
        value = value.get('transform_id', value.get('id'))
    return value


def load_model_spec(args_path, manifest_path):
    """读取原训练 args.json 和登记的模型说明；两者结构必须一致，预处理必须是当前版本。"""
    try:
        args = json.loads(Path(args_path).read_text(encoding='utf-8'))
        manifest = json.loads(Path(manifest_path).read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ManagerError('io_error', str(exc)) from exc
    if not isinstance(args, dict) or not isinstance(manifest, dict):
        raise ManagerError('incompatible_model', 'Args and manifest must be JSON objects')
    cfg = _config(args)
    transform = _transform(manifest)
    if transform != TRANSFORM_ID:
        raise ManagerError('incompatible_model', 'Missing or unsupported preprocessing manifest')
    recorded = manifest.get('model_config')
    if recorded is not None and _config(recorded) != cfg:
        raise ManagerError('incompatible_model', 'Manifest and original args disagree')
    return {**cfg, 'transform_id': transform, 'preprocess_id': transform, 'metadata': manifest}


def build_model(spec, device='cpu'):
    """用 UniversalNet 工厂构建模型并挂上 model_config / transform_id，返回 eval 模式模型。"""
    cfg = _config(spec)
    transform = _transform(spec) or TRANSFORM_ID
    if transform != TRANSFORM_ID:
        raise ManagerError('incompatible_model', 'Unsupported preprocessing')
    try:
        model = universal_csi(
            encoder_name=cfg['encoder'],
            decoder_name=cfg['decoder'],
            reduction=cfg['cr'],
            d_model=cfg['d_model'],
            channel=cfg['channel'],
            nt=cfg['nt'],
            nc=cfg['nc'],
            dim_feedforward=cfg['dim_feedforward'],
            hidden=cfg['hidden'],
            num_blocks=cfg['num_blocks'],
        ).to(device)
    except (ValueError, AssertionError, RuntimeError) as exc:
        raise ManagerError('incompatible_model', str(exc)) from exc
    model.model_config = cfg
    model.transform_id = transform
    model.preprocess_id = transform
    model.eval()
    return model


def load_weights(model, path):
    """严格加载权重：weights_only、先到 CPU、键和形状必须完全匹配、值必须有限。

    只过滤 THOP 统计留下的 total_ops / total_params 键；
    返回 checkpoint 元数据与 encoder/decoder 哈希。
    """
    try:
        checkpoint = torch.load(path, weights_only=True, map_location='cpu')
    except Exception as exc:
        raise ManagerError('io_error', str(exc)) from exc
    if not isinstance(checkpoint, dict):
        raise ManagerError('incompatible_model', 'Checkpoint must contain a state_dict')
    state = checkpoint.get('state_dict', checkpoint)
    if not isinstance(state, dict) or not all(isinstance(k, str) for k in state):
        raise ManagerError('incompatible_model', 'Malformed state_dict')
    state = {
        k: v for k, v in state.items() if k.rsplit('.', 1)[-1] not in ('total_ops', 'total_params')
    }
    expected = model.state_dict()
    if set(state) != set(expected):
        raise ManagerError('incompatible_model', 'Checkpoint keys do not strictly match model')
    for key, tensor in state.items():
        if not isinstance(tensor, torch.Tensor) or tensor.shape != expected[key].shape:
            raise ManagerError('incompatible_model', 'Checkpoint shape mismatch: ' + key)
        if not torch.isfinite(tensor).all():
            raise ManagerError('nonfinite', 'Checkpoint tensor: ' + key)
    try:
        model.load_state_dict(state, strict=True)
    except (RuntimeError, ValueError) as exc:
        raise ManagerError('incompatible_model', str(exc)) from exc
    metadata = (
        {k: v for k, v in checkpoint.items() if k != 'state_dict'}
        if 'state_dict' in checkpoint
        else {}
    )
    return {
        **metadata,
        'path': str(Path(path).resolve()),
        'encoder_hash': hash_module(model.encoder),
        'decoder_hash': hash_module(model.decoder),
        'metadata': metadata,
    }


def hash_module(module):
    """模块 state_dict（含 BatchNorm 等 buffer）的 SHA-256。

    按名字排序，覆盖每个张量的名字、dtype、形状和原始字节。
    """
    digest = hashlib.sha256()
    for name, tensor in sorted(module.state_dict().items()):
        tensor = tensor.detach().cpu().contiguous()
        header = json.dumps(
            [name, str(tensor.dtype), list(tensor.shape)], separators=(',', ':')
        ).encode()
        data = tensor.reshape(-1).view(torch.uint8).numpy().tobytes()
        digest.update(len(header).to_bytes(8, 'big'))
        digest.update(header)
        digest.update(len(data).to_bytes(8, 'big'))
        digest.update(data)
    return digest.hexdigest()


def model_config(model):
    """取模型上挂的结构参数（模型必须由 build_model 构建）。"""
    if not hasattr(model, 'model_config'):
        raise ManagerError('incompatible_model', 'Model must carry its explicit model_config')
    return _config(model.model_config)


def _device(module):
    """模块参数（或 buffer）所在设备；空模块视为 CPU。"""
    item = next(module.parameters(), None)
    if item is None:
        item = next(module.buffers(), None)
    return item.device if item is not None else torch.device('cpu')


def encode_feedback(model, input_batch):
    """encoder 前向（eval、no_grad）：测量批 → 连续码字，并记录 encoder 哈希。"""
    cfg = model_config(model)
    rows = as_row_ids(input_batch.rows)
    n = len(rows)
    require_shape('input', input_batch.x, (n, cfg['channel'], cfg['nt'], cfg['nc']))
    require_shape('scales', input_batch.scales, (n, 1, 1))
    if np.any(np.asarray(input_batch.scales) <= 0):
        raise ManagerError('invalid_input', 'Input scales must be positive')
    if input_batch.transform_id != getattr(model, 'transform_id', TRANSFORM_ID):
        raise ManagerError('incompatible_model', 'Input preprocessing mismatch')
    model.encoder.eval()
    with torch.no_grad():
        x = torch.as_tensor(
            np.array(input_batch.x, dtype=np.float32, copy=True), device=_device(model.encoder)
        )
        codes = model.encoder(x).detach().cpu().numpy().astype(np.float32, copy=True)
    require_shape('codes', codes, (n, cfg['channel'] * cfg['nt'] * cfg['nc'] // cfg['cr']))
    encoder_hash = hash_module(model.encoder)
    batch_id = hashlib.sha256((input_batch.batch_id + encoder_hash).encode()).hexdigest()
    return FeedbackBatch(
        batch_id,
        rows.copy(),
        codes,
        np.array(input_batch.scales, copy=True),
        encoder_hash,
        input_batch.transform_id,
        input_batch.batch_id,
    )


def decode_feedback(model, feedback):
    """decoder 前向：码字 → 物理域重建 complex64[N, NT, NC]；encoder 哈希或预处理不匹配则拒绝。"""
    from ..env.transforms import to_physical

    cfg = model_config(model)
    rows = as_row_ids(feedback.rows)
    require_shape(
        'codes', feedback.codes, (len(rows), cfg['channel'] * cfg['nt'] * cfg['nc'] // cfg['cr'])
    )
    require_shape('scales', feedback.scales, (len(rows), 1, 1))
    if np.any(np.asarray(feedback.scales) <= 0):
        raise ManagerError('invalid_input', 'Feedback scales must be positive')
    if feedback.encoder_hash != hash_module(model.encoder) or feedback.transform_id != getattr(
        model, 'transform_id', TRANSFORM_ID
    ):
        raise ManagerError('incompatible_model', 'Feedback encoder/preprocessing mismatch')
    model.decoder.eval()
    with torch.no_grad():
        codes = torch.as_tensor(
            np.array(feedback.codes, dtype=np.float32, copy=True), device=_device(model.decoder)
        )
        decoded = model.decoder(codes).detach().cpu().numpy()
    require_shape('decoded', decoded, (len(rows), cfg['channel'], cfg['nt'], cfg['nc']))
    return np.asarray(to_physical(decoded, feedback.scales), dtype=np.complex64)


def clone_for_update(active_model):
    """深拷贝活动模型作为候选：encoder 冻结（不求梯度），decoder 可训练；不改动原模型。"""
    candidate = deepcopy(active_model)
    candidate.eval()
    for param in candidate.encoder.parameters():
        param.requires_grad_(False)
        param.grad = None
    for param in candidate.decoder.parameters():
        param.requires_grad_(True)
        param.grad = None
    return candidate


def save_candidate(model, parent_ref, training_meta, output_dir):
    """把候选权重和来源说明原子地发布到新目录 <output_dir>/candidate-<uuid>/。

    先写到临时目录再整体改名；decoder 未变化、与父版本不兼容或写入失败时不登记。
    """
    cfg = model_config(model)
    encoder_hash, decoder_hash = hash_module(model.encoder), hash_module(model.decoder)
    ref_id = 'candidate-' + uuid.uuid4().hex
    root = Path(output_dir)
    final = root / ref_id
    ref = ModelRef(
        ref_id,
        str((final / 'weights.pth').resolve()),
        cfg,
        encoder_hash,
        decoder_hash,
        getattr(model, 'transform_id', TRANSFORM_ID),
        parent_ref.id,
    )
    verify_compatible(ref, parent_ref, parent_ref.encoder_hash)
    if decoder_hash == parent_ref.decoder_hash:
        raise ManagerError('training_failed', 'Decoder did not change')
    meta = deepcopy(training_meta)
    if 'rows' in meta:
        rows = as_row_ids(meta['rows'])
        meta['training_users_hash'] = hashlib.sha256(
            np.asarray(rows, dtype='<i8').tobytes()
        ).hexdigest()
        meta['rows'] = rows.tolist()
    record = {
        'id': ref.id,
        'parent_id': ref.parent_id,
        'model_config': cfg,
        'encoder_hash': encoder_hash,
        'decoder_hash': decoder_hash,
        'preprocess_id': ref.preprocess_id,
        'training': meta,
    }
    try:
        # 先序列化说明，再创建产物：元数据非法时不会留下看似可用的候选
        text = json.dumps(record, indent=2, allow_nan=False)
        root.mkdir(parents=True, exist_ok=True)
        temporary = root / ('.' + ref_id + '.tmp')
        temporary.mkdir(exist_ok=False)
        torch.save(
            {'state_dict': {k: v.detach().cpu() for k, v in model.state_dict().items()}},
            temporary / 'weights.pth',
        )
        (temporary / 'manifest.json').write_text(text, encoding='utf-8')
        os.rename(temporary, final)
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        # 不完整的 .tmp 目录保留下来供排查，但不会被登记
        raise ManagerError('io_error', str(exc)) from exc
    return ref


def verify_compatible(candidate, active, expected_encoder_hash):
    """候选必须与活动模型同结构、同 encoder、同预处理，且父版本就是当前活动版本。"""
    if (
        candidate.encoder_hash != expected_encoder_hash
        or active.encoder_hash != expected_encoder_hash
        or candidate.preprocess_id != active.preprocess_id
        or candidate.preprocess_id != TRANSFORM_ID
        or candidate.parent_id != active.id
        or _config(candidate.model_config) != _config(active.model_config)
    ):
        raise ManagerError(
            'incompatible_model', 'Candidate shape, encoder, preprocessing or parent mismatch'
        )
