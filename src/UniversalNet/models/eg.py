"""单行阵列 EG-CsiNet，接收以零频偏为中心的复数频响。"""

from dataclasses import dataclass
import math

import torch


def angle_delay(channel):
    delay = torch.fft.ifft(torch.fft.ifftshift(channel, dim=-1), dim=-1, norm="ortho")
    return torch.fft.fft(delay, dim=-2, norm="ortho")


def frequency_response(channel):
    delay = torch.fft.ifft(channel, dim=-2, norm="ortho")
    frequency = torch.fft.fft(delay, dim=-1, norm="ortho")
    return torch.fft.fftshift(frequency, dim=-1)


@dataclass
class AlignedClusters:
    channels: torch.Tensor
    counts: torch.Tensor
    peaks: torch.Tensor
    phases: torch.Tensor
    discarded_energy: torch.Tensor
    fallback_count: torch.Tensor
    capped_count: torch.Tensor


class ClusterAlignment:
    """SVD 簇选择、过采样峰值扫描和相位恢复共用同一坐标约定。"""

    def __init__(self, nt, nc, max_clusters, energy, angle_oversample, delay_oversample, phase_bits):
        self.nt = nt
        self.nc = nc
        self.max_clusters = max_clusters
        self.energy = energy
        self.angle_bins = nt * angle_oversample
        self.delay_bins = nc * delay_oversample
        self.phase_bits = phase_bits
        self.phase_levels = 1 << phase_bits

    def _counts(self, eigenvalues):
        rank = eigenvalues.shape[-1]
        positions = torch.arange(rank, device=eigenvalues.device)
        remaining = rank - positions
        snapshots = max(self.nt, self.nc)
        # MDL 比较尾部特征值的算术/几何均值。统一相对数值下限，避免 log(0)。
        relative = (eigenvalues / eigenvalues[:, :1]).clamp_min(1e-12)
        sums = relative.flip(-1).cumsum(-1).flip(-1)
        log_sums = relative.log().flip(-1).cumsum(-1).flip(-1)
        penalty = 0.5 * positions * (2 * rank - positions) * math.log(snapshots)
        mdl = (snapshots * (remaining * (sums / remaining).log() - log_sums) + penalty).argmin(-1)
        cumulative = eigenvalues.cumsum(-1)
        by_energy = (cumulative < self.energy * cumulative[:, -1:]).sum(-1) + 1
        raw_counts = torch.minimum(mdl, by_energy)
        return raw_counts.clamp(1, self.max_clusters), (raw_counts == 0).sum(), (
            raw_counts > self.max_clusters
        ).sum()

    def _peak_ramp(self, peaks):
        angle = torch.div(peaks, self.delay_bins, rounding_mode="floor")
        delay = peaks % self.delay_bins
        antennas = torch.arange(self.nt, device=peaks.device, dtype=torch.float32)
        frequencies = torch.arange(self.nc, device=peaks.device, dtype=torch.float32) - self.nc // 2
        phase = (delay[:, None, None] * frequencies / self.delay_bins
                 - angle[:, None, None] * antennas[:, None] / self.angle_bins)
        return torch.polar(torch.ones_like(phase), 2 * math.pi * phase)

    def _phase_rotation(self, phases):
        phase = phases.to(torch.float32) * (2 * math.pi / self.phase_levels)
        return torch.polar(torch.ones_like(phase), -phase)[:, None, None]

    @torch.no_grad()
    def decompose(self, channel):
        power = channel.abs().square().sum(dim=(-2, -1))
        if not bool((torch.isfinite(power) & (power > 0)).all()):
            raise ValueError("EG requires finite positive-energy CSI")
        u, singular, vh = torch.linalg.svd(channel, full_matrices=False)
        eigenvalues = singular.to(torch.float64).square()
        counts, fallback, capped = self._counts(eigenvalues)
        positions = torch.arange(singular.shape[-1], device=channel.device)
        owners, ranks = torch.where(positions < counts[:, None])
        antenna_factor = u.transpose(-2, -1)[owners, ranks]
        frequency_factor = vh[owners, ranks]
        # 秩一矩阵的角度和时延投影可分离，分别扫描两个短向量。
        angle = torch.fft.fft(antenna_factor, n=self.angle_bins).abs().argmax(-1)
        # 中心频点约定只改变零填充投影的常数相位，峰值索引相同。
        delay = torch.fft.ifft(frequency_factor, n=self.delay_bins).abs().argmax(-1)
        components = (singular[owners, ranks, None, None]
                      * antenna_factor[..., None] * frequency_factor[:, None, :])
        peaks = angle * self.delay_bins + delay
        shifted = components * self._peak_ramp(peaks)
        peak_phase = torch.angle(shifted.sum(dim=(-2, -1)))
        phases = torch.round(peak_phase * self.phase_levels / (2 * math.pi)).long() % self.phase_levels
        channels = angle_delay(shifted * self._phase_rotation(phases))
        discarded = eigenvalues.masked_fill(positions < counts[:, None], 0).sum(-1)
        return AlignedClusters(channels, counts, peaks, phases, discarded, fallback, capped)

    def restore(self, clusters, counts, peaks, phases):
        components = frequency_response(clusters) * (
            self._peak_ramp(peaks) * self._phase_rotation(phases)
        ).conj()
        owners = torch.repeat_interleave(
            torch.arange(len(counts), device=counts.device), counts, output_size=len(clusters)
        )
        channel = components.new_zeros((len(counts), self.nt, self.nc))
        return channel.index_add(0, owners, components)
