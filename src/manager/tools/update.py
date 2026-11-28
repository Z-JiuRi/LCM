"""真实的 decoder-only 候选更新：冻结 encoder，只训练 decoder。

不读取验证集、服务集或模拟器；不调用原 Trainer.loop（那会改变整个模型的训练状态）。
"""

import time

import numpy as np
import torch
from torch.utils.data import Dataset

from ..core.checks import as_row_ids, require_shape
from ..core.constants import TRANSFORM_ID
from ..core.types import CandidateResult, ManagerError
from .model_io import clone_for_update, hash_module, model_config


class CodeLabelDataset(Dataset):
    """只持有码字、标签、权重、用户 ID 四个字段的数据集。"""

    def __init__(self, batch):
        rows = as_row_ids(batch.rows)
        n = len(rows)
        require_shape('codes', batch.codes, (n, None))
        require_shape('target', batch.target, (n, 2, None, None))
        require_shape('weights', batch.weights, (n,))
        if (
            n == 0
            or np.any(np.asarray(batch.weights) < 0)
            or np.sum(batch.weights, dtype=np.float64) <= 0
        ):
            raise ManagerError(
                'invalid_input', 'Training weights must be nonnegative with positive sum'
            )
        # 只复制四个允许的字段，不持有数据仓库或参考批的引用
        self.codes = torch.from_numpy(np.array(batch.codes, dtype=np.float32, copy=True))
        self.target = torch.from_numpy(np.array(batch.target, dtype=np.float32, copy=True))
        self.weights = torch.from_numpy(np.array(batch.weights, dtype=np.float32, copy=True))
        self.rows = torch.from_numpy(np.array(rows, dtype=np.int64, copy=True))
        for tensor in (self.codes, self.target, self.weights):
            if not torch.isfinite(tensor).all():
                raise ManagerError('nonfinite', 'Float32 conversion overflow')

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, i):
        """返回 (码字, 标签, 权重, 用户ID)。"""
        return self.codes[i], self.target[i], self.weights[i], self.rows[i]


def weighted_mse(pred, label, weights):
    """先求每个用户的元素平均 MSE，再按权重加权平均；不允许广播，权重全 0 或非有限时报错。"""
    pred = torch.as_tensor(pred)
    label = torch.as_tensor(label, device=pred.device, dtype=pred.dtype)
    weights = torch.as_tensor(weights, device=pred.device, dtype=pred.dtype)
    if pred.ndim < 2 or pred.shape != label.shape or weights.shape != (pred.shape[0],):
        raise ManagerError('invalid_input', 'Prediction, label or weight shape mismatch')
    if not all(torch.isfinite(t).all() for t in (pred, label, weights)):
        raise ManagerError('nonfinite', 'Loss input is nonfinite')
    if torch.any(weights < 0) or weights.sum() <= 0:
        raise ManagerError(
            'invalid_input', 'Loss weights must have positive total and no negatives'
        )
    losses = (pred - label).square().reshape(len(pred), -1).mean(dim=1)
    loss = (losses * weights).sum() / weights.sum()
    if not torch.isfinite(loss):
        raise ManagerError('nonfinite', 'Nonfinite weighted loss')
    return loss


def check_frozen_state(before_hash, candidate):
    """训练后 encoder（含 buffer）必须逐字节不变、不求梯度、处于 eval 模式。"""
    if hash_module(candidate.encoder) != before_hash:
        raise ManagerError('training_failed', 'Frozen encoder parameters or buffers changed')
    if any(p.requires_grad for p in candidate.encoder.parameters()) or any(
        m.training for m in candidate.encoder.modules()
    ):
        raise ManagerError('training_failed', 'Encoder must remain frozen and in eval mode')


