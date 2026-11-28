"""CRNet 多尺度重建，末端保留有符号输出以适配本项目 CSI。"""

import torch
from torch import nn

from ..encoders.crnet import ConvBN


class CRBlock(nn.Module):
    def __init__(self, activate_output=True):
        super().__init__()
        self.wide = nn.Sequential(
            ConvBN(2, 7, 3),
            nn.LeakyReLU(0.3),
            ConvBN(7, 7, (1, 9)),
            nn.LeakyReLU(0.3),
            ConvBN(7, 7, (9, 1)),
        )
        self.narrow = nn.Sequential(
            ConvBN(2, 7, (1, 5)),
            nn.LeakyReLU(0.3),
            ConvBN(7, 7, (5, 1)),
        )
        self.fuse = ConvBN(14, 2, 1)
        self.activate = nn.LeakyReLU(0.3)
        self.output = nn.LeakyReLU(0.3) if activate_output else nn.Identity()

    def forward(self, x):
        merged = torch.cat((self.wide(x), self.narrow(x)), dim=1)
        return self.output(x + self.fuse(self.activate(merged)))


class CRNetDecoder(nn.Module):
    def __init__(self, nt, nc, code_dim):
        super().__init__()
        self.shape = (2, nt, nc)
        self.fc = nn.Linear(code_dim, 2 * nt * nc)
        self.reconstruction = nn.Sequential(
            ConvBN(2, 2, 5),
            nn.LeakyReLU(0.3),
            CRBlock(),
            CRBlock(activate_output=False),
        )

    def forward(self, code):
        return self.reconstruction(self.fc(code).reshape(-1, *self.shape))
