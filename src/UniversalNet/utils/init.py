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


def load_checkpoint(model, path):
    """安全（weights_only）且严格地加载整模型权重。"""
    checkpoint = torch.load(path, weights_only=True, map_location='cpu')
    state = checkpoint['state_dict']
    state = {k: v for k, v in state.items()
             if not k.endswith(('total_ops', 'total_params'))}
    model.load_state_dict(state, strict=True)
    return checkpoint


def init_model(args):
    """按命令行参数用工厂构建 encoder/decoder 组合模型。"""
    model = universal_csi(encoder_name=args.encoder, decoder_name=args.decoder,
                          reduction=args.cr, d_model=args.d_model,
                          channel=args.channel, nt=args.nt, nc=args.nc,
                          dim_feedforward=args.dim_feedforward,
                          hidden=args.hidden, num_blocks=args.num_blocks)
    if args.pretrained:
        load_checkpoint(model, args.pretrained)
    return model
