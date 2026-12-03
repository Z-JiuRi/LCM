"""跨任务只读长期记忆快照与离线审计晋升。"""

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..benchmark.artifacts import read_json, write_json
from .storage import canonical_json, canonical_sha256


def memory_date() -> str:
    return datetime.now(timezone.utc).date().isoformat()


@dataclass(frozen=True)
class MemoryScope:
    namespace: str
    frequency_grid_sha256: str
    measurement_protocol_sha256: str
    active_version: str
    admissible_versions: frozenset[str]
    budget_tier: str
    as_of: str | None = None


@dataclass(frozen=True)
class MemoryEntry:
    entry_id: str
    namespace: str
    frequency_grid_sha256: str
    measurement_protocol_sha256: str
    active_version: str
    candidate_version: str | None
    budget_tier: str
    outcome: str
    regions_count: int
    total_blocks: int
    mean_gain_low: float | None
    mean_gain_high: float | None
    source_evidence_ids: tuple[str, ...]
    expires_at: str | None = None
    revoked: bool = False
    source_parcels: tuple[str, ...] = ()

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "namespace": self.namespace,
            "active_version": self.active_version,
            "candidate_version": self.candidate_version,
            "budget_tier": self.budget_tier,
            "outcome": self.outcome,
            "regions_count": self.regions_count,
            "total_blocks": self.total_blocks,
            "mean_gain_low": self.mean_gain_low,
            "mean_gain_high": self.mean_gain_high,
            "source_evidence_ids": list(self.source_evidence_ids),
            "expires_at": self.expires_at,
        }


def make_budget_tier(cap_bits: int, pair_cap_bits: int) -> str:
    return f"cap{int(cap_bits)}_pair{int(pair_cap_bits)}"


def valid_for_use(entry: MemoryEntry, scope: MemoryScope) -> bool:
    """强约束作用域校验：不满足任意维度即不可被在线检索使用。"""
    return (
        entry.namespace == scope.namespace
        and entry.frequency_grid_sha256 == scope.frequency_grid_sha256
        and entry.measurement_protocol_sha256 == scope.measurement_protocol_sha256
        and entry.active_version == scope.active_version
        and (
            entry.candidate_version is None or entry.candidate_version in scope.admissible_versions
        )
        and entry.budget_tier == scope.budget_tier
        and (entry.expires_at is None or entry.expires_at >= (scope.as_of or memory_date()))
        and not entry.revoked
    )


def _stable_sort_key(entry: MemoryEntry) -> tuple:
    outcome_rank = {"confirmed": 0, "rejected": 1, "rolled_back": 2, "inconclusive": 3}.get(
        entry.outcome, 9
    )
    gain = entry.mean_gain_low if entry.mean_gain_low is not None else -1e9
    return (outcome_rank, -entry.regions_count, -entry.total_blocks, -gain, entry.entry_id)


