"""静态地块窗口回放。只有模拟环境可读原 CSI，策略只收到带模型身份的效用证据。"""

import json
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from itertools import islice
from pathlib import Path

import numpy as np
import torch

from src.UniversalNet.dataloader.manifest import _frequency_grid, _open_csi

from ..agent.contracts import MeasuredWindow, ScheduledWindow, WindowKey, WindowPlan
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

    def export_replay_state(self) -> bytes:
        """导出供断点续跑恢复的延迟报告元数据（无需序列化张量）。"""
        if self.last_packet is None:
            return b""
        old_tag, _, n = self.last_packet
        return json.dumps(
            {"tag": asdict(old_tag), "n": int(n)}, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")

    def restore_replay_state(self, checkpoint: bytes | None) -> None:
        """按上一已提交窗口的 checkpoint 恢复延迟报告检查状态。"""
        if not checkpoint:
            self.last_packet = None
            return
        data = json.loads(checkpoint.decode("utf-8"))
        self.last_packet = (ReportTag(**data["tag"]), None, int(data["n"]))

    def measure(
        self,
        window,
        clean,
        rows,
        delays,
        positions,
        rules,
        delayed=False,
        *,
        monitor_requested: bool | None = None,
    ):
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
        monitor = (
            rules.quality_floor is not None
            if monitor_requested is None
            else bool(monitor_requested)
        )
        if monitor:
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
            costs["monitor_pilot_symbols"] = len(rows) * len(tones) * 4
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


@dataclass(frozen=True)
class WindowInputAdapter:
    """将 CLI 分片或 Benchmark 冻结 Data 适配为 Agent 驱动的 PrivateInput 契约。"""

    parcel: str
    delayed: bool
    cap_bits: int
    pair_cap_bits: int
    rows: np.ndarray | None = None
    clean: np.ndarray | None = None
    delays: np.ndarray | None = None
    positions: np.ndarray | None = None
    data: object | None = None
    local_rows: tuple[int, ...] = ()

    def _load(self):
        if self.data is not None:
            return self.data.get(self.parcel, list(self.local_rows))
        if self.clean is None or self.rows is None or self.delays is None or self.positions is None:
            raise ValueError("incomplete window input adapter")
        return self.clean, self.rows, self.delays, self.positions

    def ue_indices(self) -> list[int]:
        _, ids, _, _ = self._load()
        return ids.tolist()

    def measure(self, radio: ReplayRadio, plan: WindowPlan, rules: Rules) -> MeasuredWindow:
        clean, ids, delays, pos = self._load()
        window = plan.window
        physical = replace(window, region=self.parcel)
        evidence, costs, ratio = radio.measure(
            physical,
            clean,
            ids,
            delays,
            pos,
            rules,
            self.delayed,
            monitor_requested=plan.monitor_requested,
        )
        if costs["max_service_bits"] > self.cap_bits or costs["max_pair_bits"] > self.pair_cap_bits:
            raise RuntimeError("actual feedback exceeds admitted budget")
        if evidence is not None:
            evidence = replace(evidence, window=window)
        monitor_quality = costs.get("service_quality")
        spatial_blocks = costs.get("spatial_blocks")
        normalized_costs = {
            "stale_reports_dropped": int(costs["stale_reports_dropped"]),
            "service_bits": int(costs["service_bits"]),
            "shadow_bits": int(costs["shadow_bits"]),
            "pilot_symbols": int(costs["pilot_symbols"]),
            "monitor_pilot_symbols": int(costs.get("monitor_pilot_symbols", 0)),
            "max_service_bits": int(costs["max_service_bits"]),
            "max_pair_bits": int(costs["max_pair_bits"]),
        }
        return MeasuredWindow(
            pair=evidence,
            users=len(ids),
            spatial_blocks=None if spatial_blocks is None else int(spatial_blocks),
            monitor_quality=None if monitor_quality is None else float(monitor_quality),
            costs=normalized_costs,
            radio_checkpoint=radio.export_replay_state(),
            nmse_linear=ratio,
        )

    def no_service_observation(self, plan: WindowPlan, radio: ReplayRadio) -> MeasuredWindow:
        return MeasuredWindow(
            pair=None,
            users=0,
            spatial_blocks=None,
            monitor_quality=None,
            costs={
                "stale_reports_dropped": 0,
                "service_bits": 0,
                "shadow_bits": 0,
                "pilot_symbols": 0,
                "monitor_pilot_symbols": 0,
                "max_service_bits": 0,
                "max_pair_bits": 0,
            },
            radio_checkpoint=radio.export_replay_state(),
            nmse_linear=None,
        )


def scenario_windows(
    scenario: dict,
    base: Path,
    bank,
    *,
    session_id: str = "cli-session",
    thread_id: str = "cli-thread",
    deadline_ms: int = 60000,
):
    """复用 _samples 生成 CLI Agent 回放所需的冻结 (ScheduledWindow, WindowInputAdapter) 序列。"""
    window_size = scenario.get("window_size", 16)
    seed = scenario.get("seed", 42)
    input_noise = scenario.get("input_noise", 0.01)
    pilot_noise = scenario.get("pilot_noise", 0.1)
    raw_segments = scenario.get("segments")
    if type(window_size) is not int or window_size <= 0 or not raw_segments:
        raise ValueError("provide a positive window_size and at least one segment")
    if (
        type(seed) is not int
        or not np.isfinite([input_noise, pilot_noise]).all()
        or (input_noise < 0 or pilot_noise <= 0)
    ):
        raise ValueError("invalid seed or noise variance")
    fallback = scenario["fallback"]
    card = bank.profiles[fallback]
    if (card.config.nt, card.config.nc) != (NT, NC):
        raise ValueError("pilot simulator expects 32 antennas and 64 subcarriers")
    segments = [Segment(**s) for s in raw_segments]
    region_keys = {}
    for idx, (segment, region, rows, clean, delays, positions) in enumerate(
        _samples(segments, base, window_size, seed, card), 1
    ):
        region_key = region_keys.setdefault(region, f"region-{idx}")
        key = WindowKey(session_id=session_id, window_id=idx)
        scheduled = ScheduledWindow(
            key=key,
            thread_id=thread_id,
            open_event_id=f"{session_id}:open:{idx}",
            settlement_id=f"{session_id}:settle:{idx}",
            region_key=region_key,
            cap_bits=segment.cap_bits,
            pair_cap_bits=segment.pair_cap_bits,
            drop_ack=not segment.ack,
            link_bad=segment.link_bad,
            delayed=segment.deliver_delayed_report,
            allow_probe=True,
            allow_monitor=True,
            row_count=len(rows),
            deadline_ms=deadline_ms,
        )
        private_input = WindowInputAdapter(
            parcel=region,
            delayed=segment.deliver_delayed_report,
            cap_bits=segment.cap_bits,
            pair_cap_bits=segment.pair_cap_bits,
            rows=rows,
            clean=clean,
            delays=delays,
            positions=positions,
        )
        yield scheduled, private_input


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
