"""将公开请求与已验证的响应按内容匹配，离线回放不加载网络凭据。"""

import json
from threading import Thread

from .base import PolicyUnavailable
from .llm import PROMPT, call_model, canonical, fingerprint, validate_names


class LLMPolicy:
    def __init__(self, stream, bank, scenario, *, config=None):
        self.stream = stream
        self.config = config
        self.entries = {}
        self.calls = []
        self.worker = None
        self.regions = {}
        signature = dict(
            schema=1,
            scenario=fingerprint(scenario),
            prompt=fingerprint(PROMPT),
            bank=fingerprint({p.name: p.identity for p in bank.profiles.values()}),
        )
        if config is not None:
            self.model = config.model
            self._write(
                dict(
                    **signature,
                    model=self.model,
                    temperature=config.temperature,
                    timeout_seconds=config.timeout,
                    response_format=config.response_format,
                )
            )
        else:
            header = json.loads(stream.readline())
            if (
                not isinstance(header, dict)
                or any(header.get(k) != v for k, v in signature.items())
                or not isinstance(header.get('model'), str)
            ):
                raise ValueError('incompatible LLM transcript header')
            self.model = header['model']
            for line in stream:
                record = json.loads(line)
                if not isinstance(record, dict) or not isinstance(record.get('request'), dict):
                    raise ValueError('invalid LLM transcript record')
                key = fingerprint(record['request'])
                outcome = record.get('outcome')
                if (
                    record.get('key') != key
                    or key in self.entries
                    or not isinstance(outcome, dict)
                    or outcome.get('status')
                    not in ('ok', 'invalid_proposal', 'policy_timeout', 'policy_error')
                ):
                    raise ValueError('invalid or duplicate LLM transcript record')
                self.entries[key] = outcome

    def _live_call(self, public):
        # socket timeout 只约束单次 I/O。单独限制决策等待时间，迟到回复没有会话写权限。
        # 前一次请求未退出时不再派发，避免网络阻塞时不断累积线程和请求。
        if self.worker is not None and self.worker.is_alive():
            return dict(status='policy_timeout', candidates=[], latency_ms=0)
        result = {}

        def send():
            try:
                result.update(call_model(self.config, public))
            except Exception:
                # 防止第三方端点或传输异常的详细文本进入日志。
                result.update(status="policy_error", candidates=[])

        self.worker = Thread(target=send, daemon=True)
        self.worker.start()
        self.worker.join(self.config.timeout)
        if self.worker.is_alive():
            return dict(
                status='policy_timeout', candidates=[], latency_ms=round(self.config.timeout * 1000)
            )
        return result or dict(status='policy_error', candidates=[])

    def _write(self, value):
        self.stream.write(canonical(value) + '\n')
        self.stream.flush()

    def _region(self, name):
        if name not in self.regions:
            self.regions[name] = f'region-{len(self.regions) + 1}'
        return self.regions[name]

    def shortlist(self, context, candidates):
        # 单独列出允许发送的字段，将来扩展会话结构也不会自动扩大外发范围。
        ctx = dict(
            window=context.window,
            region=self._region(context.region),
            active=context.active,
            trigger=context.trigger,
            cap_bits=context.cap_bits,
            pair_cap_bits=context.pair_cap_bits,
            limit=context.limit,
            remaining_paired_windows=context.remaining_probes,
            available_validation_attempts=min(
                context.attempt_limit - context.attempt + 1,
                context.attempt_limit
                if context.remaining_probes is None
                else max(0, context.remaining_probes - 1),
            ),
            attempt=context.attempt,
            attempt_limit=context.attempt_limit,
            history=[
                dict(
                    window=h.window,
                    region=self._region(h.region),
                    active=h.active,
                    peer=h.peer,
                    purpose=h.purpose,
                    decision=h.decision,
                    paired_users=h.users,
                    spatial_blocks=h.spatial_blocks,
                    gain_low=h.gain_low,
                    gain_high=h.gain_high,
                    service_quality=h.service_quality,
                    service_bits=h.service_bits,
                    shadow_bits=h.shadow_bits,
                )
                for h in context.history
            ],
        )
        public = dict(
            context=ctx,
            candidates=[
                dict(
                    name=c.name,
                    architecture=c.architecture,
                    mode=c.mode,
                    quant_bits=c.quant_bits,
                    max_bits=c.max_bits,
                    val_nmse_db=c.val_nmse_db,
                )
                for c in candidates
            ],
        )
        key = fingerprint(public)
        if self.config is not None:
            outcome = self._live_call(public)
            self._write(dict(key=key, request=public, outcome=outcome))
        else:
            outcome = self.entries.get(key, dict(status='trace_miss', candidates=[]))
        self.calls.append(dict(window=context.window, key=key, status=outcome['status']))
        if outcome.get('extra_reply_fields') is True:
            self.calls[-1]['extra_reply_fields'] = True
        if outcome['status'] != 'ok':
            raise PolicyUnavailable(outcome['status'])
        try:
            names = tuple(validate_names({'candidates': outcome.get('candidates')}, public))
            if not names:
                self.calls[-1]['status'] = 'policy_hold'
            return names
        except ValueError:
            self.calls[-1]['status'] = 'invalid_proposal'
            raise PolicyUnavailable('invalid_proposal') from None
