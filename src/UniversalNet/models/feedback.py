"""统一普通与 EG 的训练、整数反馈和接收端重建。"""

from dataclasses import asdict, dataclass, fields

import torch
from torch import nn
from torch.nn import functional as F

from .UniversalCSI import UniversalCSIModel
from .decoders.crnet import CRNetDecoder
from .decoders.csinet_plus import CsiNetPlusDecoder
from .decoders.transnet import TransNetDecoder
from .eg import ClusterAlignment, angle_delay, frequency_response
from .encoders.crnet import CRNetEncoder
from .encoders.csinet_plus import CsiNetPlusEncoder
from .encoders.transnet import TransNetEncoder


_BACKBONE_VARIANTS = {
    "csinet_plus": "csinet_plus_signed_skip_v1",
    "crnet": "crnet_identity_tail_v1",
    "transnet": "transnet_original_v1",
}


@dataclass(frozen=True)
class FeedbackConfig:
    architecture: str
    mode: str
    quant_bits: int
    code_dim: int
    nt: int
    nc: int
    d_model: int
    dim_feedforward: int
    max_clusters: int
    cluster_energy: float
    angle_oversample: int
    delay_oversample: int
    phase_bits: int

    def __post_init__(self):
        if self.architecture not in tuple(_BACKBONE_VARIANTS):
            raise ValueError(f"unknown architecture {self.architecture!r}")
        if self.mode not in ("plain", "eg"):
            raise ValueError(f"unknown mode {self.mode!r}")
        if type(self.quant_bits) is not int or not 0 <= self.quant_bits <= 8:
            raise ValueError("quant_bits must be an integer in [0, 8]")
        for name in (
            "nt", "nc", "code_dim", "d_model", "dim_feedforward", "max_clusters",
            "angle_oversample", "delay_oversample", "phase_bits",
        ):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        input_dim = 2 * self.nt * self.nc
        if self.code_dim > input_dim:
            raise ValueError("code_dim exceeds the input dimension")
        if self.architecture == "transnet" and (self.d_model % 2 or input_dim % self.d_model):
            raise ValueError("TransNet uses an even d_model that divides the input dimension")
        if (type(self.cluster_energy) not in (int, float) or not 0 < self.cluster_energy <= 1
                or not 1 <= self.phase_bits <= 8):
            raise ValueError("cluster_energy must be in (0, 1] and phase_bits in [1, 8]")
        if self.mode == "eg" and self.max_clusters > min(self.nt, self.nc):
            raise ValueError("max_clusters exceeds the rank supported by the matrix dimensions")

    def as_spec(self):
        return {
            "schema_version": 1,
            "preprocess_id": "parcel_cfr_aligned_rms_v1",
            "quantizer": "uniform_tanh_v1",
            "backbone_variant": _BACKBONE_VARIANTS[self.architecture],
            **asdict(self),
        }

    @classmethod
    def from_spec(cls, spec):
        if not isinstance(spec, dict):
            raise ValueError("checkpoint feedback config must be a dictionary")
        architecture = spec.get("architecture")
        if architecture not in tuple(_BACKBONE_VARIANTS):
            raise ValueError("unknown checkpoint architecture")
        expected = {
            "schema_version": 1,
            "preprocess_id": "parcel_cfr_aligned_rms_v1",
            "quantizer": "uniform_tanh_v1",
            "backbone_variant": _BACKBONE_VARIANTS[architecture],
        }
        if any(spec.get(key) != value for key, value in expected.items()):
            raise ValueError("unsupported checkpoint feedback version, backbone variant, or preprocessing")
        keys = expected.keys() | {field.name for field in fields(cls)}
        if spec.keys() != keys:
            raise ValueError("invalid checkpoint feedback config fields")
        return cls(**{key: value for key, value in spec.items() if key not in expected})


@dataclass(frozen=True)
class DecodingReport:
    code: torch.Tensor
    count_codes: torch.Tensor | None = None
    peaks: torch.Tensor | None = None
    phases: torch.Tensor | None = None


def _complex(ri):
    return torch.complex(ri[:, 0], ri[:, 1])


def _real_imag(complex_channel):
    return torch.stack((complex_channel.real, complex_channel.imag), dim=1)


