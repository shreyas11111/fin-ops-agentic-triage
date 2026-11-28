"""A local stand-in for the slice of the Salesforce REST API the integration uses.

  uvicorn app.mock_salesforce:build_app --factory --port 8001     # then open http://localhost:8001

Not Salesforce: a demo and test double that answers like Salesforce does for these calls
(shapes checked against Salesforce's docs, see docs/DECISIONS.md):
  POST  /services/oauth2/token                                   client credentials
  PATCH /services/data/vXX.X/sobjects/Case/Triage_Txn_Id__c/{id} upsert: 201 created / 200 updated
  GET   /services/data/vXX.X/sobjects/Case/Triage_Txn_Id__c/{id} read by external ID
Errors use Salesforce's [{message, errorCode}] array. Unknown fields are rejected like a
real org rejects them, so a typo in the field mapping fails here, not in front of a client.

MockSalesforceOrg is stdlib-only and its handle() has the same signature as the client's
transport, so tests plug it in directly. build_app() wraps it in FastAPI for the browser:
a Case console, an analyst assistant panel, and controls to inject failures.
"""
# No `from __future__ import annotations` here: FastAPI resolves the request models defined
# inside build_app() from their annotations, which would otherwise be unresolvable strings.
import json
import os
import re
import secrets
import threading
import urllib.parse
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

CASE_FIELDS = {
    "Subject", "Description", "Priority", "Status", "Origin",
    "Triage_Txn_Id__c", "Triage_Category__c", "Triage_Reasons__c", "Triage_Findings__c",
    "Agent_Rationale__c", "Policy_Citations__c",
}
CASE_PATH = re.compile(r"^/services/data/(v\d+\.\d+)/sobjects/Case/Triage_Txn_Id__c/([^/]+)$")


def _err(status: int, code: str, message: str) -> tuple[int, bytes]:
    return status, json.dumps([{"message": message, "errorCode": code}]).encode()


