"""CSI 编解码器的构建、组合与参数初始化。"""

import torch.nn as nn

from .crnet import CRNetDecoder, CRNetEncoder
from .csinet_plus import CsiNetPlusDecoder, CsiNetPlusEncoder
from .transnet import TransNetDecoder, TransNetEncoder

ARCHITECTURES = ("csinet_plus", "crnet", "transnet")

__all__ = [
    "ARCHITECTURES",
    "universal_csi",
    "UniversalCSIModel",
    "build_encoder",
    "build_decoder",
    "select_init_strategy",
    "CsiNetPlusEncoder",
    "CsiNetPlusDecoder",
    "CRNetEncoder",
    "CRNetDecoder",
    "TransNetEncoder",
    "TransNetDecoder",
]


def select_init_strategy(encoder_name, decoder_name):
    encoder_name = encoder_name.lower()
    decoder_name = decoder_name.lower()
    if encoder_name == "transnet" and decoder_name == "transnet":
        return "transnet"
    return "typed"


class UniversalCSIModel(nn.Module):
    def __init__(self, encoder, decoder, init_strategy="typed"):
        super().__init__()
        self.encoder = encoder
        self.decoder = decoder
        self.init_strategy = init_strategy
        self._reset_parameters(init_strategy)

    def _reset_parameters(self, strategy):
        if strategy == "transnet":
            self._reset_transnet_parameters()
        elif strategy == "typed":
            self._reset_typed_parameters()
        else:
            raise ValueError(f"Unknown init strategy: {strategy}")

    def _reset_transnet_parameters(self):
        for p in self.parameters():
            if p.dim() > 1:
                nn.init.xavier_uniform_(p)

    def _reset_typed_parameters(self):
        for module in self.modules():
            if isinstance(module, nn.MultiheadAttention):
                if module.in_proj_weight is not None:
                    nn.init.xavier_uniform_(module.in_proj_weight)
                if module.in_proj_bias is not None:
                    nn.init.constant_(module.in_proj_bias, 0)
                continue

            if isinstance(module, nn.Linear):
                nn.init.xavier_uniform_(module.weight)
                if module.bias is not None:
                    nn.init.constant_(module.bias, 0)
            elif isinstance(module, (nn.Conv1d, nn.Conv2d, nn.ConvTranspose1d,
                                    nn.ConvTranspose2d)):
                nn.init.kaiming_uniform_(module.weight, a=0.3,
                                         nonlinearity="leaky_relu")
                if module.bias is not None:
                    nn.init.constant_(module.bias, 0)
            elif isinstance(module, (nn.BatchNorm1d, nn.BatchNorm2d,
                                    nn.LayerNorm, nn.GroupNorm)):
                if module.weight is not None:
                    nn.init.constant_(module.weight, 1)
                if module.bias is not None:
                    nn.init.constant_(module.bias, 0)

    def forward(self, x):
        code = self.encode(x)
        return self.decoder(code)

    def encode(self, x):
        return self.encoder(x)


def build_encoder(name, reduction=4, d_model=64, channel=2, nt=32, nc=32,
                  dim_feedforward=None, *, code_dim=None):
    name = name.lower()
    if name == "csinet_plus":
        if channel != 2:
            raise ValueError("CsiNet+ requires two real/imaginary channels")
        length = 2 * nt * nc // reduction if code_dim is None else code_dim
        return CsiNetPlusEncoder(nt, nc, length)
    if name == "crnet":
        return CRNetEncoder(reduction, channel, nt, nc, code_dim=code_dim)
    if name == "transnet":
        return TransNetEncoder(reduction, d_model, channel, nt, nc,
                               dim_feedforward, code_dim=code_dim)
    raise ValueError(f"Unknown encoder: {name}")


def build_decoder(name, reduction=4, d_model=64, channel=2, nt=32, nc=32,
                  dim_feedforward=None, hidden=16, num_blocks=2, *, code_dim=None):
    """构建解码器。hidden 和 num_blocks 用于兼容既有调用。"""
    name = name.lower()
    if name == "transnet":
        return TransNetDecoder(reduction, d_model, channel, nt, nc,
                               dim_feedforward, code_dim=code_dim)
    if name in ("csinet_plus", "crnet"):
        if channel != 2:
            raise ValueError(f"{name} decoder requires two real/imaginary channels")
        length = 2 * nt * nc // reduction if code_dim is None else code_dim
        decoder = CsiNetPlusDecoder if name == "csinet_plus" else CRNetDecoder
        return decoder(nt, nc, length)
    raise ValueError(f"Unknown decoder: {name}")


def universal_csi(encoder_name="transnet", reduction=4, d_model=64,
                  channel=2, nt=32, nc=32, dim_feedforward=2048,
                  decoder_name="transnet", hidden=16, num_blocks=2, *, code_dim=None):
    """组合指定的编解码器。显式 code_dim 优先于由 reduction 推导的长度。"""
    encoder = build_encoder(encoder_name, reduction, d_model, channel, nt, nc,
                            dim_feedforward, code_dim=code_dim)
    decoder = build_decoder(decoder_name, reduction, d_model, channel, nt, nc,
                            dim_feedforward, hidden, num_blocks, code_dim=code_dim)
    return UniversalCSIModel(encoder, decoder,
                             select_init_strategy(encoder_name, decoder_name))
