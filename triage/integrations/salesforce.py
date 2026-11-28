"""The one module that writes to Salesforce (hard rule 6): escalations become Cases.

Behaviour checked against Salesforce's docs on 2026-11-28 (see docs/DECISIONS.md):
- Auth: OAuth 2.0 client credentials. POST {My Domain}/services/oauth2/token with
  grant_type=client_credentials, client_id, client_secret. login.salesforce.com is not
  supported for this flow. The response has access_token and instance_url, and no
  refresh token and no expires_in, so the token is cached until a call returns 401.
- Write: upsert by external ID, PATCH /services/data/vXX.X/sobjects/Case/Triage_Txn_Id__c/{id}.
  201 + {"created": true} creates; 200 + {"created": false} updates (API 46.0+); 300 means
  the external ID matches several records. Upserting by an external ID is what makes a
  retried sync safe: the same escalation always lands on the same Case.
- Errors: a JSON array of {message, errorCode, fields}; 401 is an expired or invalid
  token; 503 is unavailable; API limits come back as 403 REQUEST_LIMIT_EXCEEDED.

HTTP goes through an injectable transport (stdlib urllib by default), so tests and the
local demo can point it at the mock org in app/mock_salesforce.py without changing a line here.
"""
from __future__ import annotations

import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable

from ..telemetry import emit

API_VERSION = "v68.0"  # the version used throughout the REST API guide when checked
EXTERNAL_ID_FIELD = "Triage_Txn_Id__c"
RETRYABLE = {500, 502, 503, 504, 429}  # transient; 4xx other than 401 is a bug or a permission, not luck

# (status, body); exceptions only for network failures.
Transport = Callable[[str, str, dict, "bytes | None", float], "tuple[int, bytes]"]


class SalesforceError(Exception):
    def __init__(self, message: str, status: int = 0, error_code: str = "", retryable: bool = False):
        super().__init__(message)
        self.status, self.error_code, self.retryable = status, error_code, retryable


@dataclass(frozen=True)
class UpsertResult:
    case_id: str | None
    created: bool


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:  # a 4xx/5xx is an answer, not a network failure
        return exc.code, exc.read()


def _error(status: int, body: bytes) -> tuple[str, str]:
    """(errorCode, message) from Salesforce's error array, tolerating anything else."""
    try:
        data = json.loads(body or b"null")
        first = data[0] if isinstance(data, list) and data else data
        if isinstance(first, dict):
            return (str(first.get("errorCode") or first.get("error") or ""),
                    str(first.get("message") or first.get("error_description") or ""))
    except ValueError:
        pass
    return "", body[:200].decode("utf-8", "replace")


class SalesforceClient:
    def __init__(self, my_domain_url: str, client_id: str, client_secret: str, *, api_version: str = API_VERSION,
                 transport: Transport = urllib_transport, timeout_s: float = 10.0, max_attempts: int = 4,
                 base_delay_s: float = 0.5, max_delay_s: float = 8.0,
                 sleep: Callable[[float], None] = time.sleep, rand: Callable[[], float] = random.random):
        self.my_domain_url = my_domain_url.rstrip("/")
        self._client_id, self._client_secret = client_id, client_secret
        self.api_version = api_version
        self._transport, self._timeout = transport, timeout_s
        self._max_attempts, self._base, self._cap = max_attempts, base_delay_s, max_delay_s
        self._sleep, self._rand = sleep, rand
        self._token: str | None = None
        self._instance_url: str | None = None

    @classmethod
    def from_env(cls, **kwargs) -> "SalesforceClient":
        missing = [v for v in ("SF_MY_DOMAIN_URL", "SF_CLIENT_ID", "SF_CLIENT_SECRET") if not os.getenv(v)]
        if missing:
            # Credentials come from the environment (or Secrets Manager in AWS), never from code.
            raise RuntimeError(f"Salesforce sync needs {', '.join(missing)}")
        return cls(os.environ["SF_MY_DOMAIN_URL"], os.environ["SF_CLIENT_ID"], os.environ["SF_CLIENT_SECRET"], **kwargs)

    # --- auth ------------------------------------------------------------------------------

    def _authenticate(self) -> None:
        form = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": self._client_id,
                                       "client_secret": self._client_secret}).encode()
        status, body = self._transport("POST", f"{self.my_domain_url}/services/oauth2/token",
                                       {"Content-Type": "application/x-www-form-urlencoded"}, form, self._timeout)
        if status != 200:
            code, message = _error(status, body)
            # Bad credentials won't fix themselves; a 5xx from the token endpoint might.
            raise SalesforceError(f"token request failed: {code} {message}".strip(), status, code,
                                  retryable=status in RETRYABLE)
        data = json.loads(body)
        self._token, self._instance_url = data["access_token"], data["instance_url"].rstrip("/")
        emit("salesforce_token_issued", instance_url=self._instance_url)

    # --- requests --------------------------------------------------------------------------

    def _request(self, method: str, path: str, payload: dict | None = None) -> tuple[int, bytes]:
        body = json.dumps(payload).encode() if payload is not None else None
        refreshed = False
        attempt = 0
        while True:
            try:
                if self._token is None:
                    self._authenticate()
                status, out = self._transport(
                    method, f"{self._instance_url}{path}",
                    {"Authorization": f"Bearer {self._token}", "Content-Type": "application/json",
                     "Accept": "application/json"}, body, self._timeout)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                status, out, network_error = 0, b"", exc
            except SalesforceError as exc:
                if not exc.retryable:
                    raise
                status, out, network_error = exc.status, b"", exc
            else:
                network_error = None

            if status == 401 and not refreshed:
                # The token expired or was revoked. Get a new one once; a second 401 means
                # the credentials or the integration user are wrong, and retrying won't help.
                self._token, refreshed = None, True
                emit("salesforce_token_refresh")
                continue
            if network_error is None and status not in RETRYABLE:
                return status, out
            attempt += 1
            if attempt >= self._max_attempts:
                code, message = _error(status, out) if out else ("", str(network_error or ""))
                raise SalesforceError(f"gave up after {attempt} attempts: {status} {code} {message}".strip(),
                                      status, code, retryable=True)
            delay = self._rand() * min(self._cap, self._base * 2 ** (attempt - 1))  # full jitter, as in llm.py
            emit("salesforce_retry", status=status, attempt=attempt, delay_s=round(delay, 3))
            self._sleep(delay)

    def _case_path(self, txn_id: str) -> str:
        return (f"/services/data/{self.api_version}/sobjects/Case/{EXTERNAL_ID_FIELD}/"
                f"{urllib.parse.quote(txn_id, safe='')}")

    def upsert_case(self, txn_id: str, fields: dict) -> UpsertResult:
        status, body = self._request("PATCH", self._case_path(txn_id), fields)
        if status in (200, 201):
            data = json.loads(body or b"{}")
            return UpsertResult(data.get("id"), bool(data.get("created", status == 201)))
        if status == 204:  # API 45.0 and earlier: updated, no body
            return UpsertResult(None, False)
        code, message = _error(status, body)
        if status == 300:
            raise SalesforceError(f"several Cases share {EXTERNAL_ID_FIELD}={txn_id}; fix the data, then requeue",
                                  status, "MULTIPLE_CHOICES")
        raise SalesforceError(f"upsert failed: {status} {code} {message}".strip(), status, code)

    def get_case(self, txn_id: str) -> dict | None:
        """Read a Case by external ID (GET on the same resource). Read-only."""
        status, body = self._request("GET", self._case_path(txn_id))
        if status == 200:
            return json.loads(body)
        if status == 404:
            return None
        code, message = _error(status, body)
        raise SalesforceError(f"read failed: {status} {code} {message}".strip(), status, code)


