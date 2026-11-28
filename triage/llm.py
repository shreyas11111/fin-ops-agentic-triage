"""LLM providers behind one small interface.

- MockProvider: deterministic, offline. Lets tests, evals and CI run with no
  cloud access. It exercises the harness and the deterministic layers; it does
  not measure model quality.
- StrandsBedrockProvider: two Strands agents (intake and resolution) on Amazon
  Bedrock. Use it for real eval runs and deployment.
"""
from __future__ import annotations

import json
import os
import random
import re
import time
from typing import Any, Callable, Protocol

from . import config, prompts
from .models import Category, Classification, Proposal, Transaction
from .retrieval import Chunk
from .rules import AUTO_ACTION_FOR
from .telemetry import Usage, emit


class LLMProvider(Protocol):
    name: str

    def classify(self, txn: Transaction) -> tuple[dict, Usage]: ...

    def propose(self, txn: Transaction, category: Category, findings: list[str],
                allowed: list[str], chunks: list[Chunk]) -> tuple[dict, Usage]: ...


def parse_json_object(text: str) -> dict:
    """Extract the first JSON object from model text. Raises ValueError if none."""
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in model output")
    return json.loads(cleaned[start:end + 1])


class MockProvider:
    """Deterministic stand-in for the two agents, driven by structured fields.

    Two demo controls, both off by default so tests and evals are unaffected:
    - fault_rate: share of calls that return output failing validation, to show that
      bad model output escalates and that the invalid-output alarm fires;
    - latency_ms: simulated model latency (with jitter), so dashboards look realistic.
    Set them with MOCK_FAULT_RATE and MOCK_LATENCY_MS, or live through the demo API.
    """

    name = "mock"

    def __init__(self, fault_rate: float | None = None, latency_ms: float | None = None, seed: int = 7):
        self.fault_rate = float(os.getenv("MOCK_FAULT_RATE", "0")) if fault_rate is None else fault_rate
        self.latency_ms = float(os.getenv("MOCK_LATENCY_MS", "0")) if latency_ms is None else latency_ms
        self._rng = random.Random(seed)  # seeded, so a demo run is repeatable

    def _simulate(self) -> bool:
        """Sleep for the simulated latency; return True if this call should be a fault."""
        if self.latency_ms > 0:
            time.sleep(self.latency_ms * self._rng.uniform(0.5, 1.5) / 1000)
        return self.fault_rate > 0 and self._rng.random() < self.fault_rate

    def classify(self, txn: Transaction) -> tuple[dict, Usage]:
        if self._simulate():
            return {"category": "NOT_A_CATEGORY", "confidence": 0.99}, Usage()
        if txn.ach_return_code:
            out = (Category.ACH_RETURN, 0.97, "ACH return code present")
        elif txn.instructed_amount is not None and txn.settled_amount is not None and txn.instructed_amount != txn.settled_amount:
            out = (Category.AMOUNT_MISMATCH, 0.95, "instructed and settled amounts differ")
        elif txn.txn_type == "DISBURSEMENT" and txn.related_txn_ids:
            out = (Category.DUPLICATE_DISBURSEMENT, 0.92, "disbursement linked to a possible original")
        elif txn.txn_type == "WITHDRAWAL" and txn.amount >= config.LARGE_WITHDRAWAL_THRESHOLD_USD:
            out = (Category.LARGE_WITHDRAWAL, 0.98, "withdrawal at or above review threshold")
        elif txn.txn_type == "TRANSFER" and txn.payee_name and txn.account_holder_name and \
                txn.payee_name.lower() != txn.account_holder_name.lower():
            out = (Category.NAME_MISMATCH, 0.9, "payee differs from account holder")
        elif "duplicate" in txn.exception_note.lower():
            out = (Category.DUPLICATE_DISBURSEMENT, 0.55, "note mentions a duplicate but fields do not confirm")
        else:
            out = (Category.UNKNOWN, 0.3, "no clear signal")
        cat, conf, why = out
        return {"category": cat.value, "confidence": conf, "rationale": why}, Usage()

    def propose(self, txn, category, findings, allowed, chunks):
        if self._simulate():
            # An invented citation: the most dangerous kind of bad output, and it must escalate.
            return {"action": "SCHEDULE_ACH_RETRY", "rationale": "x", "citations": ["made-up#policy"]}, Usage()
        auto = AUTO_ACTION_FOR.get(category)
        if auto is not None and auto.value in allowed:
            # Only the best-matching section: the second hit is often the one that forbids the
            # action (for example "Outside tolerance"), and citing it would undercut the decision.
            cited = [c.chunk_id for c in chunks[:1]]
            return {"action": auto.value, "rationale": f"Rules permit {auto.value}; policy supports it.",
                    "citations": cited}, Usage()
        # With no category there's no relevant policy, and an escalation needs no citation;
        # citing whatever the generic query retrieved would mislead the analyst.
        cited = [] if category == Category.UNKNOWN else [c.chunk_id for c in chunks[:1]]
        return {"action": "ESCALATE", "rationale": "No permitted automated action; route to an analyst.",
                "citations": cited}, Usage()