class MemorySnapshot:
    """运行期内冻结只读的跨任务结构化记忆快照。"""

    def __init__(
        self,
        snapshot_id: str,
        namespace: str,
        entries: tuple[MemoryEntry, ...],
        *,
        snapshot_sha256: str | None = None,
    ):
        self.snapshot_id = snapshot_id
        self.namespace = namespace
        self.entries = tuple(sorted(entries, key=_stable_sort_key))
        self.snapshot_sha256 = snapshot_sha256 or canonical_sha256(
            {
                "snapshot_id": snapshot_id,
                "namespace": namespace,
                "entries": [self._entry_full_dict(e) for e in self.entries],
            }
        )

    @staticmethod
    def _entry_full_dict(entry: MemoryEntry) -> dict[str, Any]:
        return {
            "entry_id": entry.entry_id,
            "namespace": entry.namespace,
            "frequency_grid_sha256": entry.frequency_grid_sha256,
            "measurement_protocol_sha256": entry.measurement_protocol_sha256,
            "active_version": entry.active_version,
            "candidate_version": entry.candidate_version,
            "budget_tier": entry.budget_tier,
            "outcome": entry.outcome,
            "regions_count": entry.regions_count,
            "total_blocks": entry.total_blocks,
            "mean_gain_low": entry.mean_gain_low,
            "mean_gain_high": entry.mean_gain_high,
            "source_evidence_ids": list(entry.source_evidence_ids),
            "expires_at": entry.expires_at,
            "revoked": entry.revoked,
            "source_parcels": list(entry.source_parcels),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "snapshot_id": self.snapshot_id,
            "namespace": self.namespace,
            "snapshot_sha256": self.snapshot_sha256,
            "entries": [self._entry_full_dict(e) for e in self.entries],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MemorySnapshot":
        if data.get("schema_version") != 1:
            raise ValueError("unsupported memory snapshot schema_version")
        entries = tuple(
            MemoryEntry(
                entry_id=e["entry_id"],
                namespace=e["namespace"],
                frequency_grid_sha256=e["frequency_grid_sha256"],
                measurement_protocol_sha256=e["measurement_protocol_sha256"],
                active_version=e["active_version"],
                candidate_version=e.get("candidate_version"),
                budget_tier=e["budget_tier"],
                outcome=e["outcome"],
                regions_count=int(e["regions_count"]),
                total_blocks=int(e["total_blocks"]),
                mean_gain_low=e.get("mean_gain_low"),
                mean_gain_high=e.get("mean_gain_high"),
                source_evidence_ids=tuple(e.get("source_evidence_ids", ())),
                expires_at=e.get("expires_at"),
                revoked=bool(e.get("revoked", False)),
                source_parcels=tuple(e.get("source_parcels", ())),
            )
            for e in data.get("entries", [])
        )
        snap = cls(data["snapshot_id"], data["namespace"], entries)
        if data.get("snapshot_sha256") and data["snapshot_sha256"] != snap.snapshot_sha256:
            raise ValueError("memory snapshot digest mismatch")
        return snap

    @classmethod
    def load(cls, path: Path) -> "MemorySnapshot":
        data = read_json(Path(path))
        return cls.from_dict(data)

    def search(
        self,
        scope: MemoryScope,
        *,
        candidate_version: str | None = None,
        outcome: str | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("limit must be between 1 and 20")
        matched = [
            e
            for e in self.entries
            if valid_for_use(e, scope)
            and (candidate_version is None or e.candidate_version == candidate_version)
            and (outcome is None or e.outcome == outcome)
        ]
        matched.sort(key=_stable_sort_key)
        return [e.to_public_dict() for e in matched[:limit]]


def promote_memory(
    audited_rows,
    *,
    namespace: str,
    frequency_grid_sha256: str,
    out_path: Path | None = None,
    min_regions: int = 2,
    min_blocks: int = 8,
    expires_at: str | None = None,
) -> MemorySnapshot:
    """聚合由离线审计器复算并附加真实地块来源的开发集证据。"""
    if min_regions < 1 or min_blocks < 1:
        raise ValueError("min_regions and min_blocks must be positive")

    grouped = {}
    negative_pairs = set()
    for row in audited_rows:
        status = row["final_status"]
        if status == "confirmed" and row["positive_valid"]:
            outcome = "confirmed"
        elif status == "rolled_back":
            outcome = "rolled_back"
        elif row["initial_status"] == "reject":
            outcome = "rejected"
        else:
            continue
        key = (row["measurement_protocol_sha256"], row["active_version"], row["peer_version"],
               row["budget_tier"], outcome)
        if outcome in ("rejected", "rolled_back"):
            negative_pairs.add(key[:-1])
        by_parcel = grouped.setdefault(key, {})
        parcel = row["parcel"]
        previous = by_parcel.get(parcel)
        # 同一地块在多个 case 或重复运行中，只保留一个代表观测。
        rank = (int(row["spatial_blocks"] or 0), row["source_id"])
        if previous is None or rank > (int(previous["spatial_blocks"] or 0), previous["source_id"]):
            by_parcel[parcel] = row

    entries: list[MemoryEntry] = []
    for key, by_parcel in sorted(grouped.items()):
        measurement_protocol_sha256, active_ver, cand_ver, tier, outcome = key
        if outcome == "confirmed" and key[:-1] in negative_pairs:
            continue
        rows = [by_parcel[parcel] for parcel in sorted(by_parcel)]
        regions_count = len(rows)
        total_blocks = sum(int(row["spatial_blocks"] or 0) for row in rows)
        if regions_count < min_regions or total_blocks < min_blocks:
            continue
        lows = [row["gain_low"] for row in rows if row["gain_low"] is not None]
        highs = [row["gain_high"] for row in rows if row["gain_high"] is not None]
        mean_low = sum(lows) / len(lows) if lows else None
        mean_high = sum(highs) / len(highs) if highs else None
        ev_ids = tuple(sorted({row["source_id"] for row in rows}))
        entry_id = hashlib.sha256(
            canonical_json(
                [
                    namespace,
                    frequency_grid_sha256,
                    measurement_protocol_sha256,
                    active_ver,
                    cand_ver,
                    tier,
                    outcome,
                    list(ev_ids),
                ]
            ).encode("utf-8")
        ).hexdigest()[:20]
        entries.append(
            MemoryEntry(
                entry_id=entry_id,
                namespace=namespace,
                frequency_grid_sha256=frequency_grid_sha256,
                measurement_protocol_sha256=measurement_protocol_sha256,
                active_version=active_ver,
                candidate_version=cand_ver,
                budget_tier=tier,
                outcome=outcome,
                regions_count=regions_count,
                total_blocks=total_blocks,
                mean_gain_low=mean_low,
                mean_gain_high=mean_high,
                source_evidence_ids=ev_ids,
                expires_at=expires_at,
                revoked=False,
                source_parcels=tuple(sorted(by_parcel)),
            )
        )

    snap_digest = canonical_sha256(
        {
            "namespace": namespace,
            "entries": [
                MemorySnapshot._entry_full_dict(e) for e in sorted(entries, key=_stable_sort_key)
            ],
        }
    )
    snapshot = MemorySnapshot(
        snapshot_id=f"mem-{snap_digest[:16]}",
        namespace=namespace,
        entries=tuple(entries),
    )
    if out_path is not None:
        write_json(Path(out_path), snapshot.to_dict())
    return snapshot
