"""Benchmark 六种在线候选策略、公开上下文与顺序可重放 LLM 录制器。"""

from collections import deque
from dataclasses import dataclass
from threading import Thread

from ..policies.base import Candidate, Observation, PolicyUnavailable
from ..policies.llm import PROMPT, Config, call_model, canonical, fingerprint, validate_names
from ..policies.rule import RulePolicy
from .common import sha256_obj

POLICY_NAMES = ('hold', 'one-eg', 'rule', 'rule-adaptive', 'rule-hold', 'llm-live', 'llm-replay')


@dataclass(frozen=True)
class BenchmarkContext:
    window: int
    region: str
    trigger: str
    active: str
    active_card: Candidate
    cap_bits: int
    pair_cap_bits: int
    limit: int
    remaining_probes: int | None = None
    history: tuple[Observation, ...] = ()
    attempt: int = 1
    attempt_limit: int = 2


def make_candidate_card(profile) -> Candidate:
    return Candidate(
        profile.name,
        profile.config.architecture,
        profile.config.mode,
        profile.config.quant_bits,
        profile.max_bits,
        profile.val_nmse_db,
    )


def card_to_dict(card: Candidate) -> dict:
    return dict(
        name=card.name,
        architecture=card.architecture,
        mode=card.mode,
        quant_bits=card.quant_bits,
        max_bits=card.max_bits,
        val_nmse_db=card.val_nmse_db,
    )


class HoldPolicy:
    def shortlist(
        self, context: BenchmarkContext, candidates: tuple[Candidate, ...]
    ) -> tuple[str, ...]:
        return ()


class OneShotEGPolicy:
    """仅在当前非 EG 且本站尚未发起过验证时，按验证先验买一次可行 EG 验证。"""

    def shortlist(
        self, context: BenchmarkContext, candidates: tuple[Candidate, ...]
    ) -> tuple[str, ...]:
        if context.active_card.mode == 'eg' or context.attempt > 1:
            return ()
        if any(
            obs.region == context.region and obs.purpose == 'validate' for obs in context.history
        ):
            return ()
        eg_cands = [c for c in candidates if c.mode == 'eg']
        if not eg_cands:
            return ()
        best = min(eg_cands, key=lambda c: (c.val_nmse_db, c.max_bits, c.name))
        return (best.name,)


class RuleAdapterPolicy:
    def __init__(self):
        self._inner = RulePolicy()

    def shortlist(
        self, context: BenchmarkContext, candidates: tuple[Candidate, ...]
    ) -> tuple[str, ...]:
        return self._inner.shortlist(context, candidates)


class ThresholdRulePolicy:
    """可主动保持的强逐次规则（主对手）。"""

    def __init__(self, threshold_db: float):
        self.threshold_db = float(threshold_db)

    def shortlist(
        self, context: BenchmarkContext, candidates: tuple[Candidate, ...]
    ) -> tuple[str, ...]:
        if not candidates:
            return ()
        ranked = sorted(candidates, key=lambda c: (c.val_nmse_db, c.max_bits, c.name))
        local_vals = [
            obs
            for obs in context.history
            if obs.region == context.region and obs.purpose == 'validate'
        ]
        if not local_vals and context.attempt == 1:
            best = ranked[0]
            prior_gain_db = context.active_card.val_nmse_db - best.val_nmse_db
            if prior_gain_db <= self.threshold_db:
                return ()
            return (best.name[:],)[: context.limit]
        if not local_vals:
            return ()
        last = local_vals[-1]
        if last.decision == 'reject':
            return ()
        if last.decision == 'inconclusive':
            return (ranked[0].name,)[: context.limit]
        return ()


