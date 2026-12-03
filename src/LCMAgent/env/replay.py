"""静态地块窗口回放。只有模拟环境可读原 CSI，策略只收到带模型身份的效用证据。"""

from dataclasses import asdict, dataclass
from functools import lru_cache
from itertools import islice
from pathlib import Path

import numpy as np
import torch

from src.UniversalNet.dataloader.manifest import _frequency_grid, _open_csi

from ..engine.session import Evidence, Rules, Session
from .measurement import (
    NC,
    NT,
    beam_from_csi,
    bootstrap_interval,
    derive_seed,
    estimate_link_quality,
    estimate_probe_quality,
    sample_noise,
    simulate_link_pilots,
    simulate_probe,
)


@dataclass(frozen=True)
class Segment:
    csi: str
    windows: int
    cap_bits: int
    pair_cap_bits: int
    ack: bool = True
    link_bad: bool = False
    deliver_delayed_report: bool = False

    def __post_init__(self):
        if type(self.windows) is not int or self.windows < 1:
            raise ValueError("windows must be a positive integer")
        if any(type(v) is not bool for v in (self.ack, self.link_bad, self.deliver_delayed_report)):
            raise ValueError("ack and link_bad must be booleans")


@dataclass(frozen=True)
class ReportTag:
    profile: str
    version: str
    window: int
    generation: int


class ReportMismatch(ValueError):
    """接收方拒绝了身份或时序不匹配的报告。"""


def receive(model, expected, tag, payload):
    """同形状的不同编码器可能产生不可互解的码字，在进入 decoder 之前核对报告。"""
    if tag != expected or (tag.profile, tag.version) != (
        model.profile_name,
        model.profile_identity,
    ):
        raise ReportMismatch("wrong model version, window, or generation")
    return model.decode_feedback(payload)


