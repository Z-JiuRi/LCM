"""LLM 候选策略：只看公开上下文与可行候选，返回结构化候选名；门控仍由 Session 执行。

三种来源共用同一请求构造，请求键因此在在线与回放之间一致：
- LivePolicy：调用 OpenAI 兼容的 ``/chat/completions``（只用标准库），可同时录制；
- ReplayPolicy：只读录制文件，未命中时视为策略不可用，不访问网络。

端点配置来自模块目录下的 ``.env``（小写键 ``base_url``、``api_key``、``model``）。
密钥只用于请求头，不写入录制、日志、异常或回放结果。
"""

import hashlib
import json
import math
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path

from .base import PolicyUnavailable

PROMPT_VERSION = "lcm-candidate-v1"
DEFAULT_ENV = Path(__file__).resolve().parents[1] / ".env"
_ENV_KEYS = ("base_url", "api_key", "model")

SYSTEM_PROMPT = """You select which CSI feedback codec pair a base station should validate next.
Each candidate is a jointly trained encoder/decoder pair. A separate executor runs a paired,
noisy pilot test of the candidate against the active pair, activates it only after a confirmed
gain, and rolls back failures; you cannot activate, skip validation, or exceed budgets.
Use the public history: decisions, utility-gain intervals (relative change of a pilot rate proxy)
and user counts of earlier paired windows. Validation-set NMSE is a prior measured on different
locations. Reply with one JSON object only:
{"candidates": [<at most `limit` names copied exactly from `candidates`>], "rationale": "<short>"}
Return an empty list to keep the active pair."""


def load_env(path=DEFAULT_ENV):
    """读取 key=value 行（忽略空行和 # 注释）；缺键时只报键名，不回显任何值。"""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read LLM settings file {path}") from exc
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key in _ENV_KEYS:
            values[key] = value
    missing = [key for key in _ENV_KEYS if not values.get(key)]
    if missing:
        raise ValueError(f"{path} lacks {', '.join(missing)}")
    return values


def _number(value):
    return value if value is None or math.isfinite(value) else None


class _Prompter:
    """把公开上下文转成请求；区域名按首次出现顺序匿名化，避免地块编号泄露划分信息。"""

    def __init__(self):
        self.regions = {}

    def _region(self, name):
        return self.regions.setdefault(name, f"R{len(self.regions) + 1}")

    def request(self, model, context, candidates):
        payload = dict(
            window=context.window,
            region=self._region(context.region),
            trigger=context.trigger,
            attempt=context.attempt,
            limit=context.limit,
            active=context.active,
            cap_bits=context.cap_bits,
            pair_cap_bits=context.pair_cap_bits,
            candidates=[
                dict(name=c.name, architecture=c.architecture, mode=c.mode,
                     quant_bits=c.quant_bits, max_bits=c.max_bits,
                     val_nmse_db=round(c.val_nmse_db, 4))
                for c in candidates
            ],
            history=[
                dict(window=o.window, region=self._region(o.region), purpose=o.purpose,
                     active=o.active, peer=o.peer, decision=o.decision, users=o.users,
                     gain_low=_number(o.low), gain_high=_number(o.high))
                for o in context.history
            ],
        )
        messages = [
            dict(role="system", content=SYSTEM_PROMPT),
            dict(role="user", content=json.dumps(payload, sort_keys=True, ensure_ascii=False)),
        ]
        return dict(model=model, messages=messages, temperature=0)