class MockSalesforceOrg:
    def __init__(self, client_id: str, client_secret: str):
        self._client_id, self._client_secret = client_id, client_secret
        self._lock = threading.Lock()
        self.cases: dict[str, dict] = {}   # by Triage_Txn_Id__c
        self._tokens: set[str] = set()
        self._fail_queue: list[int] = []
        self.stats: Counter = Counter()
        self._seq = 0

    # --- demo controls ---------------------------------------------------------------------

    def fail_next(self, n: int, status: int = 503) -> None:
        """The next n API calls (not token requests) fail with `status`."""
        with self._lock:
            self._fail_queue.extend([status] * n)

    def expire_tokens(self) -> None:
        with self._lock:
            self._tokens.clear()

    def set_status(self, txn_id: str, status: str) -> dict | None:
        """What an analyst does in the Case UI. Used to show a re-sync doesn't undo it."""
        with self._lock:
            case = self.cases.get(txn_id)
            if case:
                case["Status"], case["LastModifiedDate"] = status, _now()
            return case

    # --- the API -----------------------------------------------------------------------------

    def handle(self, method: str, url: str, headers: dict, body: bytes | None, timeout: float = 0.0) -> tuple[int, bytes]:
        parsed = urllib.parse.urlsplit(url)
        headers = {k.lower(): v for k, v in headers.items()}
        with self._lock:
            if parsed.path == "/services/oauth2/token" and method == "POST":
                return self._token(parsed, body or b"")
            if headers.get("authorization", "").removeprefix("Bearer ") not in self._tokens:
                self.stats["401"] += 1
                return _err(401, "INVALID_SESSION_ID", "Session expired or invalid")
            if self._fail_queue:
                status = self._fail_queue.pop(0)
                self.stats[str(status)] += 1
                return _err(status, "SERVER_UNAVAILABLE", "Injected failure (mock org)")
            match = CASE_PATH.match(parsed.path)
            if not match:
                return _err(404, "NOT_FOUND", "The requested resource does not exist")
            version, txn_id = match.group(1), urllib.parse.unquote(match.group(2))
            if method == "PATCH":
                return self._upsert(version, txn_id, body or b"{}")
            if method == "GET":
                case = self.cases.get(txn_id)
                if case is None:
                    return _err(404, "NOT_FOUND", "The requested resource does not exist")
                return 200, json.dumps(case).encode()
            return _err(405, "METHOD_NOT_ALLOWED", f"HTTP Method '{method}' not allowed")

    def _token(self, parsed, body: bytes) -> tuple[int, bytes]:
        form = {k: v[0] for k, v in urllib.parse.parse_qs(body.decode()).items()}
        if form.get("grant_type") != "client_credentials":
            return 400, json.dumps({"error": "unsupported_grant_type", "error_description": "grant type not supported"}).encode()
        if (form.get("client_id"), form.get("client_secret")) != (self._client_id, self._client_secret):
            return 400, json.dumps({"error": "invalid_client", "error_description": "invalid client credentials"}).encode()
        token = secrets.token_urlsafe(24)
        self._tokens.add(token)
        self.stats["tokens"] += 1
        return 200, json.dumps({
            "access_token": token, "instance_url": f"{parsed.scheme}://{parsed.netloc}",
            "id": f"{parsed.scheme}://{parsed.netloc}/id/00D000000000001/005000000000001",
            "token_type": "Bearer", "scope": "api", "issued_at": str(int(datetime.now().timestamp() * 1000)),
            "signature": "bW9jaw==",
        }).encode()

    def _upsert(self, version: str, txn_id: str, body: bytes) -> tuple[int, bytes]:
        try:
            fields = json.loads(body)
        except ValueError:
            return _err(400, "JSON_PARSER_ERROR", "Unexpected character in JSON body")
        unknown = sorted(set(fields) - CASE_FIELDS)
        if unknown:
            return _err(400, "INVALID_FIELD", f"No such column '{unknown[0]}' on sobject of type Case")
        existing = self.cases.get(txn_id)
        if existing:
            existing.update(fields, LastModifiedDate=_now())
            self.stats["updated"] += 1
            return 200, json.dumps({"id": existing["Id"], "success": True, "errors": [], "created": False}).encode()
        self._seq += 1
        case_id = f"500{self._seq:012d}AAA"  # 18 characters, Case key prefix 500, like a real ID
        self.cases[txn_id] = {
            "attributes": {"type": "Case", "url": f"/services/data/{version}/sobjects/Case/{case_id}"},
            "Id": case_id, "CaseNumber": f"{self._seq:08d}", "Status": "New",  # the org's default
            "Triage_Txn_Id__c": txn_id, "CreatedDate": _now(), "LastModifiedDate": _now(), **fields,
        }
        self.stats["created"] += 1
        return 201, json.dumps({"id": case_id, "success": True, "errors": [], "created": True}).encode()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_app(org: MockSalesforceOrg | None = None):
    from fastapi import FastAPI, HTTPException, Request, Response
    from fastapi.responses import HTMLResponse
    from pydantic import BaseModel, Field

    from triage.assistant import answer

    org = org or MockSalesforceOrg(os.getenv("SF_CLIENT_ID", "demo-client-id"),
                                   os.getenv("SF_CLIENT_SECRET", "demo-client-secret"))
    app = FastAPI(title="Mock Salesforce org (demo only)")
    app.state.org = org
    page = Path(__file__).resolve().parent / "static" / "cases.html"

    class Failures(BaseModel):
        count: int = Field(ge=1, le=20)
        status: int = Field(default=503, ge=400, le=599)

    class StatusChange(BaseModel):
        status: str = Field(pattern="^(New|Working|Escalated|Closed)$")

    class Question(BaseModel):
        question: str = Field(min_length=1, max_length=500)

    @app.api_route("/services/{path:path}", methods=["GET", "POST", "PATCH"])
    async def salesforce_api(request: Request, path: str):
        status, body = org.handle(request.method, str(request.url), dict(request.headers), await request.body())
        return Response(body, status_code=status, media_type="application/json")

    @app.get("/", response_class=HTMLResponse)
    def console():
        return page.read_text(encoding="utf-8")

    @app.get("/mock/cases")
    def cases():
        rows = sorted(org.cases.values(), key=lambda c: c["CreatedDate"], reverse=True)
        return {"cases": rows, "stats": dict(org.stats)}

    @app.post("/mock/fail")
    def fail(f: Failures):
        org.fail_next(f.count, f.status)
        return {"queued_failures": f.count, "status": f.status}

    @app.post("/mock/expire-tokens")
    def expire():
        org.expire_tokens()
        return {"tokens": "expired"}

    @app.post("/mock/cases/{txn_id}/status")
    def set_status(txn_id: str, change: StatusChange):
        case = org.set_status(txn_id, change.status)
        if case is None:
            raise HTTPException(status_code=404, detail="no such Case")
        return case

    @app.post("/mock/cases/{txn_id}/ask")
    def ask(txn_id: str, q: Question):
        # The assistant reads the Case fields only, exactly as an Agentforce action would.
        case = org.cases.get(txn_id)
        if case is None:
            raise HTTPException(status_code=404, detail="no such Case")
        return answer(q.question, dict(case))

    return app
