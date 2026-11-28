"""CsiNet+ 图 2 的五层 RefineNet 重建，最终残差输出保留符号。"""

from torch import nn

from ..encoders.crnet import ConvBN


class RefineNetBlock(nn.Module):
    def __init__(self, activate_output):
        super().__init__()
        self.residual = nn.Sequential(
            ConvBN(2, 8, 7),
            nn.LeakyReLU(0.3),
            ConvBN(8, 16, 5),
            nn.LeakyReLU(0.3),
            ConvBN(16, 2, 3),
            nn.Tanh() if activate_output else nn.Identity(),
        )
        self.output = nn.ReLU() if activate_output else nn.Identity()

    def forward(self, x):
        return self.output(x + self.residual(x))


class CsiNetPlusDecoder(nn.Module):
    def __init__(self, nt, nc, code_dim):
        super().__init__()
        self.shape = (2, nt, nc)
        self.fc = nn.Linear(code_dim, 2 * nt * nc)
        self.initial = nn.Sequential(ConvBN(2, 2, 7), nn.Sigmoid())
        self.refinement = nn.Sequential(
            *(RefineNetBlock(activate_output=True) for _ in range(4)),
            RefineNetBlock(activate_output=False),
        )

    def forward(self, code):
        initial = self.initial(self.fc(code).reshape(-1, *self.shape))
        return self.refinement(initial)
