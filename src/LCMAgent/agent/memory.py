"""版本化规程和只读长期经验。独立题不共享可写证据。"""

from pathlib import Path

from ..benchmark.artifacts import digest, read_json


SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"


def skills():
    output = {}
    for path in sorted(SKILLS_DIR.glob("*/SKILL.md")):
        raw = path.read_text(encoding="utf-8")
        if not raw.startswith("---\n"):
            raise ValueError("无效 Skill 元数据")
        meta, body = raw[4:].split("\n---\n", 1)
        data = dict(line.split(": ", 1) for line in meta.splitlines())
        if data["name"] != path.parent.name or len(raw.encode()) > 8192:
            raise ValueError("Skill 名称不匹配或超出长度")
        output[data["name"]] = dict(description=data["description"], body=body, digest=digest(raw))
    return output


def snapshot(path):
    entries = read_json(path) if path else {"schema": 1, "entries": []}
    if (
        not isinstance(entries, dict) or entries.get("schema") != 1
        or not isinstance(entries.get("entries"), list)
    ):
        raise ValueError("不支持的长期记忆快照")
    required = {"scope", "budget", "active_version", "candidate_version",
                "status", "regions", "parcels"}
    for row in entries["entries"]:
        if (
            not isinstance(row, dict) or set(row) != required
            or not isinstance(row["budget"], list) or len(row["budget"]) != 2
            or any(type(value) is not int or value < 0 for value in row["budget"])
            or not isinstance(row["parcels"], list)
            or any(not isinstance(value, str) or not value.startswith("parcel-")
                   for value in row["parcels"])
            or type(row["regions"]) is not int
            or row["regions"] < 2 or row["regions"] != len(set(row["parcels"]))
            or row["status"] not in ("confirm", "rollback")
            or any(not isinstance(row[key], str) or not row[key]
                   for key in ("scope", "active_version", "candidate_version"))
        ):
            raise ValueError("无效的长期记忆条目")
    return entries


def search_memory(memory, scope, costs, active, candidates, status=None):
    matched = [
        row for row in memory["entries"]
        if row["scope"] == scope and row["budget"] == costs
        and row["active_version"] == active and row["candidate_version"] in candidates
        and (status is None or row["status"] == status)
    ]
    ranked = sorted(matched, key=lambda row: (-row["regions"], row["candidate_version"]))[:5]
    # 物理地块标识仅供来源隔离，比对模型不读取。
    return [{key: val for key, val in row.items() if key != "parcels"} for row in ranked]
