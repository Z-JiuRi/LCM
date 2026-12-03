"""跨任务只读长期记忆快照与离线审计晋升。"""

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..benchmark.artifacts import read_json, write_json
from .storage import canonical_json, canonical_sha256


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
        and (entry.expires_at is None or scope.as_of is None or entry.expires_at >= scope.as_of)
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
    db_paths: list[Path],
    *,
    namespace: str,
    frequency_grid_sha256: str,
    measurement_protocol_sha256: str,
    out_path: Path | None = None,
    min_regions: int = 2,
    min_blocks: int = 8,
    allowed_suites: tuple[str, ...] = ("dev", "cli"),
    expires_at: str | None = None,
) -> MemorySnapshot:
    """从已审计且完全结算的开发态 SQLite 状态库离线晋升只读长期记忆快照。"""
    if not db_paths:
        raise ValueError("provide at least one settled state database to promote")
    if min_regions < 1 or min_blocks < 1:
        raise ValueError("min_regions and min_blocks must be positive")

    grouped: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for raw_path in sorted(Path(p) for p in db_paths):
        if not raw_path.exists():
            raise FileNotFoundError(raw_path)
        conn = sqlite3.connect(f"file:{raw_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            meta_row = conn.execute("SELECT value_json FROM meta WHERE key = 'run_meta'").fetchone()
            if meta_row is None:
                raise ValueError(f"missing run_meta in {raw_path}")
            meta = json.loads(meta_row["value_json"])
            suite = meta.get("suite", "cli")
            if suite not in allowed_suites:
                raise ValueError(f"suite '{suite}' is not admitted for memory promotion")
            if meta.get("frequency_grid_sha256") != frequency_grid_sha256:
                raise ValueError(f"frequency grid mismatch in {raw_path}")
            if meta.get("measurement_protocol_sha256") != measurement_protocol_sha256:
                raise ValueError(f"measurement protocol mismatch in {raw_path}")

            win_cnt = int(conn.execute("SELECT COUNT(*) FROM windows").fetchone()[0])
            set_cnt = int(conn.execute("SELECT COUNT(*) FROM settlements").fetchone()[0])
            if win_cnt == 0 or win_cnt != set_cnt:
                raise ValueError(f"unsettled windows present in {raw_path} ({set_cnt}/{win_cnt})")

            win_sched = {
                int(r["window_id"]): json.loads(r["scheduled_json"])
                for r in conn.execute("SELECT window_id, scheduled_json FROM windows").fetchall()
            }
            ev_rows = conn.execute(
                """SELECT window_id, evidence_id, region, purpose, initial_status,
                          final_status, positive_valid, public_json
                   FROM thread_evidence
                   WHERE purpose = 'validate'
                   ORDER BY window_id ASC, evidence_id ASC"""
            ).fetchall()
            source_prefix = str(meta.get("case_id") or raw_path.stem)
            for row in ev_rows:
                pub = json.loads(row["public_json"])
                final_status = str(row["final_status"])
                initial_status = str(row["initial_status"])
                positive_valid = int(row["positive_valid"])
                # 回退或缺 ACK 的提案绝不作为正向结论晋升
                if final_status == "confirmed" and positive_valid == 1:
                    promoted_outcome = "confirmed"
                elif final_status == "rolled_back":
                    promoted_outcome = "rolled_back"
                elif initial_status == "reject":
                    promoted_outcome = "rejected"
                else:
                    continue

                active_ver = pub.get("active_version")
                cand_ver = pub.get("peer_version")
                if not active_ver or not cand_ver:
                    continue
                sched = win_sched.get(int(row["window_id"]), {})
                tier = make_budget_tier(
                    int(sched.get("cap_bits", 0)), int(sched.get("pair_cap_bits", 0))
                )
                key = (active_ver, cand_ver, tier, promoted_outcome)
                bucket = grouped.setdefault(
                    key,
                    {
                        "regions": set(),
                        "blocks": 0,
                        "lows": [],
                        "highs": [],
                        "evidence_ids": [],
                    },
                )
                region_tag = f"{source_prefix}:{row['region']}"
                bucket["regions"].add(region_tag)
                bucket["blocks"] += int(pub.get("spatial_blocks") or 0)
                if pub.get("gain_low") is not None:
                    bucket["lows"].append(float(pub["gain_low"]))
                if pub.get("gain_high") is not None:
                    bucket["highs"].append(float(pub["gain_high"]))
                bucket["evidence_ids"].append(str(row["evidence_id"]))
        finally:
            conn.close()

    entries: list[MemoryEntry] = []
    for (active_ver, cand_ver, tier, outcome), bucket in sorted(grouped.items()):
        regions_count = len(bucket["regions"])
        total_blocks = int(bucket["blocks"])
        if regions_count < min_regions or total_blocks < min_blocks:
            continue
        mean_low = sum(bucket["lows"]) / len(bucket["lows"]) if bucket["lows"] else None
        mean_high = sum(bucket["highs"]) / len(bucket["highs"]) if bucket["highs"] else None
        ev_ids = tuple(sorted(set(bucket["evidence_ids"])))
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
