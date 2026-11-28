"""Send one SigV4-signed triage request to the deployed AgentCore runtime.

  python scripts/invoke_runtime.py --runtime-arn <RuntimeArn> --role-arn <InvokerRoleArn> --case r01

Both ARNs are stack outputs (docs/RUNBOOK.md). With --role-arn the call is made as the
stack's invoker role, which may call InvokeAgentRuntime on this runtime and nothing else;
without it, your own credentials are used. Request and response shapes are checked
against botocore 1.44.9's model for bedrock-agentcore InvokeAgentRuntime.
"""
from __future__ import annotations

import argparse
import json
import uuid

import boto3

BASE = {"account_id": "ACC-1001", "txn_type": "ACH_DEPOSIT", "amount": 500, "currency": "USD",
        "payee_name": "Jane Doe", "account_holder_name": "Jane Doe", "created_at": "2026-11-02T10:00:00Z"}
CASES = {
    "r01": {**BASE, "txn_id": "SMOKE-R01", "ach_return_code": "R01"},  # expect AUTO_RESOLVE
    "r03": {**BASE, "txn_id": "SMOKE-R03", "ach_return_code": "R03"},  # expect ESCALATE
}


def session_for(role_arn: str | None, region: str) -> boto3.Session:
    if not role_arn:
        return boto3.Session(region_name=region)
    creds = boto3.client("sts", region_name=region).assume_role(
        RoleArn=role_arn, RoleSessionName="triage-smoke")["Credentials"]
    return boto3.Session(aws_access_key_id=creds["AccessKeyId"], aws_secret_access_key=creds["SecretAccessKey"],
                         aws_session_token=creds["SessionToken"], region_name=region)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runtime-arn", required=True)
    ap.add_argument("--role-arn")
    ap.add_argument("--case", choices=sorted(CASES), default="r01")
    ap.add_argument("--region", default="us-east-1")
    args = ap.parse_args()

    client = session_for(args.role_arn, args.region).client("bedrock-agentcore")
    resp = client.invoke_agent_runtime(
        agentRuntimeArn=args.runtime_arn,
        runtimeSessionId=f"smoke-{uuid.uuid4().hex}",  # the API needs 33+ characters
        contentType="application/json",
        accept="application/json",
        payload=json.dumps({"transaction": CASES[args.case]}).encode(),
    )
    body = json.loads(resp["response"].read())
    keep = ("txn_id", "category", "route", "final_action", "executed", "idempotency_key", "decision_reasons", "errors")
    print(json.dumps({k: body.get(k) for k in keep} if "route" in body else body, indent=2))


if __name__ == "__main__":
    main()