class ReplayRadio:
    def __init__(self, bank, seed, input_noise, pilot_noise):
        self.bank = bank
        self.ue_load = lru_cache(maxsize=3)(bank.load)
        self.bs_load = lru_cache(maxsize=3)(bank.load)
        self.last_packet = None
        self.seed, self.input_noise, self.pilot_noise = seed, input_noise, pilot_noise

    @torch.inference_mode()
    def report(self, name, window, observed, *, delayed=False):
        card = self.bank.profiles[name]
        expected = ReportTag(name, card.identity, window.index, window.generation)
        model = self.ue_load(name)
        payload = model.encode_feedback(observed)
        cfg = model.config
        # UE 发送方从已加载版本构造报告。按实际簇数计费，而非 uint8 容器字节数。
        tag = ReportTag(model.profile_name, model.profile_identity, window.index, window.generation)
        if payload.count_codes is None:
            bits = np.full(len(observed), cfg.quant_bits * cfg.code_dim, dtype=np.int64)
        else:
            clusters = payload.count_codes.cpu().numpy() + 1
            meta = (model.eg.angle_bins * model.eg.delay_bins - 1).bit_length() + cfg.phase_bits
            bits = (cfg.max_clusters - 1).bit_length() + clusters * (
                cfg.code_dim * cfg.quant_bits + meta
            )
        receiver = self.bs_load(name)
        dropped = 0
        if name == window.active:
            if delayed and self.last_packet is not None:
                old_tag, old_payload, n = self.last_packet
                try:
                    receive(receiver, expected, old_tag, old_payload)
                except ReportMismatch:
                    dropped = n
                else:
                    raise RuntimeError("stale report accepted")
            self.last_packet = tag, payload, len(observed)
        decoded = receive(receiver, expected, tag, payload).cpu().numpy()
        return decoded[:, 0] + 1j * decoded[:, 1], bits, dropped

    def packet_checkpoint(self):
        if self.last_packet is None:
            return None
        tag, _, count = self.last_packet
        return dict(tag=asdict(tag), count=count)

    def restore_packet(self, checkpoint):
        # 恢复的只有前一窗口的报告标识。迟到包先验版本和窗口，永远不解码其载荷。
        self.last_packet = (
            None if checkpoint is None else
            (ReportTag(**checkpoint["tag"]), None, checkpoint["count"])
        )

    def measure(self, window, clean, rows, delays, positions, rules, delayed=False,
                *, monitor_requested=None):
        # 仅在环境内用 sidecar 恢复原始相位；固定归一化信道功率模拟给定 SNR。
        grid = np.array(self.bank.frequency_grid_hz)
        restore = np.exp(-2j * np.pi * delays[:, None, None] * grid).astype(np.complex64)
        h = (clean[:, 0] + 1j * clean[:, 1]) * restore
        noise = np.stack(
            [
                sample_noise(
                    (NT, NC),
                    self.input_noise,
                    derive_seed(self.seed, window.region, row, "input", "ue", window.index),
                )
                for row in rows
            ]
        )
        measured = h + noise
        rms = np.sqrt(np.mean(np.abs(measured) ** 2, axis=(1, 2), keepdims=True))
        # UE 从自己测到的频响寻找最强时延抽头，分辨率 1/(NC·Δf)。
        taps = np.fft.ifft(np.fft.ifftshift(measured, axes=-1), axis=-1)
        delay_hat = np.mean(abs(taps) ** 2, axis=1).argmax(axis=-1) / (NC * (grid[1] - grid[0]))
        alignment = np.exp(2j * np.pi * delay_hat[:, None, None] * grid).astype(np.complex64)
        measured = (measured / rms) * alignment
        x = torch.from_numpy(np.stack((measured.real, measured.imag), axis=1))
        active, service, dropped = self.report(window.active, window, x, delayed=delayed)
        ratio = float(
            np.sum(abs(active * rms * alignment.conj() - h).astype(np.float64) ** 2)
            / np.sum(abs(h).astype(np.float64) ** 2)
        )
        costs = dict(
            stale_reports_dropped=dropped,
            service_bits=int(service.sum()),
            shadow_bits=0,
            pilot_symbols=0,
            max_service_bits=int(service.max()),
            max_pair_bits=0,
        )
        if (rules.quality_floor is not None if monitor_requested is None else monitor_requested):
            tones = np.arange(0, NC, 8)
            received = simulate_link_pilots(
                h,
                beam_from_csi(active)[:, None],
                tones,
                4,
                self.pilot_noise,
                (self.seed, window.region, window.index, "monitor", rows.tolist()),
            )
            costs["service_quality"] = float(
                estimate_link_quality(received, self.pilot_noise).mean()
            )
            costs["monitor_pilot_symbols"] = len(h) * len(tones) * 4
        if window.peer is None:
            return None, costs, ratio
        shadow, extra, _ = self.report(window.peer, window, x)
        # 排序固定为 [旧, 新]，不随哪一个当前在役而改变。
        estimates = (shadow, active) if window.purpose == "postcheck" else (active, shadow)
        beams = np.stack([beam_from_csi(y) for y in estimates], axis=1)
        tones, symbols = np.arange(0, NC, 8), 4
        samples = simulate_probe(
            h,
            beams,
            tones,
            symbols,
            self.pilot_noise,
            (self.seed, window.region, window.index, rows.tolist()),
        )
        quality = estimate_probe_quality(samples, self.pilot_noise)
        # 每块先求成对均值，再重采样空间块，避免相邻网格点充当独立证据。
        blocks, membership = np.unique(
            np.floor(positions[:, :2] / rules.block_m), axis=0, return_inverse=True
        )
        grouped = np.stack([quality[membership == i].mean(axis=0) for i in range(len(blocks))])
        low, high = bootstrap_interval(
            grouped,
            derive_seed(self.seed, window.region, 0, "interval", "paired", window.index),
            min_blocks=rules.min_blocks,
            level=1 - 0.05 / rules.shortlist,
        )
        costs.update(
            spatial_blocks=len(blocks),
            shadow_bits=int(extra.sum()),
            max_pair_bits=int((service + extra).max()),
            pilot_symbols=2 * len(h) * len(tones) * symbols,
        )
        return Evidence(window, len(rows), low, high), costs, ratio


def _samples(segments, base, size, seed, card):
    """每个文件确定性抽取互斥窗口；跨文件也核对 UE 身份，避免复核重用验证样本。"""
    shards, used = {}, set()
    for segment in segments:
        path = (base / segment.csi).resolve(strict=True)
        if path not in shards:
            if path.parent.parent.name != "parcels":
                raise ValueError(f"expected a parcel shard: {path}")
            region = path.parent.name
            root = path.parents[2]
            grid = _frequency_grid(root, NC)
            if (
                grid is None
                or card.frequency_grid_hz is None
                or not np.allclose(grid, card.frequency_grid_hz, rtol=1e-8, atol=1e-8)
            ):
                raise ValueError(f"missing or incompatible frequency grid: {path}")
            with np.load(path.with_name("ue.npz"), allow_pickle=False) as data:
                ids = data["ue_indices"]
                if (
                    ids.ndim != 1
                    or ids.dtype.kind not in "iu"
                    or np.any(ids < 0)
                    or len(np.unique(ids)) != len(ids)
                ):
                    raise ValueError(f"invalid or duplicate UE indices: {path}")
                valid = data["feedback_usable"]
                delays, positions = data["tau_ref_s"], data["ue_positions_m"]
            if delays.shape != ids.shape or positions.shape != (len(ids), 3):
                raise ValueError(f"invalid delay or position sidecar: {path}")
            if valid.dtype != np.bool_ or valid.shape != ids.shape:
                raise ValueError(f"invalid feedback_usable: {path}")
            array = _open_csi(path, (len(ids), 2, NT, NC), path)
            rng = np.random.default_rng(derive_seed(seed, region, 0, "allocation", "ue", 0))
            shards[path] = (
                array,
                ids,
                delays,
                positions,
                iter(rng.permutation(np.flatnonzero(valid)).tolist()),
            )
        array, ids, delays, positions, order = shards[path]
        for _ in range(segment.windows):
            indices = list(islice(order, size))
            if len(indices) != size:
                raise ValueError(f"not enough unused usable UE rows: {path}")
            rows = ids[indices]
            if used.intersection(rows.tolist()):
                raise ValueError(f"overlapping UE rows across replay shards: {path}")
            used.update(rows.tolist())
            clean = np.asarray(array[indices])
            if not np.isfinite(clean).all() or not np.any(clean != 0, axis=(1, 2, 3)).all():
                raise ValueError(f"invalid usable CSI: {path}")
            if not np.isfinite(delays[indices]).all() or not np.isfinite(positions[indices]).all():
                raise ValueError(f"invalid timing or position: {path}")
            yield segment, path.parent.name, rows, clean, delays[indices], positions[indices]