class StrandsBedrockProvider:
    """Intake and resolution as two Strands agents on Amazon Bedrock.

    Requires: pip install strands-agents, AWS credentials, and BEDROCK_MODEL_ID set
    to a model you have access to in your region.

    Two kinds of retry live here, and only here, so they are visible and testable:
    - throttling: exponential backoff with full jitter, up to max_attempts calls;
    - invalid output: exactly one repair turn that shows the model its validation error.
    Strands' and botocore's own retries are switched off so attempts never multiply.
    """

    name = "bedrock"

    def __init__(self, model_id: str | None = None, region: str | None = None, *,
                 agent_factory: Callable[..., Any] | None = None,
                 throttle_errors: tuple[type[BaseException], ...] = (),
                 max_attempts: int = 4, base_delay_s: float = 1.0, max_delay_s: float = 20.0,
                 sleep: Callable[[float], None] = time.sleep, rand: Callable[[], float] = random.random):
        self.model_id = model_id or os.getenv("BEDROCK_MODEL_ID")
        if agent_factory is None:
            # Real SDK path. Imported here so the stdlib core never needs strands installed.
            agent_factory, throttle_errors = self._bedrock_factory(self.model_id, region)
        self._agent_factory = agent_factory
        self._throttle_errors = throttle_errors
        self._max_attempts = max_attempts
        self._base_delay_s = base_delay_s
        self._max_delay_s = max_delay_s
        self._sleep = sleep
        self._rand = rand

    @staticmethod
    def _bedrock_factory(model_id: str | None, region: str | None):
        try:
            from botocore.config import Config
            from strands import Agent
            from strands.models import BedrockModel
            from strands.types.exceptions import ModelThrottledException
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError("install strands-agents to use the Bedrock provider") from exc
        if not model_id:
            raise RuntimeError("set BEDROCK_MODEL_ID to a Bedrock model available in your account")
        model = BedrockModel(
            model_id=model_id,
            region_name=region or os.getenv("AWS_REGION", "us-east-1"),
            temperature=0,
            # One botocore attempt per call: our loop owns retries (strands maps the
            # ThrottlingException ClientError to ModelThrottledException for us).
            boto_client_config=Config(retries={"mode": "standard", "total_max_attempts": 1}, read_timeout=120),
        )

        def factory(system_prompt: str, messages: list[dict]):
            # retry_strategy=None disables the SDK's built-in throttle retry (max_attempts=1).
            return Agent(model=model, system_prompt=system_prompt, messages=messages,
                         callback_handler=None, retry_strategy=None)

        return factory, (ModelThrottledException,)

    def _call(self, system: str, history: list[dict], prompt: str) -> tuple[str, Usage]:
        """One model call, retried on throttling only. Each attempt gets a fresh agent,
        so a failed attempt can never leave half a conversation behind."""
        for attempt in range(self._max_attempts):
            agent = self._agent_factory(system_prompt=system, messages=[dict(m) for m in history])
            try:
                result = agent(prompt)
            except self._throttle_errors:
                if attempt == self._max_attempts - 1:
                    raise
                # Full jitter: spreads retries from parallel workers instead of synchronising them.
                cap = min(self._max_delay_s, self._base_delay_s * (2 ** attempt))
                delay = self._rand() * cap
                emit("model_throttled", model_id=self.model_id, attempt=attempt + 1, delay_s=round(delay, 3))
                self._sleep(delay)
                continue
            return str(result), _usage_of(result)
        raise RuntimeError("unreachable")  # pragma: no cover

    def _run(self, system: str, user: str, validate: Callable[[dict], Any]) -> tuple[dict, Usage]:
        text, usage = self._call(system, [], user)
        try:
            raw = parse_json_object(text)
            validate(raw)
            return raw, usage
        except (ValueError, KeyError, TypeError) as exc:  # ValidationError is a ValueError
            error = str(exc)
        emit("model_output_repair", model_id=self.model_id, error=error)
        history = [{"role": "user", "content": [{"text": user}]},
                   {"role": "assistant", "content": [{"text": text}]}]
        repair = (f"Your previous reply failed validation: {error}\n"
                  "Reply again with ONLY the corrected JSON object, nothing else.")
        text, repair_usage = self._call(system, history, repair)
        # No second repair: if this fails too, the step escalates to a human.
        raw = parse_json_object(text)
        validate(raw)
        return raw, usage + repair_usage

    def classify(self, txn):
        return self._run(prompts.INTAKE_SYSTEM, prompts.intake_user(txn.to_dict()), Classification.parse)

    def propose(self, txn, category, findings, allowed, chunks):
        chunk_dicts = [{"chunk_id": c.chunk_id, "header": c.header, "text": c.text} for c in chunks]
        known = {c.chunk_id for c in chunks}
        return self._run(prompts.RESOLUTION_SYSTEM,
                         prompts.resolution_user(txn.to_dict(), category.value, findings, allowed, chunk_dicts),
                         lambda raw: Proposal.parse(raw, known))


def _usage_of(result: Any) -> Usage:
    """Token usage from a strands AgentResult (metrics.accumulated_usage, checked in 1.65)."""
    try:
        acc = result.metrics.accumulated_usage
        return Usage(int(acc.get("inputTokens", 0)), int(acc.get("outputTokens", 0)))
    except (AttributeError, TypeError, ValueError):
        # Missing usage only under-reports cost; it must never fail a triage.
        return Usage()


def make_provider(name: str | None = None, model_id: str | None = None) -> LLMProvider:
    name = (name or os.getenv("LLM_PROVIDER", "mock")).lower()
    if name == "mock":
        return MockProvider()
    if name == "bedrock":
        return StrandsBedrockProvider(model_id=model_id)
    raise ValueError(f"unknown provider: {name}")
