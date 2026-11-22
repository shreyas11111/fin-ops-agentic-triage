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
import re
from typing import Protocol

from . import config, prompts
from .models import Category, Transaction
from .retrieval import Chunk
from .rules import AUTO_ACTION_FOR
from .telemetry import Usage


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
    """Deterministic stand-in for the two agents, driven by structured fields."""

    name = "mock"

    def classify(self, txn: Transaction) -> tuple[dict, Usage]:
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
        auto = AUTO_ACTION_FOR.get(category)
        if auto is not None and auto.value in allowed:
            cited = [c.chunk_id for c in chunks[:2]]
            return {"action": auto.value, "rationale": f"Rules permit {auto.value}; policy supports it.",
                    "citations": cited}, Usage()
        return {"action": "ESCALATE", "rationale": "No permitted automated action; route to an analyst.",
                "citations": [c.chunk_id for c in chunks[:1]]}, Usage()


class StrandsBedrockProvider:
    """Intake and resolution as two Strands agents on Amazon Bedrock.

    Requires: pip install strands-agents, AWS credentials, and BEDROCK_MODEL_ID set
    to a model you have access to in your region.
    """

    name = "bedrock"

    def __init__(self, model_id: str | None = None, region: str | None = None):
        try:
            from strands import Agent
            from strands.models import BedrockModel
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError("install strands-agents to use the Bedrock provider") from exc
        model_id = model_id or os.getenv("BEDROCK_MODEL_ID")
        if not model_id:
            raise RuntimeError("set BEDROCK_MODEL_ID to a Bedrock model available in your account")
        model = BedrockModel(model_id=model_id, region_name=region or os.getenv("AWS_REGION", "us-east-1"),
                             temperature=0)
        self._agent_cls = Agent
        self._model = model

    def _run(self, system: str, user: str) -> tuple[dict, Usage]:
        # A fresh agent per call keeps calls stateless and auditable.
        agent = self._agent_cls(model=self._model, system_prompt=system, callback_handler=None)
        result = agent(user)
        usage = Usage()
        try:  # usage reporting differs across SDK versions; never fail the run on it
            acc = result.metrics.accumulated_usage
            usage = Usage(int(acc.get("inputTokens", 0)), int(acc.get("outputTokens", 0)))
        except Exception:
            pass
        return parse_json_object(str(result)), usage

    def classify(self, txn):
        return self._run(prompts.INTAKE_SYSTEM, prompts.intake_user(txn.to_dict()))

    def propose(self, txn, category, findings, allowed, chunks):
        chunk_dicts = [{"chunk_id": c.chunk_id, "header": c.header, "text": c.text} for c in chunks]
        return self._run(prompts.RESOLUTION_SYSTEM,
                         prompts.resolution_user(txn.to_dict(), category.value, findings, allowed, chunk_dicts))


def make_provider(name: str | None = None) -> LLMProvider:
    name = (name or os.getenv("LLM_PROVIDER", "mock")).lower()
    if name == "mock":
        return MockProvider()
    if name == "bedrock":
        return StrandsBedrockProvider()
    raise ValueError(f"unknown provider: {name}")
