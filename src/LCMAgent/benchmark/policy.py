"""各策略共用同一份公开输入；录制按调用次序消费，包括相同指纹的多次调用。"""

from dataclasses import asdict, replace

from ..agent.model import NativeClient
from ..agent.trace import TraceModel
from ..policies.base import PolicyUnavailable
from ..policies.llm import PROMPT, Config, validate_names
from ..policies.rule import RulePolicy
from ..policies.rule_agent import RuleSensingModelAdapter, RuleThresholds
from ..policies.transcript import LLMPolicy
from .artifacts import digest, read_json

LEGACY_POLICIES = ("hold", "one-eg", "rule", "rule-adaptive", "rule-hold", "llm-live", "llm-replay")
AGENT_POLICIES = ("rule-agent", "llm-agent-live", "llm-agent-replay")
POLICIES = LEGACY_POLICIES + AGENT_POLICIES


def is_agent_policy(kind: str) -> bool:
    return kind in AGENT_POLICIES


def make_agent_decider(
    kind: str,
    case_id: str,
    *,
    endpoint=None,
    trace_reader=None,
    thresholds: RuleThresholds | None = None,
    client_factory=None,
):
    if kind == "rule-agent":
        return RuleSensingModelAdapter(thresholds or RuleThresholds())
    if kind == "llm-agent-replay":
        if trace_reader is None:
            raise ValueError("llm-agent-replay requires a per-case TraceReader")
        return TraceModel(trace_reader)
    if kind == "llm-agent-live":
        if client_factory is not None:
            return client_factory(case_id)
        if endpoint is None:
            raise ValueError("llm-agent-live requires endpoint configuration")
        return NativeClient(endpoint, case_id=case_id)
    raise ValueError(f"unknown Agent policy: {kind}")


def model_card(profile):
    return dict(
        name=profile.name,
        architecture=profile.config.architecture,
        mode=profile.config.mode,
        quant_bits=profile.config.quant_bits,
        max_bits=profile.max_bits,
        val_nmse_db=profile.val_nmse_db,
    )


def public_request(context, candidates, profiles):
    ctx = asdict(context)
    ctx["history"] = [asdict(h) for h in context.history]
    ctx["active_card"] = model_card(profiles[context.active])
    return dict(context=ctx, candidates=[asdict(c) for c in candidates])


class Tape(LLMPolicy):
    """复用原 LLM 的有界等待和 HTTP 校验，仅更换 benchmark 的公开请求和录制结构。"""

    def __init__(self, config, signature, stored=None):
        self.config = config
        self.worker = None
        self.signature = signature
        self.index = 0
        self.records = []
        if stored is None:
            self.model = config.model
            self.settings = dict(
                temperature=config.temperature,
                timeout_seconds=config.timeout,
                response_format=config.response_format,
            )
        else:
            if stored["signature"] != signature:
                raise ValueError("incompatible benchmark transcript")
            self.model = stored["model"]
            self.settings = stored["settings"]
            self.records = stored["records"]

    def choose(self, payload):
        if self.config is not None:
            outcome = self._live_call(payload)
            self.records.append(dict(request=payload, outcome=outcome))
        else:
            if self.index >= len(self.records) or self.records[self.index]["request"] != payload:
                raise ValueError("transcript request differs from frozen public input")
            outcome = self.records[self.index]["outcome"]
        self.index += 1
        if outcome["status"] != "ok":
            raise PolicyUnavailable(outcome["status"])
        try:
            return tuple(validate_names(outcome, payload))
        except ValueError as exc:
            raise PolicyUnavailable("invalid_proposal") from exc

    def complete(self):
        if self.index != len(self.records):
            raise ValueError("unused transcript calls")
        return dict(
            signature=self.signature, model=self.model, settings=self.settings, records=self.records
        )


class Policy:
    def __init__(self, kind, profiles, threshold, mask, tape):
        self.kind = kind
        self.profiles = profiles
        self.threshold = threshold
        self.mask = mask
        self.tape = tape
        self.calls = []

    def shortlist(self, context, candidates):
        if self.mask:
            context = replace(
                context,
                history=tuple(replace(h, gain_low=None, gain_high=None) for h in context.history),
            )
        public = public_request(context, candidates, self.profiles)
        ctx = public["context"]
        active = ctx["active_card"]
        log = dict(
            window=context.window,
            request=digest(public),
            attempt=context.attempt,
            region=context.region,
            prior_observations=ctx["history"],
            active_card=active,
            admissible=[c.name for c in candidates],
            status="ok",
            candidates=[],
        )
        self.calls.append(log)
        if self.tape:
            try:
                result = self.tape.choose(public)
            except PolicyUnavailable as exc:
                log["status"] = exc.reason
                log.update(self._account())
                raise
            log.update(self._account())
        else:
            result = self._deterministic(context, candidates, active)
        log.update(candidates=list(result), status="propose" if result else "hold")
        return result

    def _account(self):
        outcome = self.tape.records[self.tape.index - 1]["outcome"]
        return {k: outcome[k] for k in ("latency_ms", "usage", "served_model") if k in outcome}

    def _deterministic(self, ctx, candidates, active):
        if self.kind == "hold":
            return ()
        if self.kind in ("rule", "rule-adaptive"):
            return RulePolicy().shortlist(ctx, candidates)
        ranked = sorted(candidates, key=lambda c: (c.val_nmse_db, c.max_bits, c.name))
        if self.kind == "one-eg":
            if ctx.attempt > 1 or active["mode"] == "eg":
                return ()
            return tuple(c.name for c in ranked if c.mode == "eg")[:1]
        if ctx.attempt == 1 and active["val_nmse_db"] - ranked[0].val_nmse_db <= self.threshold:
            return ()
        if ctx.attempt > 1:
            latest = next(
                (
                    h
                    for h in reversed(ctx.history)
                    if h.region == ctx.region and h.purpose == "validate"
                ),
                None,
            )
            if latest is None or latest.decision != "inconclusive":
                return ()
        return (ranked[0].name,)


def make_tape(kind, plan_id, versions, mask, path, env, *, development=False):
    if kind not in ("llm-live", "llm-replay"):
        return None
    signature = digest(dict(plan=plan_id, versions=versions, mask=mask, prompt=PROMPT))
    if kind == "llm-replay":
        return Tape(None, signature, read_json(path))
    cfg = Config.read(env)
    return Tape(cfg if development else replace(cfg, timeout=60), signature)
