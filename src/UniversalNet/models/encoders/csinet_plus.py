"""CsiNet+ 的大卷积核编码器，瓶颈头由反馈流程统一约束范围。"""

from torch import nn

from .crnet import ConvBN


class CsiNetPlusEncoder(nn.Module):
    def __init__(self, nt, nc, code_dim):
        super().__init__()
        self.features = nn.Sequential(
            ConvBN(2, 2, 7),
            nn.LeakyReLU(0.3),
            ConvBN(2, 2, 7),
            nn.LeakyReLU(0.3),
        )
        self.fc = nn.Linear(2 * nt * nc, code_dim)

    def forward(self, x):
        return self.fc(self.features(x).flatten(1))
