"""StrandsBedrockProvider with a fake agent: no test here touches AWS or needs strands installed."""
import unittest

from triage.llm import StrandsBedrockProvider
from triage.models import Action, Category, Route, Transaction
from triage.pipeline import TriagePipeline
from triage.retrieval import Chunk


class Throttled(Exception):
    """Stands in for strands' ModelThrottledException."""


class FakeMetrics:
    def __init__(self, inp, out):
        self.accumulated_usage = {"inputTokens": inp, "outputTokens": out, "totalTokens": inp + out}


class FakeResult:
    def __init__(self, text, inp=100, out=20):
        self.text, self.metrics = text, FakeMetrics(inp, out)

    def __str__(self):  # AgentResult.__str__ returns the concatenated text blocks
        return self.text


class FakeAgentFactory:
    """Replays scripted replies. A reply that is an exception instance is raised instead."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []  # (system_prompt, messages, prompt) per model call

    def __call__(self, system_prompt, messages):
        def agent(prompt):
            self.calls.append((system_prompt, messages, prompt))
            reply = self.replies.pop(0)
            if isinstance(reply, BaseException):
                raise reply
            return reply if isinstance(reply, FakeResult) else FakeResult(reply)
        return agent


def make(factory, **kw):
    sleeps = []
    provider = StrandsBedrockProvider(model_id="fake-model", agent_factory=factory, throttle_errors=(Throttled,),
                                      sleep=sleeps.append, rand=lambda: 1.0, **kw)
    return provider, sleeps


TXN = Transaction.from_dict({"txn_id": "T-1", "account_id": "A-1", "txn_type": "ACH_DEPOSIT", "amount": 500,
                             "currency": "USD", "payee_name": "Jane Doe", "account_holder_name": "Jane Doe",
                             "created_at": "2026-11-02T10:00:00Z", "ach_return_code": "R01"})
CHUNKS = [Chunk("ach_returns#retry", "ACH returns", "Retry", "Retry R01 once.")]
GOOD_CLASSIFY = '{"category": "ACH_RETURN", "confidence": 0.95, "rationale": "R01 present"}'


class ParsingTests(unittest.TestCase):
    def test_valid_output_needs_one_call_and_reports_usage(self):
        f = FakeAgentFactory(FakeResult(GOOD_CLASSIFY, 120, 30))
        raw, usage = make(f)[0].classify(TXN)
        self.assertEqual(raw["category"], "ACH_RETURN")
        self.assertEqual((usage.input_tokens, usage.output_tokens), (120, 30))
        self.assertEqual(len(f.calls), 1)

    def test_fenced_json_with_prose_is_parsed(self):
        f = FakeAgentFactory("Here you go:\n```json\n" + GOOD_CLASSIFY + "\n```")
        self.assertEqual(make(f)[0].classify(TXN)[0]["confidence"], 0.95)

    def test_one_repair_retry_resends_the_validation_error(self):
        f = FakeAgentFactory('{"category": "TOTALLY_FINE", "confidence": 0.9}', GOOD_CLASSIFY)
        raw, usage = make(f)[0].classify(TXN)
        self.assertEqual(raw["category"], "ACH_RETURN")
        _, history, prompt = f.calls[1]
        self.assertIn("TOTALLY_FINE", prompt)  # the model sees exactly what was wrong
        self.assertEqual([m["role"] for m in history], ["user", "assistant"])
        self.assertEqual(usage.input_tokens, 200)  # both calls are paid for, so both are counted

    def test_repair_covers_invented_citations(self):
        bad = '{"action": "SCHEDULE_ACH_RETRY", "rationale": "x", "citations": ["made-up#1"]}'
        good = '{"action": "SCHEDULE_ACH_RETRY", "rationale": "x", "citations": ["ach_returns#retry"]}'
        f = FakeAgentFactory(bad, good)
        raw, _ = make(f)[0].propose(TXN, Category.ACH_RETURN, [], ["SCHEDULE_ACH_RETRY", "ESCALATE"], CHUNKS)
        self.assertEqual(raw["citations"], ["ach_returns#retry"])
        self.assertIn("made-up#1", f.calls[1][2])

    def test_there_is_only_one_repair(self):
        f = FakeAgentFactory("not json", "still not json", GOOD_CLASSIFY)
        with self.assertRaises(ValueError):
            make(f)[0].classify(TXN)
        self.assertEqual(len(f.calls), 2)


class ThrottlingTests(unittest.TestCase):
    def test_backoff_is_exponential_capped_and_jittered(self):
        f = FakeAgentFactory(Throttled(), Throttled(), Throttled(), GOOD_CLASSIFY)
        provider, sleeps = make(f, max_attempts=4, base_delay_s=1.0, max_delay_s=3.0)
        provider.classify(TXN)
        self.assertEqual(sleeps, [1.0, 2.0, 3.0])  # rand()=1.0 gives the cap: 1, 2, then 4 capped to 3

    def test_jitter_scales_the_delay(self):
        f = FakeAgentFactory(Throttled(), GOOD_CLASSIFY)
        sleeps = []
        StrandsBedrockProvider(model_id="m", agent_factory=f, throttle_errors=(Throttled,), sleep=sleeps.append,
                               rand=lambda: 0.25, base_delay_s=2.0).classify(TXN)
        self.assertEqual(sleeps, [0.5])

    def test_gives_up_after_max_attempts(self):
        f = FakeAgentFactory(*[Throttled() for _ in range(3)])
        provider, sleeps = make(f, max_attempts=3)
        with self.assertRaises(Throttled):
            provider.classify(TXN)
        self.assertEqual(len(sleeps), 2)

    def test_other_errors_are_not_retried(self):
        f = FakeAgentFactory(PermissionError("AccessDenied"), GOOD_CLASSIFY)
        provider, sleeps = make(f)
        with self.assertRaises(PermissionError):
            provider.classify(TXN)
        self.assertEqual(sleeps, [])


class PipelineWithFakeBedrockTests(unittest.TestCase):
    def test_exhausted_throttling_escalates_instead_of_crashing(self):
        f = FakeAgentFactory(*[Throttled() for _ in range(8)])
        result = TriagePipeline(provider=make(f, max_attempts=2)[0]).run(TXN)
        self.assertEqual(result.decision.route, Route.ESCALATE)
        self.assertFalse(result.executed)
        self.assertTrue(any(e.startswith("intake") for e in result.errors))
        self.assertTrue(any(e.startswith("resolve") for e in result.errors))

    def test_happy_path_auto_resolves_with_a_real_citation(self):
        p = TriagePipeline(provider=make(FakeAgentFactory())[0])
        chunk_id = p.deps.retriever.retrieve("ach return retry insufficient uncollected funds R01", k=3)[0].chunk_id
        p.deps.provider._agent_factory.replies = [
            GOOD_CLASSIFY,
            '{"action": "SCHEDULE_ACH_RETRY", "rationale": "R01 is retryable once.", "citations": ["%s"]}' % chunk_id,
        ]
        result = p.run(TXN)
        self.assertEqual(result.decision.action, Action.SCHEDULE_ACH_RETRY)
        self.assertTrue(result.executed)
        self.assertEqual(result.input_tokens, 200)


if __name__ == "__main__":
    unittest.main()
