"""CDK entry point (cdk.json runs `python -m infra.app` from the repo root).

Context:
  -c azs=us-east-1x,us-east-1y   AZ names that map to AgentCore-supported AZ IDs (required to deploy)
  -c model_id=<Bedrock model or inference-profile ID>   omit to run the mock provider
"""
from __future__ import annotations

import os

import aws_cdk as cdk
from cdk_nag import AwsSolutionsChecks

from .stack import TriageStack


def build(app: cdk.App) -> TriageStack:
    azs = app.node.try_get_context("azs")
    stack = TriageStack(
        app, "FinOpsTriage",
        availability_zones=[a.strip() for a in azs.split(",")] if azs else None,
        model_id=app.node.try_get_context("model_id") or None,
        # us-east-1 is where AgentCore's VPC support was checked (docs/DECISIONS.md).
        env=cdk.Environment(account=os.getenv("CDK_DEFAULT_ACCOUNT"), region="us-east-1"),
    )
    cdk.Tags.of(stack).add("project", "fin-ops-agentic-triage")  # find everything that bills
    # cdk-nag 3 runs as a CDK policy-validation plugin: any finding that isn't
    # acknowledged with a reason fails synth (checked against cdk-nag 3.1.0's README).
    # Acknowledgements live next to the resources they cover, each with a reason.
    cdk.Validations.of(app).add_plugins(AwsSolutionsChecks(app))
    return stack


if __name__ == "__main__":
    app = cdk.App()
    build(app)
    app.synth()