# --- what an escalation looks like as a Case ----------------------------------------------

HIGH_PRIORITY = {"NAME_MISMATCH", "LARGE_WITHDRAWAL"}


def case_fields(case: dict) -> dict:
    """Map an outbox row to Case fields. Status is deliberately not sent: an upsert would
    reset an analyst's "Working" back to "New" every time the sync re-ran."""
    txn = case.get("transaction", {})
    findings = case.get("findings", [])
    red_flag = any(f.startswith("red flag") for f in findings)
    description = "\n".join([
        f"{txn.get('txn_type', '?')} of ${float(txn.get('amount', 0)):,.2f} on account {txn.get('account_id', '?')}",
        f"Payee: {txn.get('payee_name', '')} | Account holder: {txn.get('account_holder_name', '')}",
        f"Created: {txn.get('created_at', '')}",
        "", "Rule findings:", *[f"- {f}" for f in findings],
    ])
    return {
        "Subject": f"Triage escalation: {case['category']} on {case['txn_id']}"[:255],
        "Description": description[:32000],
        "Priority": "High" if case["category"] in HIGH_PRIORITY or red_flag else "Medium",
        "Triage_Category__c": case["category"],
        "Triage_Reasons__c": "\n".join(case.get("reasons", []))[:32000],
        "Triage_Findings__c": "\n".join(findings)[:32000],
        "Agent_Rationale__c": str(case.get("agent_rationale", ""))[:32000],
        "Policy_Citations__c": "\n".join(case.get("citations", []))[:32000],
    }


def sync_outbox(store, client: SalesforceClient, limit: int = 50, max_attempts: int = 5) -> dict:
    """Push PENDING escalations to Salesforce. Safe to run concurrently or repeatedly:
    the upsert key is the transaction ID, so a duplicate run updates, never duplicates."""
    stats = {"synced": 0, "created": 0, "updated": 0, "failed": 0, "dead_lettered": 0}
    for row in store.pending_outbox(limit):
        txn_id = row["txn_id"]
        try:
            result = client.upsert_case(txn_id, case_fields(row["case"]))
        except SalesforceError as exc:
            status = store.mark_failed(txn_id, str(exc), max_attempts if exc.retryable else 1)
            stats["failed"] += 1
            stats["dead_lettered"] += status == "FAILED"
            emit("salesforce_sync_failed", txn_id=txn_id, error=str(exc), outbox_status=status)
            continue
        store.mark_synced(txn_id, result.case_id)
        stats["synced"] += 1
        stats["created" if result.created else "updated"] += 1
        emit("salesforce_case_synced", txn_id=txn_id, case_id=result.case_id, created=result.created)
    return stats
