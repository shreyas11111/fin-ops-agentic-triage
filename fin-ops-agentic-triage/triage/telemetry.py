"""Structured logging, timing and cost estimation."""
from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass

from . import config

log = logging.getLogger("triage")


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(self.input_tokens + other.input_tokens, self.output_tokens + other.output_tokens)

    @property
    def est_cost_usd(self) -> float:
        return (self.input_tokens / 1000) * config.PRICE_INPUT_PER_1K + (self.output_tokens / 1000) * config.PRICE_OUTPUT_PER_1K


def emit(event: str, **fields) -> None:
    log.info(json.dumps({"event": event, **fields}, default=str))


@contextmanager
def timed(trace: list[dict], step: str):
    start = time.perf_counter()
    entry = {"step": step}
    try:
        yield entry
    finally:
        entry["ms"] = round((time.perf_counter() - start) * 1000, 3)
        trace.append(entry)
