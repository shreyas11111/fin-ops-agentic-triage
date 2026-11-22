"""The MCP server, called through a real MCP client connected in-process.

Uses the local runner and the mock provider, so it needs the mcp package but not
langgraph or AWS. Skipped cleanly unless mcp 2.x is installed.
"""
import importlib.metadata
import json
import unittest


def _mcp_major() -> int:
    try:
        return int(importlib.metadata.version("mcp").split(".")[0])
    except importlib.metadata.PackageNotFoundError:
        return 0


HAS_MCP = _mcp_major() >= 2  # the server uses MCPServer, which replaced FastMCP in mcp 2.0

TXN = {"txn_id": "T-1", "account_id": "A-1", "txn_type": "ACH_DEPOSIT", "amount": 500, "currency": "USD",
       "payee_name": "Jane Doe", "account_holder_name": "Jane Doe", "created_at": "2026-11-02T10:00:00Z",
       "ach_return_code": "R01"}


@unittest.skipUnless(HAS_MCP, "mcp 2.x not installed")
class McpServerTests(unittest.TestCase):
    def setUp(self):
        from app.mcp_server import build_server
        from triage.pipeline import TriagePipeline
        from triage.runner import make_runner
        self.pipeline = TriagePipeline()
        self.server = build_server(self.pipeline, make_runner(self.pipeline, "local"))

    def call(self, *calls):
        """Run (tool, arguments) calls in one client session; return the results."""
        import anyio
        from mcp import Client

        async def go():
            async with Client(self.server) as client:
                return [await client.call_tool(name, args) for name, args in calls]
        return anyio.run(go)

    @staticmethod
    def body(result):
        return json.loads(result.content[0].text)

    def test_both_tools_are_listed_with_honest_annotations(self):
        import anyio
        from mcp import Client

        async def go():
            async with Client(self.server) as client:
                return {t.name: t for t in (await client.list_tools()).tools}
        tools = anyio.run(go)
        self.assertEqual(set(tools), {"triage_transaction", "list_escalations"})
        self.assertTrue(tools["list_escalations"].annotations.read_only_hint)
        self.assertFalse(tools["triage_transaction"].annotations.read_only_hint)
        self.assertFalse(tools["triage_transaction"].input_schema["properties"]["execute"]["default"])

    def test_default_is_a_recommendation_that_writes_nothing(self):
        (result,) = self.call(("triage_transaction", {"transaction": TXN}))
        body = self.body(result)
        self.assertFalse(result.is_error)
        self.assertEqual((body["mode"], body["route"], body["executed"]), ("recommend", "AUTO_RESOLVE", False))
        self.assertEqual(self.pipeline.deps.store.counts(), {"auto_resolved": 0, "escalated": 0})

    def test_execute_acts_once_even_when_called_twice(self):
        first, second = self.call(("triage_transaction", {"transaction": TXN, "execute": True}),
                                  ("triage_transaction", {"transaction": TXN, "execute": True}))
        self.assertTrue(self.body(first)["executed"])
        self.assertFalse(self.body(second)["executed"])
        self.assertEqual(self.pipeline.deps.store.counts()["auto_resolved"], 1)

    def test_escalations_are_listed(self):
        risky = {**TXN, "txn_id": "T-2", "ach_return_code": "R03"}
        _, listed = self.call(("triage_transaction", {"transaction": risky, "execute": True}),
                              ("list_escalations", {"limit": 5}))
        self.assertEqual([e["txn_id"] for e in self.body(listed)["open"]], ["T-2"])

    def test_invalid_input_is_a_tool_error_not_a_crash(self):
        bad_txn, bad_limit = self.call(("triage_transaction", {"transaction": {**TXN, "amount": "nan"}}),
                                       ("list_escalations", {"limit": 0}))
        self.assertTrue(bad_txn.is_error)
        self.assertIn("finite", bad_txn.content[0].text)
        self.assertTrue(bad_limit.is_error)
        self.assertEqual(self.pipeline.deps.store.counts(), {"auto_resolved": 0, "escalated": 0})


if __name__ == "__main__":
    unittest.main()
