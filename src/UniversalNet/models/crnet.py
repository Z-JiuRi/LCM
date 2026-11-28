"""CRNet 的多尺度卷积编码与解码，末级残差块保留有符号输出。"""

from collections import OrderedDict

import torch
from torch import nn


class ConvBN(nn.Sequential):
    def __init__(self, in_planes, out_planes, kernel_size, stride=1, groups=1):
        if not isinstance(kernel_size, int):
            padding = [(i - 1) // 2 for i in kernel_size]
        else:
            padding = (kernel_size - 1) // 2
        super().__init__(OrderedDict([
            ("conv", nn.Conv2d(in_planes, out_planes, kernel_size, stride,
                               padding=padding, groups=groups, bias=False)),
            ("bn", nn.BatchNorm2d(out_planes)),
        ]))


class CRNetEncoder(nn.Module):
    def __init__(self, reduction=4, channel=2, nt=32, nc=32, *, code_dim=None):
        super().__init__()
        input_dim = channel * nt * nc
        self.encoder1 = nn.Sequential(OrderedDict([
            ("conv3x3_bn", ConvBN(channel, 2, 3)),
            ("relu1", nn.LeakyReLU(negative_slope=0.3, inplace=True)),
            ("conv1x9_bn", ConvBN(2, 2, [1, 9])),
            ("relu2", nn.LeakyReLU(negative_slope=0.3, inplace=True)),
            ("conv9x1_bn", ConvBN(2, 2, [9, 1])),
        ]))
        self.encoder2 = ConvBN(channel, 2, 3)
        self.encoder_conv = nn.Sequential(OrderedDict([
            ("relu1", nn.LeakyReLU(negative_slope=0.3, inplace=True)),
            ("conv1x1_bn", ConvBN(4, 2, 1)),
            ("relu2", nn.LeakyReLU(negative_slope=0.3, inplace=True)),
        ]))
        self.fc = nn.Linear(input_dim, input_dim // reduction if code_dim is None else code_dim)

    def forward(self, x):
        out = torch.cat((self.encoder1(x), self.encoder2(x)), dim=1)
        out = self.encoder_conv(out)
        return self.fc(out.flatten(1))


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