def request_key(request):
    blob = json.dumps([PROMPT_VERSION, request], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def parse_reply(text):
    """解析模型回复；不是 {"candidates": [str...]} 形式时视为策略不可用。"""
    start, end = text.find("{"), text.rfind("}")
    try:
        if start < 0 or end < start:
            raise ValueError("no JSON object")
        reply = json.loads(text[start:end + 1])
    except ValueError:
        raise PolicyUnavailable("malformed_response") from None
    names = reply.get("candidates") if isinstance(reply, dict) else None
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise PolicyUnavailable("malformed_response")
    rationale = reply.get("rationale")
    return tuple(names), rationale if isinstance(rationale, str) else ""


class _Recorder:
    def __init__(self, path):
        self.file = None if path is None else open(path, "x", encoding="utf-8")

    def write(self, record):
        if self.file is not None:
            self.file.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            self.file.flush()

    def close(self):
        if self.file is not None:
            self.file.close()


class LivePolicy:
    """在线调用；record 为新文件路径时逐条写入请求与结果（含失败）。"""

    def __init__(self, settings, *, timeout=30.0, record=None):
        if not (isinstance(timeout, (int, float)) and math.isfinite(timeout) and timeout > 0):
            raise ValueError("timeout must be positive")
        self._url = settings["base_url"].rstrip("/") + "/chat/completions"
        self._key = settings["api_key"]
        self.model = settings["model"]
        self.timeout = float(timeout)
        self._prompter = _Prompter()
        self._recorder = _Recorder(record)
        self.calls = []

    def describe(self):
        return dict(name="llm-live", model=self.model, prompt_version=PROMPT_VERSION,
                    timeout_s=self.timeout, calls=len(self.calls),
                    failures=sum(1 for c in self.calls if c != "ok"))

    def _post(self, request):
        data = json.dumps(request).encode()
        http = urllib.request.Request(self._url, data=data, method="POST", headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + self._key})
        try:
            with urllib.request.urlopen(http, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except (TimeoutError, socket.timeout):
            raise PolicyUnavailable("timeout") from None
        except urllib.error.HTTPError as exc:
            raise PolicyUnavailable(f"http_{exc.code}") from None
        except urllib.error.URLError as exc:
            timed_out = isinstance(exc.reason, (TimeoutError, socket.timeout))
            raise PolicyUnavailable("timeout" if timed_out else "unreachable") from None
        except (ValueError, OSError):
            raise PolicyUnavailable("malformed_response") from None
        try:
            return body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise PolicyUnavailable("malformed_response") from None

    def shortlist(self, context, candidates):
        request = self._prompter.request(self.model, context, candidates)
        started = time.monotonic()
        record = dict(key=request_key(request), request=request)
        try:
            names, rationale = parse_reply(self._post(request))
        except PolicyUnavailable as exc:
            record.update(error=exc.reason, latency_s=round(time.monotonic() - started, 3))
            self._recorder.write(record)
            self.calls.append(exc.reason)
            raise
        record.update(candidates=list(names), rationale=rationale,
                      latency_s=round(time.monotonic() - started, 3))
        self._recorder.write(record)
        self.calls.append("ok")
        return names

    def close(self):
        self._recorder.close()


class ReplayPolicy:
    """按请求键重放录制结果；同一键出现多次时按录制顺序依次取用。模型名取自录制本身。"""

    def __init__(self, path):
        self.path = Path(path)
        self._prompter = _Prompter()
        self._records = {}
        models = set()
        with open(self.path, encoding="utf-8") as f:
            for number, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    key = record["key"]
                    if request_key(record["request"]) != key:
                        raise ValueError("key does not match request")
                except (ValueError, KeyError, TypeError) as exc:
                    raise ValueError(f"{self.path}:{number}: invalid record ({exc})") from None
                self._records.setdefault(key, []).append(record)
                models.add(record["request"].get("model"))
        if len(models) != 1:
            raise ValueError(f"{self.path}: recording must contain one model, found {len(models)}")
        self.model = models.pop()
        self.misses = 0

    def describe(self):
        digest = hashlib.sha256(self.path.read_bytes()).hexdigest()
        return dict(name="llm-replay", model=self.model, prompt_version=PROMPT_VERSION,
                    record_sha256=digest, cache_misses=self.misses)

    def shortlist(self, context, candidates):
        request = self._prompter.request(self.model, context, candidates)
        queue = self._records.get(request_key(request))
        if not queue:
            self.misses += 1
            raise PolicyUnavailable("cache_miss")
        record = queue.pop(0)
        if "error" in record:
            raise PolicyUnavailable(record["error"])
        return tuple(record["candidates"])

    def close(self):
        pass
