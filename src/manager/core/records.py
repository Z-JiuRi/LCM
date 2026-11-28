"""运行输出的读写工具：配置快照、逐行事件日志、回执、原子写摘要、文件哈希。

公共日志（public/）与私有评分（private/）分目录保存；所有写入都不覆盖已有结果。
"""

import hashlib
import json
import os
import tempfile
from dataclasses import asdict, is_dataclass
from pathlib import Path

import numpy as np

from .types import ManagerError


def json_value(value):
    """把 dataclass、numpy 数组/标量、Path 递归转换成可 JSON 序列化的值。"""
    if is_dataclass(value):
        return json_value(asdict(value))
    if isinstance(value, dict):
        return {str(k): json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(v) for v in value]
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, Path):
        return str(value)
    return value


def create_run_dir(root, name):
    """新建实验目录 <root>/<name>/ 及 public、private、candidates 子目录；已存在则报错。"""
    if not name or Path(name).name != name or name in ('.', '..'):
        raise ManagerError('invalid_input', 'exp_name must be a plain directory name')
    path = Path(root) / name
    if path.exists():
        raise ManagerError('invalid_input', f'Experiment directory already exists: {path}')
    path.mkdir(parents=True)
    (path / 'public').mkdir()
    (path / 'private').mkdir()
    (path / 'candidates').mkdir()
    return path


def write_config(path, resolved, hashes):
    """写配置快照与源码/数据哈希；文件已存在则报错（open 模式 "x"）。"""
    with Path(path).open('x', encoding='utf-8') as f:
        json.dump(
            json_value({**resolved, 'hashes': hashes}),
            f,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )


def append_event(path, event):
    """向 JSONL 日志追加一行并立即 flush。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(json_value(event), ensure_ascii=False, allow_nan=False) + '\n')
        f.flush()


def write_receipt(path, receipt):
    """追加一条资源结算回执（与事件日志同格式）。"""
    append_event(path, receipt)


def save_summary(path, summary):
    # 先序列化再碰磁盘：非法值不会破坏已发布的摘要，也不妨碍之后写失败摘要。
    """原子地写 JSON 摘要：先序列化，再写同目录临时文件，最后 os.replace。

    序列化失败不会碰磁盘；替换失败只清理本次创建的临时文件，不影响旧摘要和别人的文件。
    """
    text = json.dumps(json_value(summary), ensure_ascii=False, indent=2, allow_nan=False)
    path = Path(path).resolve()
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w',
            encoding='utf-8',
            dir=path.parent,
            prefix='.' + path.name + '.',
            suffix='.tmp',
            delete=False,
        ) as f:
            tmp = Path(f.name).resolve()
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        tmp = None
    finally:
        # 只删除本次调用创建的那个临时文件，绝不碰已有的 *.tmp 或别人的暂存文件。
        if tmp is not None:
            if tmp.parent != path.parent or not tmp.name.startswith('.' + path.name + '.'):
                raise ManagerError('io_error', 'Unexpected summary staging path')
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass  # 清理也失败时保留原始的写入/替换错误


def file_hash(path):
    """文件内容的 SHA-256 十六进制串。"""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()
