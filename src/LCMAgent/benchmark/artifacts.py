"""文件完整性与输出事务。JSON 中的摘要用于识别实验输入和意外修改。"""

import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path


def digest(value):
    raw = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def file_digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, mode="w", encoding="utf-8", delete=False
    ) as f:
        tmp = Path(f.name)
    try:
        body = {"schema": 1, "sha256": digest(value), "data": value}
        tmp.write_text(
            json.dumps(body, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8"
        )
        os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path):
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if doc.get("schema") != 1 or digest(doc["data"]) != doc.get("sha256"):
        raise ValueError(f"invalid artifact: {path}")
    return doc["data"]


@contextmanager
def output_dir(path):
    path = Path(path)
    if path.exists():
        raise FileExistsError(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        stage = Path(tmp) / "result"
        stage.mkdir()
        yield stage
        stage.rename(path)