def replay(
    bank,
    base: Path,
    *,
    fallback,
    segments,
    supported=None,
    window_size=16,
    seed=42,
    input_noise=0.01,
    pilot_noise=0.1,
    rules=None,
    policy=None,
    adaptive=False,
):
    if type(window_size) is not int or window_size <= 0 or not segments:
        raise ValueError("provide a positive window_size and at least one segment")
    if (
        type(seed) is not int
        or not np.isfinite([input_noise, pilot_noise]).all()
        or (input_noise < 0 or pilot_noise <= 0)
    ):
        raise ValueError("invalid seed or noise variance")
    rules = Rules(**(rules or {}))
    session = Session(
        bank.profiles,
        fallback,
        bank.profiles.keys() if supported is None else supported,
        rules,
        policy=policy,
        adaptive=adaptive,
    )
    card = bank.profiles[fallback]
    if (card.config.nt, card.config.nc) != (NT, NC):
        raise ValueError("pilot simulator expects 32 antennas and 64 subcarriers")
    radio = ReplayRadio(bank, seed, input_noise, pilot_noise)
    segments = [Segment(**s) for s in segments]
    events, scores = [], []
    last_bad = False
    for segment, region, rows, clean, delays, positions in _samples(
        segments, base, window_size, seed, card
    ):
        ack = session.pending if segment.ack else None
        w = session.begin(
            region,
            segment.cap_bits,
            segment.pair_cap_bits,
            ack=ack,
            link_bad=segment.link_bad or (last_bad and region == session.region),
        )
        event = dict(
            **asdict(w),
            ue_indices=rows.tolist(),
            cap_bits=segment.cap_bits,
            pair_cap_bits=segment.pair_cap_bits,
            service_bits=0,
            shadow_bits=0,
            pilot_symbols=0,
            monitor_pilot_symbols=0,
            max_service_bits=0,
            max_pair_bits=0,
        )
        evidence = None
        last_bad = False
        if w.active is not None:
            evidence, costs, ratio = radio.measure(
                w, clean, rows, delays, positions, rules, segment.deliver_delayed_report
            )
            if (
                costs["max_service_bits"] > segment.cap_bits
                or costs["max_pair_bits"] > segment.pair_cap_bits
            ):
                raise RuntimeError("actual feedback exceeds admitted budget")
            event.update(costs)
            if rules.quality_floor is not None:
                last_bad = costs["service_quality"] < rules.quality_floor
            scores.append(dict(window=w.index, profile=w.active, nmse_linear=ratio))
        if evidence:
            event.update(
                paired_users=evidence.users, gain_low=evidence.low, gain_high=evidence.high
            )
        if evidence and evidence.users < rules.min_users:
            event["evidence_issue"] = "too_few_users"
        elif evidence and event["spatial_blocks"] < rules.min_blocks:
            event["evidence_issue"] = "too_few_spatial_blocks"
        decision = session.finish(
            evidence,
            spatial_blocks=event.get("spatial_blocks"),
            service_quality=event.get("service_quality"),
            service_bits=event["service_bits"],
            shadow_bits=event["shadow_bits"],
        )
        event.update(
            decision=decision,
            next_active=session.active,
            probe_windows_used=session.spent_probes,
            ticket=asdict(session.pending) if session.pending else None,
        )
        events.append(event)
    # 轨迹结束时可以有已验证、待确认的提案。绝不把这个候选记为已激活。
    return dict(
        events=events,
        private_scores=scores,
        final_active=session.active,
        pending=asdict(session.pending) if session.pending else None,
        profile_versions={k: bank.profiles[k].identity for k in sorted(session.supported)},
        settings=dict(
            seed=seed,
            window_size=window_size,
            fallback=fallback,
            rules=asdict(rules),
            input_noise=input_noise,
            pilot_noise=pilot_noise,
            segments=[asdict(s) for s in segments],
        ),
    )