def train_decoder_candidate(active_model, batch, update_cfg, seed, deadline, progress_cb=None):
    """复制活动模型并用加权 MSE 训练 decoder，返回未保存的 CandidateResult。

    update_cfg：steps、batch_size、learning_rate、device，可选 min_train_users。
    deadline 为 time.monotonic() 的绝对截止时间或 None；progress_cb 收到累计的实际步数。
    已完成的优化步数即使后续失败也照常计费；失败或中途停止的模型不会返回。
    """
    started = time.monotonic()
    result = CandidateResult()
    candidate = None
    before_hash = None
    try:
        if not isinstance(update_cfg, dict):
            raise ManagerError('invalid_input', 'update_cfg must be a dict')
        steps = update_cfg.get('steps', 50)
        batch_size = update_cfg.get('batch_size', 32)
        minimum = update_cfg.get('min_train_users', 1)
        learning_rate = update_cfg.get('learning_rate', 3e-5)
        if any(type(v) is not int or v <= 0 for v in (steps, batch_size, minimum)):
            raise ManagerError('invalid_input', 'Training counts must be positive integers')
        if not np.isfinite(learning_rate) or learning_rate <= 0:
            raise ManagerError('invalid_input', 'Invalid learning rate')
        if deadline is not None and not np.isfinite(deadline):
            raise ManagerError('invalid_input', 'Invalid deadline')
        if deadline is not None and time.monotonic() >= deadline:
            raise ManagerError('timeout', 'Training deadline already expired')
        before_hash = hash_module(active_model.encoder)
        before_decoder = hash_module(active_model.decoder)
        if batch.encoder_hash != before_hash or batch.transform_id != getattr(
            active_model, 'transform_id', TRANSFORM_ID
        ):
            raise ManagerError('incompatible_model', 'Training code encoder/preprocessing mismatch')
        cfg = model_config(active_model)
        n = len(batch.rows)
        require_shape(
            'training codes', batch.codes, (n, cfg['channel'] * cfg['nt'] * cfg['nc'] // cfg['cr'])
        )
        require_shape('training target', batch.target, (n, cfg['channel'], cfg['nt'], cfg['nc']))
        dataset = CodeLabelDataset(batch)
        eligible = np.flatnonzero(np.asarray(batch.weights) > 0)
        if len(eligible) < minimum:
            raise ManagerError('insufficient_users', 'Not enough positive-weight independent users')
        candidate = clone_for_update(active_model)
        device = torch.device(update_cfg.get('device', 'cpu'))
        candidate.to(device)
        candidate.encoder.eval()
        candidate.decoder.train()
        parameters = list(candidate.decoder.parameters())
        if not parameters:
            raise ManagerError('training_failed', 'Decoder has no trainable parameters')
        optimizer = torch.optim.Adam(parameters, lr=float(learning_rate))
        rng = np.random.default_rng(seed)
        # 固定 dropout 随机性，同时不影响调用方的 torch 随机状态
        devices = (
            [device.index if device.index is not None else torch.cuda.current_device()]
            if device.type == 'cuda'
            else []
        )
        with torch.random.fork_rng(devices=devices):
            torch.manual_seed(int(seed))
            order = np.empty(0, dtype=np.int64)
            offset = 0
            for _ in range(steps):
                if deadline is not None and time.monotonic() >= deadline:
                    raise ManagerError('timeout', 'Training deadline exceeded')
                if offset >= len(order):
                    order = rng.permutation(eligible)
                    offset = 0
                indices = order[offset : offset + min(batch_size, len(eligible))]
                offset += len(indices)
                code = dataset.codes[indices].to(device)
                target = dataset.target[indices].to(device)
                weight = dataset.weights[indices].to(device)
                optimizer.zero_grad(set_to_none=True)
                pred = candidate.decoder(code)
                loss = weighted_mse(pred, target, weight)
                loss.backward()
                if not any(p.grad is not None for p in parameters):
                    raise ManagerError('training_failed', 'No decoder gradients')
                if any(p.grad is not None and not torch.isfinite(p.grad).all() for p in parameters):
                    raise ManagerError('nonfinite', 'Nonfinite decoder gradient')
                if deadline is not None and time.monotonic() >= deadline:
                    raise ManagerError(
                        'timeout', 'Training deadline exceeded before optimizer step'
                    )
                optimizer.step()
                result.steps += 1
                value = float(loss.detach().cpu())
                if result.loss_first is None:
                    result.loss_first = value
                result.loss_last = value
                if progress_cb is not None:
                    progress_cb(result.steps)
                if any(
                    not torch.isfinite(value).all()
                    for value in candidate.decoder.state_dict().values()
                ):
                    raise ManagerError('nonfinite', 'Nonfinite decoder state after step')
                if deadline is not None and time.monotonic() >= deadline:
                    raise ManagerError('timeout', 'Training deadline exceeded after optimizer step')
        check_frozen_state(before_hash, candidate)
        result.encoder_unchanged = True
        if hash_module(candidate.decoder) == before_decoder:
            raise ManagerError('training_failed', 'Decoder state did not change')
        candidate.decoder.eval()
        result.status = 'ok'
        result.model = candidate
    except (ManagerError, RuntimeError, ValueError, FloatingPointError) as exc:
        # 数值或 torch 错误（NaN、显存不足、形状错误）属于预期的训练失败；
        # 其他类型的异常是程序错误，直接向上抛出。
        result.status = 'failed'
        result.error_code = exc.code if isinstance(exc, ManagerError) else 'training_failed'
        if candidate is not None and before_hash is not None:
            result.encoder_unchanged = hash_module(candidate.encoder) == before_hash
        # 失败或只训练了一半的模型不返回，避免被误当作可上线候选
        result.model = None
    finally:
        result.seconds = time.monotonic() - started
    return result
