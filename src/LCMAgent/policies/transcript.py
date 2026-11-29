"""将公开请求与已验证的响应按内容匹配，离线回放不加载网络凭据。"""

import json
from dataclasses import asdict

from .base import PolicyUnavailable
from .llm import PROMPT, call_model, canonical, fingerprint, validate_names


class LLMPolicy:
    def __init__(self, stream, bank, scenario, *, config=None):
        self.stream = stream
        self.config = config
        self.entries = {}
        self.calls = []
        self.regions = {}
        signature = dict(
            schema=1,
            scenario=fingerprint(scenario),
            prompt=fingerprint(PROMPT),
            bank=fingerprint({p.name: p.identity for p in bank.profiles.values()}),
        )
        if config is not None:
            self.model = config.model
            self._write(dict(**signature, model=self.model))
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

    def _write(self, value):
        self.stream.write(canonical(value) + '\n')
        self.stream.flush()

    def _region(self, name):
        if name not in self.regions:
            self.regions[name] = f'region-{len(self.regions) + 1}'
        return self.regions[name]

    def shortlist(self, context, candidates):
        ctx = asdict(context)
        ctx['region'] = self._region(context.region)
        for item in ctx['history']:
            item['region'] = self._region(item['region'])
        public = dict(context=ctx, candidates=[asdict(c) for c in candidates])
        key = fingerprint(public)
        if self.config is not None:
            outcome = call_model(self.config, public)
            self._write(dict(key=key, request=public, outcome=outcome))
        else:
            outcome = self.entries.get(key, dict(status='trace_miss', candidates=[]))
        self.calls.append(dict(window=context.window, key=key, status=outcome['status']))
        if outcome['status'] != 'ok':
            raise PolicyUnavailable(outcome['status'])
        try:
            return tuple(validate_names({'candidates': outcome.get('candidates')}, public))
        except ValueError:
            self.calls[-1]['status'] = 'invalid_proposal'
            raise PolicyUnavailable('invalid_proposal') from None
