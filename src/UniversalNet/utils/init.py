"""设备与模型初始化、整模型权重加载（从 UniversalCSI 抽取，只保留整模型训练所需部分）。"""
import random
import numpy as np
import torch
from models import universal_csi


def init_device(args):
    """按 --cpu / --gpu 选择设备，返回 (device, 是否 pin_memory)。"""
    random.seed(args.seed); np.random.seed(args.seed); torch.manual_seed(args.seed)
    torch.set_num_threads(args.torch_num_threads)
    if args.cpu:
        return torch.device('cpu'), False
    if not torch.cuda.is_available():
        raise RuntimeError('CUDA unavailable; use --cpu')
    torch.cuda.set_device(args.gpu)
    torch.cuda.manual_seed_all(args.seed)
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False
    return torch.device('cuda', args.gpu), True


def read_checkpoint(path):
    """在 CPU 上读取分离保存的权重和配置。"""
    checkpoint = torch.load(path, weights_only=True, map_location='cpu')
    if not isinstance(checkpoint, dict) or not isinstance(checkpoint.get('state_dict'), dict):
        raise ValueError('invalid pretrained checkpoint')
    return checkpoint


def load_weights(model, checkpoint):
    """严格加载整模型权重，兼容旧权重里的 THOP 统计键。"""
    state = checkpoint['state_dict']
    state = {k: v for k, v in state.items()
             if not k.endswith(('total_ops', 'total_params'))}
    model.load_state_dict(state, strict=True)


def init_model(config):
    """构建已预处理张量使用的连续反馈模型。"""
    args = dict(config)
    for old, new in (('encoder', 'encoder_name'), ('decoder', 'decoder_name'), ('cr', 'reduction')):
        args[new] = args.pop(old)
    return universal_csi(**args)