class BenchmarkLLMPolicy:
    """支持在役卡公开输入、区间掩码消融及重复公开输入顺序重放的 LLM 策略。"""

    def __init__(
        self,
        stream,
        *,
        plan_sha256: str,
        bank_sha256: str,
        mask_intervals: bool = False,
        config: Config | None = None,
        forbidden_tokens: frozenset[str] = frozenset(),
    ):
        self.stream = stream
        self.config = config
        self.mask_intervals = bool(mask_intervals)
        self.forbidden_tokens = forbidden_tokens
        self.calls: list[dict] = []
        self._call_hashes: list[str] = []
        self._replay_queue: deque[dict] = deque()
        self._by_key: dict[str, deque[dict]] = {}
        self.worker: Thread | None = None
        self._closed = False

        signature = dict(
            record_type='header',
            schema=2,
            plan_sha256=plan_sha256,
            bank_sha256=bank_sha256,
            mask_intervals=self.mask_intervals,
            prompt_sha256=fingerprint(PROMPT),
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
            self._load_transcript(signature)

    def _load_transcript(self, expected_sig: dict) -> None:
        import json

        lines = self.stream.read().splitlines()
        if len(lines) < 2:
            raise ValueError('truncated or empty LLM transcript (missing header or trailer)')
        try:
            header = json.loads(lines[0])
        except ValueError as exc:
            raise ValueError(f'corrupted LLM transcript header: {exc}') from exc
        if (
            not isinstance(header, dict)
            or any(header.get(k) != v for k, v in expected_sig.items())
            or not isinstance(header.get('model'), str)
        ):
            raise ValueError('incompatible LLM transcript header for plan/bank/mask settings')
        self.model = header['model']

        try:
            trailer = json.loads(lines[-1])
        except ValueError as exc:
            raise ValueError(f'truncated or corrupted LLM transcript trailer: {exc}') from exc
        if not isinstance(trailer, dict) or trailer.get('record_type') != 'trailer':
            raise ValueError('truncated LLM transcript: missing completion trailer')

        call_hashes: list[str] = []
        for expected_seq, raw in enumerate(lines[1:-1]):
            try:
                rec = json.loads(raw)
            except ValueError as exc:
                raise ValueError(
                    f'corrupted LLM transcript line {expected_seq + 2}: {exc}'
                ) from exc
            if (
                not isinstance(rec, dict)
                or rec.get('record_type') != 'call'
                or rec.get('seq') != expected_seq
                or not isinstance(rec.get('request'), dict)
            ):
                raise ValueError(f'invalid call sequence in LLM transcript at seq={expected_seq}')
            key = fingerprint(rec['request'])
            outcome = rec.get('outcome')
            if (
                rec.get('key') != key
                or not isinstance(outcome, dict)
                or outcome.get('status')
                not in ('ok', 'invalid_proposal', 'policy_timeout', 'policy_error')
            ):
                raise ValueError(f'tampered LLM transcript record at seq={expected_seq}')
            call_hashes.append(sha256_obj(dict(seq=expected_seq, key=key, outcome=outcome)))
            entry = dict(seq=expected_seq, key=key, outcome=outcome)
            self._replay_queue.append(entry)
            self._by_key.setdefault(key, deque()).append(entry)

        if trailer.get('total_calls') != len(call_hashes) or trailer.get(
            'calls_sha256'
        ) != sha256_obj(call_hashes):
            raise ValueError('LLM transcript trailer digest mismatch (truncated or modified calls)')

    def _write(self, obj: dict) -> None:
        self.stream.write(canonical(obj) + '\n')
        self.stream.flush()

    def finalize(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.config is not None:
            self._write(
                dict(
                    record_type='trailer',
                    total_calls=len(self._call_hashes),
                    calls_sha256=sha256_obj(self._call_hashes),
                )
            )
        else:
            if self._replay_queue:
                raise ValueError(
                    f'unused LLM transcript records ({len(self._replay_queue)} unconsumed)'
                )

    def _live_call(self, public: dict) -> dict:
        if self.worker is not None and self.worker.is_alive():
            return dict(status='policy_timeout', candidates=[], latency_ms=0)
        result: dict = {}

        def send():
            try:
                result.update(call_model(self.config, public))
            except Exception:
                result.update(status='policy_error', candidates=[])

        self.worker = Thread(target=send, daemon=True)
        self.worker.start()
        self.worker.join(self.config.timeout)
        if self.worker.is_alive():
            return dict(
                status='policy_timeout',
                candidates=[],
                latency_ms=round(self.config.timeout * 1000),
            )
        return result or dict(status='policy_error', candidates=[])

    def build_public_request(
        self, context: BenchmarkContext, candidates: tuple[Candidate, ...]
    ) -> dict:
        available_attempts = min(
            context.attempt_limit - context.attempt + 1,
            context.attempt_limit
            if context.remaining_probes is None
            else max(0, context.remaining_probes - 1),
        )
        ctx = dict(
            window=context.window,
            region=context.region,
            active=context.active,
            active_card=card_to_dict(context.active_card),
            trigger=context.trigger,
            cap_bits=context.cap_bits,
            pair_cap_bits=context.pair_cap_bits,
            limit=context.limit,
            remaining_paired_windows=context.remaining_probes,
            available_validation_attempts=available_attempts,
            attempt=context.attempt,
            attempt_limit=context.attempt_limit,
            history=[
                dict(
                    window=h.window,
                    region=h.region,
                    active=h.active,
                    peer=h.peer,
                    purpose=h.purpose,
                    decision=h.decision,
                    paired_users=h.users,
                    spatial_blocks=h.spatial_blocks,
                    gain_low=None if self.mask_intervals else h.gain_low,
                    gain_high=None if self.mask_intervals else h.gain_high,
                    service_quality=h.service_quality,
                    service_bits=h.service_bits,
                    shadow_bits=h.shadow_bits,
                )
                for h in context.history
            ],
        )
        public = dict(
            context=ctx,
            candidates=[card_to_dict(c) for c in candidates],
        )
        serialized = canonical(public)
        for secret in self.forbidden_tokens:
            if secret and secret in serialized:
                raise RuntimeError(
                    f'privacy violation: private token {secret!r} leaked to LLM input'
                )
        return public

    def shortlist(
        self, context: BenchmarkContext, candidates: tuple[Candidate, ...]
    ) -> tuple[str, ...]:
        public = self.build_public_request(context, candidates)
        key = fingerprint(public)
        seq = len(self.calls)
        if self.config is not None:
            outcome = self._live_call(public)
            self._call_hashes.append(sha256_obj(dict(seq=seq, key=key, outcome=outcome)))
            self._write(dict(record_type='call', seq=seq, key=key, request=public, outcome=outcome))
        else:
            if not self._replay_queue:
                outcome = dict(status='trace_miss', candidates=[])
            else:
                expected_entry = self._replay_queue[0]
                if expected_entry['key'] == key:
                    self._replay_queue.popleft()
                    self._by_key[key].popleft()
                    outcome = expected_entry['outcome']
                elif self._by_key.get(key):
                    # 顺序错位不静默吞掉，记作 trace_miss 以保证顺序重放严格一致
                    outcome = dict(status='trace_miss', candidates=[])
                else:
                    outcome = dict(status='trace_miss', candidates=[])

        call_log = dict(
            seq=seq,
            window=context.window,
            region=context.region,
            attempt=context.attempt,
            active=context.active,
            key=key,
            raw_status=outcome['status'],
            status=outcome['status'],
            latency_ms=outcome.get('latency_ms'),
            usage=outcome.get('usage'),
            proposed=[],
        )
        if outcome.get('extra_reply_fields') is True:
            call_log['extra_reply_fields'] = True
        self.calls.append(call_log)

        if outcome['status'] != 'ok':
            raise PolicyUnavailable(outcome['status'])
        try:
            names = tuple(validate_names({'candidates': outcome.get('candidates')}, public))
            call_log['proposed'] = list(names)
            if not names:
                call_log['status'] = 'policy_hold'
            return names
        except ValueError:
            call_log['status'] = 'invalid_proposal'
            raise PolicyUnavailable('invalid_proposal') from None
