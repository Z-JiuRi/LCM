"""离线准备：为原 UniversalNet 基础训练入口生成数据，训练后登记基础模型。

不新增网络训练器，也不改 UniversalNet 目录；基础训练允许使用准确 H（离线监督），
与在线阶段的带噪标签严格区分。
"""

import json
import shlex
from pathlib import Path

import torch

from ..core.constants import TRANSFORM_ID
from ..core.records import file_hash, save_summary
from ..core.types import ManagerError
from ..env.measurement import fit_noise_reference
from ..env.parcels import ParcelStore, choose_rows, load_manifest
from ..env.transforms import observed_scale, to_network


def prepare_base_tensors(store, cfg, out_dir):
    """从基础训练组、模型选择组和开发地块服务片抽取信道，变换成原加载器可读的 .pt。

    使用准确 H 自身的 RMS 做尺度（离线允许），保存 splits.txt 与 prepared.json。
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=False)
    roles = {
        'train': store.group_rows('base_train'),
        'val': store.group_rows('base_select'),
        'test': store.parcel_rows(cfg.run.parcel_id, 'service'),
    }
    limits = {
        'train': cfg.prepare.train_limit,
        'val': cfg.prepare.val_limit,
        'test': cfg.prepare.test_limit,
    }
    result = {
        'transform_id': TRANSFORM_ID,
        'mode': cfg.run.mode,
        'model': cfg.model,
        'rows': {},
        'paths': {},
        'split_manifest_sha256': file_hash(cfg.paths.split_manifest),
    }
    reference_h = None
    for role, pool in roles.items():
        rows = (
            choose_rows(pool, limits[role], cfg.run.seed, 'prepare-' + role)
            if limits[role] > 0
            else pool
        )
        h = store.read_physical(rows)
        if role == 'train':
            reference_h = h
        x = to_network(h, observed_scale(h))
        path = out / (role + '.pt')
        torch.save(torch.from_numpy(x), path)
        result['rows'][role] = rows.rows.tolist()
        result['paths'][role] = str(path.resolve())
    result['noise_reference_power'] = fit_noise_reference(reference_h)
    result['tensor_hashes'] = {role: file_hash(path) for role, path in result['paths'].items()}
    (out / 'splits.txt').write_text(
        ''.join(f'{role},{Path(path).name}\n' for role, path in result['paths'].items()),
        encoding='utf-8',
    )
    save_summary(out / 'prepared.json', result)
    return result


# 启动脚本里可以用环境变量覆盖的训练参数及其默认值（smoke / 正式）
LAUNCH_DEFAULTS = {
    'cpu': ('1', '1'),  # 设 cpu=0 gpu=<编号> 改用 GPU
    'gpu': ('0', '0'),
    'epochs': ('1', '200'),
    'batch_size': ('4', '128'),
    'lr_init': ('2e-4', '2e-4'),
    'scheduler': ('const', 'const'),
    'torch_num_threads': ('2', '4'),
}


def write_base_launch(prepared, model_cfg, out_dir, seed):
    """生成调用原 scripts/train.sh 的启动脚本 train_base.sh（不自动执行）。

    训练结果固定写到 <实验目录>/base/（原 UniversalNet 的 output_root=<实验目录>、exp_name=base）。
    清单路径和模型结构写死；cpu、gpu、epochs、batch_size、lr_init、scheduler、
    torch_num_threads、seed 可在运行时用环境变量覆盖，例如：
        cpu=0 gpu=0 seed=29 bash train_base.sh
    """
    out = Path(out_dir)
    script = out / 'train_base.sh'
    smoke = prepared['mode'] == 'smoke'
    fixed = {k: str(v) for k, v in model_cfg.items()}
    fixed.update(output_root=str(out.resolve()), exp_name='base', workers='0')
    overridable = {k: v[0] if smoke else v[1] for k, v in LAUNCH_DEFAULTS.items()}
    overridable['seed'] = str(seed)
    root = Path(__file__).resolve().parents[2]
    # 本文件位于 src/manager/offline/，parents[2] 即 src/
    lines = [
        '#!/usr/bin/env bash',
        'set -euo pipefail',
        'export '
        + ' \\\n  '.join(
            [f'{k}={shlex.quote(v)}' for k, v in fixed.items()]
            + [f'{k}="${{{k}:-{v}}}"' for k, v in overridable.items()]
        ),
    ]
    launcher = shlex.quote(str(root / 'UniversalNet/scripts/train.sh'))
    manifest = shlex.quote(str((out / 'splits.txt').resolve()))
    lines.append(f'exec bash {launcher} {manifest}')
    with script.open('x', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')
    return script


def register_base(args_path, checkpoint, prepared_manifest, out_path):
    """核对训练产物与准备数据一致后，写出基础模型说明 model-manifest。

    检查 args 中的数据路径和张量哈希、模型参数、checkpoint 是按验证集选出的；
    只做登记，不代表训练已收敛（training_acceptance 需另行人工验收）。
    """
    from ..tools.model_io import build_model, hash_module, load_weights

    args = json.loads(Path(args_path).read_text(encoding='utf-8'))
    prepared = json.loads(Path(prepared_manifest).read_text(encoding='utf-8'))
    if prepared.get('transform_id') != TRANSFORM_ID:
        raise ManagerError('incompatible_model', 'Unknown prepared transform')
    data_paths = args.get('data_paths')
    if data_paths is None:
        # 已有实验的 args.json 仍可用于登记。
        data_paths = {role: [args.get(f'{role}_path')] for role in ('train', 'val', 'test')}
    if not isinstance(data_paths, dict):
        raise ManagerError('split_mismatch', 'Invalid training data paths')
    for role in ('train', 'val', 'test'):
        expected = Path(prepared['paths'][role]).resolve()
        supplied = data_paths.get(role, [])
        if (not isinstance(supplied, list) or len(supplied) != 1
                or not isinstance(supplied[0], str) or Path(supplied[0]).resolve() != expected):
            raise ManagerError('split_mismatch', 'Training args differ from prepared dataset')
        if file_hash(expected) != prepared['tensor_hashes'][role]:
            raise ManagerError('split_mismatch', 'Prepared tensor changed')
    configured_model = args.get('model_config', args)
    for k, v in prepared['model'].items():
        if configured_model.get(k) != v:
            raise ManagerError('incompatible_model', 'Model argument mismatch: ' + k)
    model = build_model({**prepared['model'], 'transform_id': TRANSFORM_ID}, 'cpu')
    info = load_weights(model, checkpoint)
    if 'data_paths' in info and info['data_paths'] != data_paths:
        raise ManagerError('split_mismatch', 'Checkpoint uses a different training manifest')
    if 'model_config' in info and info['model_config'] != configured_model:
        raise ManagerError('incompatible_model', 'Checkpoint and training args disagree')
    if info.get('selection_split') != 'validation':
        raise ManagerError('invalid_input', 'Checkpoint not selected by validation')
    if Path(out_path).exists():
        raise FileExistsError(out_path)
    metadata = {
        'transform_id': TRANSFORM_ID,
        'model_config': prepared['model'],
        'checkpoint_sha256': file_hash(checkpoint),
        'prepared_manifest_sha256': file_hash(prepared_manifest),
        'encoder_hash': hash_module(model.encoder),
        'decoder_hash': hash_module(model.decoder),
        'noise_reference_power': prepared['noise_reference_power'],
        'training_acceptance': 'smoke_only' if prepared['mode'] == 'smoke' else 'not_reviewed',
        'source_checkpoint': str(Path(checkpoint).resolve()),
    }
    save_summary(out_path, metadata)
    return metadata


def base_files(exp_dir):
    """基础模型实验目录中各文件的固定位置。"""
    exp_dir = Path(exp_dir)
    return {
        'prepared': exp_dir / 'prepared.json',
        'args': exp_dir / 'base' / 'args.json',
        'checkpoint': exp_dir / 'base' / 'checkpoints' / 'best_nmse.pth',
        'metrics': exp_dir / 'base' / 'metrics.json',
        'history': exp_dir / 'base' / 'history.json',
        'manifest': exp_dir / 'model-manifest.json',
    }


def main_prepare(cfg):
    """prepare 命令：在 exps/<exp_name>/ 下准备张量与 train_base.sh；目录已存在则拒绝。"""
    from ..core.config import experiment_dir

    out = experiment_dir(cfg)
    if out.exists():
        raise ManagerError('invalid_input', f'Experiment directory already exists: {out}')
    store = ParcelStore(cfg.paths.data_root, load_manifest(cfg.paths.split_manifest))
    try:
        prepared = prepare_base_tensors(store, cfg, out)
    finally:
        store.close()
    script = write_base_launch(prepared, cfg.model, out, cfg.run.seed)
    return {
        'experiment': str(out),
        'train_base': str(script),
        'users': {role: len(rows) for role, rows in prepared['rows'].items()},
        'next': f'bash {script}   # 训练结果写到 {out / "base"}',
    }


def main_register(cfg):
    """register-base 命令：登记 exps/<exp_name>/ 里训练好的基础模型，写 model-manifest.json。"""
    from ..core.config import experiment_dir

    files = base_files(experiment_dir(cfg))
    for key in ('prepared', 'args', 'checkpoint'):
        if not files[key].is_file():
            raise ManagerError(
                'invalid_input', f'Missing {files[key]} (run prepare and train_base.sh)'
            )
    metadata = register_base(
        files['args'], files['checkpoint'], files['prepared'], files['manifest']
    )
    return {'model_manifest': str(files['manifest']), **metadata}


def accept_base(exp_dir, note):
    """accept-base 命令：人工确认基础训练合格后，把 training_acceptance 记为 accepted。

    只有登记过、且不是 smoke 准备的基础模型才能验收；要求写验收说明（例如看了哪些曲线和指标），
    同时把验证/测试指标和验收时间写进说明文件。development / final 模式只接受 accepted 的基础模型。
    """
    import datetime

    files = base_files(exp_dir)
    if not files['manifest'].is_file():
        raise ManagerError(
            'invalid_input', f'Missing {files["manifest"]} (run register-base first)'
        )
    if not isinstance(note, str) or not note.strip():
        raise ManagerError('invalid_input', '--note is required: say what was reviewed')
    manifest = json.loads(files['manifest'].read_text(encoding='utf-8'))
    status = manifest.get('training_acceptance')
    if status == 'smoke_only':
        raise ManagerError('invalid_input', 'Smoke-prepared base models cannot be accepted')
    if status == 'accepted':
        raise ManagerError('invalid_input', 'Base model is already accepted')
    if file_hash(files['checkpoint']) != manifest['checkpoint_sha256']:
        raise ManagerError('incompatible_model', 'Checkpoint changed after registration')
    metrics = (
        json.loads(files['metrics'].read_text(encoding='utf-8'))
        if files['metrics'].is_file()
        else None
    )
    history = (
        json.loads(files['history'].read_text(encoding='utf-8'))
        if files['history'].is_file()
        else []
    )
    manifest['training_acceptance'] = 'accepted'
    manifest['acceptance'] = {
        'note': note.strip(),
        'accepted_at': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
        'epochs_recorded': len(history),
        'final_test_metrics': metrics,
    }
    save_summary(files['manifest'], manifest)
    return {'model_manifest': str(files['manifest']), 'acceptance': manifest['acceptance']}