class FeedbackModel(nn.Module):
    def __init__(self, config):
        super().__init__()
        self.config = config
        nt, nc, length = config.nt, config.nc, config.code_dim
        if config.architecture == "csinet_plus":
            encoder = CsiNetPlusEncoder(nt, nc, length)
            decoder = CsiNetPlusDecoder(nt, nc, length)
        elif config.architecture == "crnet":
            encoder = CRNetEncoder(nt=nt, nc=nc, code_dim=length)
            decoder = CRNetDecoder(nt, nc, length)
        else:
            options = dict(nt=nt, nc=nc, code_dim=length, d_model=config.d_model,
                           dim_feedforward=config.dim_feedforward)
            encoder = TransNetEncoder(**options)
            decoder = TransNetDecoder(**options)
        self.codec = UniversalCSIModel(
            encoder, decoder, "transnet" if config.architecture == "transnet" else "typed"
        )
        self.eg = None
        if config.mode == "eg":
            self.eg = ClusterAlignment(
                nt, nc, config.max_clusters, config.cluster_energy, config.angle_oversample,
                config.delay_oversample, config.phase_bits,
            )

    @property
    def quant_max(self):
        return (1 << self.config.quant_bits) - 1

    def _symbols(self, latent):
        return ((latent.clamp(-1, 1) + 1) * (self.quant_max / 2)).round().to(torch.uint8)

    def _dequantize(self, symbols):
        return symbols.to(torch.float32) * (2 / self.quant_max) - 1

    def _encode(self, aligned):
        latent = self.codec.encode(_real_imag(aligned))
        if not bool(torch.isfinite(latent).all()):
            raise FloatingPointError("nonfinite feedback latent before quantization")
        return latent.tanh()

    def _prepare(self, x):
        expected = (2, self.config.nt, self.config.nc)
        if x.ndim != 4 or tuple(x.shape[1:]) != expected or x.dtype != torch.float32:
            raise ValueError(f"expected float32 CSI with axes [batch,{expected}], got {x.dtype} {tuple(x.shape)}")
        channel = _complex(x)
        if self.eg is None:
            return angle_delay(channel), None
        clusters = self.eg.decompose(channel)
        return clusters.channels, clusters

    def training_loss(self, x):
        aligned, _ = self._prepare(x)
        latent = self._encode(aligned)
        if self.config.quant_bits:
            hard = self._dequantize(self._symbols(latent))
            # 前向使用硬量化值，反向沿未量化码字传梯度。
            latent = hard + (latent - latent.detach())
        return F.mse_loss(self.codec.decoder(latent), _real_imag(aligned)), len(aligned)

    def _report(self, latent, clusters):
        code = self._symbols(latent) if self.config.quant_bits else latent
        if clusters is None:
            return DecodingReport(code)
        return DecodingReport(code, clusters.counts - 1, clusters.peaks, clusters.phases)

    def encode_feedback(self, x):
        aligned, clusters = self._prepare(x)
        return self._report(self._encode(aligned), clusters)

    def decode_feedback(self, report):
        if report.code.ndim != 2 or report.code.shape[1] != self.config.code_dim:
            raise ValueError("wrong feedback code shape")
        if self.config.quant_bits:
            if report.code.dtype != torch.uint8 or bool((report.code > self.quant_max).any()):
                raise ValueError("invalid quantized feedback indices")
            latent = self._dequantize(report.code)
        else:
            if report.code.dtype != torch.float32:
                raise ValueError("expected floating point feedback")
            latent = report.code
        if self.eg is None:
            if any(x is not None for x in (report.count_codes, report.peaks, report.phases)):
                raise ValueError("unexpected cluster metadata for plain feedback")
            return _real_imag(frequency_response(_complex(self.codec.decoder(latent))))

        counts, peaks, phases = report.count_codes, report.peaks, report.phases
        if any(x is None or x.ndim != 1 or x.dtype != torch.long for x in (counts, peaks, phases)):
            raise ValueError("missing or invalid EG cluster metadata")
        if bool(((counts < 0) | (counts >= self.eg.max_clusters)).any()):
            raise ValueError("invalid EG cluster count field")
        counts = counts + 1
        if int(counts.sum()) != len(latent) or len(peaks) != len(latent) or len(phases) != len(latent):
            raise ValueError("EG counts and number of codewords disagree")
        if bool(((peaks < 0) | (peaks >= self.eg.angle_bins * self.eg.delay_bins)).any()):
            raise ValueError("invalid EG peak field")
        if bool(((phases < 0) | (phases >= self.eg.phase_levels)).any()):
            raise ValueError("invalid EG phase field")
        aligned = _complex(self.codec.decoder(latent))
        return _real_imag(self.eg.restore(aligned, counts, peaks, phases))

    def forward(self, x):
        return self.decode_feedback(self.encode_feedback(x))

    def evaluate_batch(self, x):
        aligned, clusters = self._prepare(x)
        latent = self._encode(aligned)
        report = self._report(latent, clusters)
        estimate = self.decode_feedback(report)
        stats = {
            "bits": None, "endpoint_symbols": 0, "symbols": latent.numel(),
            "tanh_saturated": int((latent.abs() >= .999).sum()),
        }
        if clusters is not None:
            peak_bits = (self.eg.angle_bins * self.eg.delay_bins - 1).bit_length()
            count_bits = (self.eg.max_clusters - 1).bit_length()
            stats["metadata_bits"] = count_bits + clusters.counts * (peak_bits + self.eg.phase_bits)
        if self.config.quant_bits:
            code_bits = self.config.code_dim * self.config.quant_bits
            stats["endpoint_symbols"] = int(((report.code == 0) | (report.code == self.quant_max)).sum())
            if clusters is None:
                stats["bits"] = torch.full((len(x),), code_bits, device=x.device)
            else:
                stats["bits"] = stats["metadata_bits"] + clusters.counts * code_bits
        if clusters is not None:
            stats.update(
                clusters=clusters.counts, discarded_energy=clusters.discarded_energy.sum(),
                fallback=int(clusters.fallback_count), capped=int(clusters.capped_count),
            )
        return estimate, stats
