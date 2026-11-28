"""One stack, so one cdk deploy creates everything and one cdk destroy removes it."""
from __future__ import annotations

from aws_cdk import Annotations, CfnOutput, Stack
from constructs import Construct

from .agent_runtime import TriageRuntime
from .network import Network
from .storage import Storage

# Placeholders so `cdk synth` works anywhere. Before deploying, pass AZ names whose IDs
# AgentCore supports in your account (docs/RUNBOOK.md): -c azs=us-east-1x,us-east-1y
DEFAULT_AZS = ["us-east-1a", "us-east-1b"]


class TriageStack(Stack):
    def __init__(self, scope: Construct, cid: str, *, availability_zones: list[str] | None = None,
                 model_id: str | None = None, **kwargs):
        super().__init__(scope, cid, **kwargs)
        if not availability_zones:
            availability_zones = DEFAULT_AZS
            Annotations.of(self).add_warning_v2(
                "triage:default-azs",
                "Using placeholder AZs us-east-1a,b. AgentCore needs subnets in supported AZ IDs; "
                "pass -c azs=... before deploying (see docs/RUNBOOK.md).")

        network = Network(self, "Network", availability_zones=availability_zones, bedrock_endpoint=bool(model_id))
        storage = Storage(self, "Storage")
        runtime = TriageRuntime(self, "Triage", vpc=network.vpc, storage=storage, model_id=model_id)

        CfnOutput(self, "RuntimeArn", value=runtime.runtime.agent_runtime_arn)
        CfnOutput(self, "InvokerRoleArn", value=runtime.invoker.role_arn)
        CfnOutput(self, "SalesforceSecretArn", value=storage.salesforce_secret.secret_arn)
        CfnOutput(self, "ActionsTable", value=storage.actions.table_name)
        CfnOutput(self, "EscalationsTable", value=storage.escalations.table_name)
