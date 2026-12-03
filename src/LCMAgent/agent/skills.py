"""任务规程（Skill）发现、哈希锁定与有界加载。"""

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contracts import ToolArgumentError

DEFAULT_SKILLS_ROOT = Path(__file__).resolve().parents[1] / "skills"


def estimate_text_tokens_v1(text: str) -> int:
    """确定性纯 Python token 估算（est_v1），与平台和外部分词器无关。"""
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii = len(text) - ascii_chars
    return math.ceil(ascii_chars / 4) + math.ceil(non_ascii * 1.5)


def _parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("skill file must start with YAML frontmatter '---'")
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end = idx
            break
    if end is None:
        raise ValueError("unclosed YAML frontmatter in skill file")
    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    for line in lines[1:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key is not None:
            meta[current_list_key].append(stripped[2:].strip().strip("'\""))
            continue
        current_list_key = None
        key, sep, value = stripped.partition(":")
        if not sep:
            raise ValueError(f"invalid frontmatter line: {line}")
        key, value = key.strip(), value.strip()
        if not value:
            meta[key] = []
            current_list_key = key
        else:
            meta[key] = value.strip("'\"")
    body = "\n".join(lines[end + 1 :]).strip()
    return meta, body


@dataclass(frozen=True)
class SkillRecord:
    name: str
    version: str
    description: str
    stop_conditions: tuple[str, ...]
    source: Path | bytes
    sha256: str


class SkillManifest:
    """固定版本的规程索引；加载时复核文件 SHA-256 并强制限制正文 token 上限。"""

    def __init__(self, records: tuple[SkillRecord, ...]):
        by_name: dict[str, SkillRecord] = {}
        for rec in records:
            if rec.name in by_name:
                raise ValueError(f"duplicate skill name: {rec.name}")
            by_name[rec.name] = rec
        self._records = by_name

    @classmethod
    def discover(cls, root: Path | None = None) -> "SkillManifest":
        base = DEFAULT_SKILLS_ROOT if root is None else Path(root)
        if not base.exists():
            return cls(())
        return cls._from_sources(sorted(base.glob("*/SKILL.md")))

    @classmethod
    def from_frozen(cls, documents: list[str]) -> "SkillManifest":
        return cls._from_sources(raw.encode("utf-8") for raw in documents)

    @classmethod
    def _from_sources(cls, sources) -> "SkillManifest":
        records = []
        for source in sources:
            raw_bytes = source if isinstance(source, bytes) else source.read_bytes()
            digest = hashlib.sha256(raw_bytes).hexdigest()
            meta, _ = _parse_frontmatter(raw_bytes.decode("utf-8"))
            name = str(meta.get("name") or "").strip()
            description = str(meta.get("description") or "").strip()
            version = str(meta.get("version") or "1.0").strip()
            raw_stops = meta.get("stop_conditions", [])
            if isinstance(raw_stops, str):
                stops = (raw_stops,)
            elif isinstance(raw_stops, list):
                stops = tuple(str(x) for x in raw_stops)
            else:
                stops = ()
            if not name or not description:
                raise ValueError("skill frontmatter requires name and description")
            records.append(
                SkillRecord(
                    name=name,
                    version=version,
                    description=description,
                    stop_conditions=stops,
                    source=source if isinstance(source, bytes) else source.resolve(),
                    sha256=digest,
                )
            )
        return cls(tuple(records))

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._records))

    def index_summaries(self) -> list[dict[str, Any]]:
        return [
            {
                "name": r.name,
                "version": r.version,
                "description": r.description,
                "sha256": r.sha256[:16],
            }
            for r in (self._records[k] for k in sorted(self._records))
        ]

    def manifest_digest(self) -> str:
        payload = "|".join(
            f"{r.name}:{r.version}:{r.sha256}"
            for r in (self._records[k] for k in sorted(self._records))
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def freeze(self) -> list[str]:
        return [self._verified_bytes(self._records[name]).decode("utf-8") for name in self.names()]

    @staticmethod
    def _verified_bytes(record: SkillRecord) -> bytes:
        source = record.source
        raw_bytes = source if isinstance(source, bytes) else source.read_bytes()
        if hashlib.sha256(raw_bytes).hexdigest() != record.sha256:
            raise ValueError(f"skill content hash mismatch for {record.name}")
        return raw_bytes

    def load(self, name: str, *, max_tokens: int = 800) -> dict[str, Any]:
        record = self._records.get(name)
        if record is None:
            raise ToolArgumentError(f"unknown skill: {name}")
        raw_bytes = self._verified_bytes(record)
        _, body = _parse_frontmatter(raw_bytes.decode("utf-8"))
        tokens = estimate_text_tokens_v1(body)
        if tokens > max_tokens:
            raise ValueError(f"skill {name} exceeds max_tokens ({tokens} > {max_tokens})")
        return {
            "name": record.name,
            "version": record.version,
            "sha256": record.sha256,
            "description": record.description,
            "stop_conditions": list(record.stop_conditions),
            "body": body,
            "tokens": tokens,
        }
