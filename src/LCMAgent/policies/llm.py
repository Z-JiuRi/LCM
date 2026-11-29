"""在线候选提议。HTTP 客户端只发送公开上下文，记录中不保留响应原文。"""

import hashlib
import json
import math
import socket
import time
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

PROMPT = (
    'Select the next CSI encoder/decoder pair to probe for this region, or hold. '
    'All candidates meet payload budgets. Lower validation NMSE (dB) is better but is only '
    'a prior. Use completed windows, paired gain intervals (new utility relative to old), '
    'payload cost and remaining probe budget. Missing measurements are unknown. A proposal '
    'only requests a probe. Return exactly one JSON object {"candidates": ["name"]}, using '
    'at most the stated limit and only listed names. Return {"candidates": []} to hold.'
)
DEFAULT_ENV = Path(__file__).resolve().parents[1] / '.env'


def canonical(obj):
    return json.dumps(
        obj, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':')
    )


def fingerprint(obj):
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


@dataclass(frozen=True)
class Config:
    endpoint: str
    model: str
    key: str = field(repr=False)
    timeout: float = 60
    temperature: float | None = None
    response_format: str = "json_object"

    @classmethod
    def read(cls, path):
        values = {}
        for number, raw in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            name, sep, value = line.partition('=')
            name, value = name.strip(), value.strip()
            if not sep or not name.isidentifier() or name in values:
                raise ValueError(f'invalid .env assignment on line {number}')
            if value[:1] in ("'", '"'):
                if len(value) < 2 or value[-1] != value[0]:
                    raise ValueError(f'unclosed .env quote on line {number}')
                value = value[1:-1]
            values[name] = value
        if not all(values.get(k) for k in ('base_url', 'api_key', 'model')):
            raise ValueError('.env requires base_url, api_key and model')
        base = values['base_url'].rstrip('/')
        url = urlsplit(base)
        local = url.hostname in ('localhost', '127.0.0.1', '::1')
        if (
            not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
            or (url.scheme != 'https' and not (local and url.scheme == 'http'))
        ):
            raise ValueError('invalid LLM base_url')
        if not url.path.strip('/'):
            base += '/v1'
        if not base.endswith('/chat/completions'):
            base += '/chat/completions'
        try:
            timeout = float(values.get('timeout_seconds', 60))
        except ValueError:
            raise ValueError('invalid timeout_seconds') from None
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('invalid timeout_seconds')
        temperature = None
        if 'temperature' in values:
            try:
                temperature = float(values['temperature'])
            except ValueError:
                raise ValueError('invalid temperature') from None
            if not 0 <= temperature <= 2:
                raise ValueError('temperature must be between 0 and 2')
        response_format = values.get("response_format", "json_object")
        if response_format not in ("json_object", "text", "none"):
            raise ValueError("response_format must be json_object, text or none")
        return cls(base, values['model'], values['api_key'], timeout, temperature, response_format)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def validate_names(obj, request):
    if type(obj) is not dict or 'candidates' not in obj:
        raise ValueError('invalid proposal')
    names = obj['candidates']
    allowed = {c['name'] for c in request['candidates']}
    if (
        type(names) is not list
        or len(names) > request['context']['limit']
        or any(type(name) is not str or name not in allowed for name in names)
        or len(set(names)) != len(names)
    ):
        raise ValueError('invalid proposal')
    return names


def call_model(config, public):
    body = dict(
        model=config.model,
        messages=[
            dict(role='system', content=PROMPT),
            dict(role='user', content=canonical(public)),
        ],
    )
    if config.response_format != 'none':
        body['response_format'] = {'type': config.response_format}
    if config.temperature is not None:
        body['temperature'] = config.temperature
    req = Request(
        config.endpoint,
        data=canonical(body).encode(),
        headers={
            'Authorization': 'Bearer ' + config.key,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        },
    )
    start = time.monotonic()
    outcome = dict(status='policy_error', candidates=[])
    try:
        with build_opener(NoRedirect()).open(req, timeout=config.timeout) as response:
            raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError('response too large')
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError('invalid response')
        usage = result.get('usage')
        if isinstance(usage, dict):
            outcome['usage'] = {
                k: usage[k]
                for k in ('prompt_tokens', 'completion_tokens', 'total_tokens')
                if type(usage.get(k)) is int and usage[k] >= 0
            }
        choice = result['choices'][0]
        if not isinstance(choice, dict) or choice.get('finish_reason') not in (None, 'stop'):
            raise ValueError('incomplete proposal')
        message = choice['message']['content']
        if not isinstance(message, str):
            raise ValueError('invalid message content')
        lines = message.strip().splitlines()
        if (
            len(lines) >= 3
            and lines[0].strip() in ('```json', '```')
            and lines[-1].strip() == '```'
        ):
            message = '\n'.join(lines[1:-1])
        proposal = json.loads(message)
        names = validate_names(proposal, public)
        if set(proposal) - {'candidates', 'rationale'}:
            outcome['extra_reply_fields'] = True
        served = result.get('model')
        if isinstance(served, str) and len(served) <= 200 and config.key not in served:
            outcome['served_model'] = served
        outcome.update(status='ok', candidates=names)
    except HTTPError as exc:
        outcome['http_status'] = exc.code
        if exc.code in (408, 504):
            outcome['status'] = 'policy_timeout'
        exc.close()
    except (TimeoutError, URLError) as exc:
        if isinstance(exc, TimeoutError) or isinstance(
            getattr(exc, 'reason', None), socket.timeout
        ):
            outcome['status'] = 'policy_timeout'
    except (OSError, HTTPException):
        pass
    except (ValueError, KeyError, IndexError, TypeError, UnicodeError, RecursionError):
        outcome['status'] = 'invalid_proposal'
    outcome['latency_ms'] = round((time.monotonic() - start) * 1000)
    return outcome
