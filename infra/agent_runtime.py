"""The triage service on AgentCore Runtime, in the isolated subnets, IAM-only.

Least privilege, in code a reviewer can read line by line:
- each table gets only the DynamoDB actions the store actually calls;
- Bedrock is granted only when a model is configured, and only for that model;
- callers need bedrock-agentcore:InvokeAgentRuntime on this runtime, nothing broader.
"""
from __future__ import annotations

from pathlib import Path

from aws_cdk import Acknowledgment, Stack, Validations
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_iam as iam
from constructs import Construct

from .network import WORKLOAD
from .storage import Storage

REPO_ROOT = str(Path(__file__).resolve().parent.parent)  # build context; .dockerignore trims it
GEO_PREFIXES = ("us.", "eu.", "apac.", "global.")  # cross-region inference profile IDs


def bedrock_resources(stack: Stack, model_id: str) -> list[str]:
    """ARNs a role needs to invoke model_id.

    A cross-region inference profile (for example us.anthropic...) is invoked through the
    profile ARN, and Bedrock then checks the underlying model in whichever region serves
    the call, so both ARNs are needed. A plain model ID needs only its own ARN.
    """
    if model_id.startswith(GEO_PREFIXES):
        base = model_id.split(".", 1)[1]
        return [f"arn:aws:bedrock:{stack.region}:{stack.account}:inference-profile/{model_id}",
                f"arn:aws:bedrock:*::foundation-model/{base}"]
    return [f"arn:aws:bedrock:{stack.region}::foundation-model/{model_id}"]


class TriageRuntime(Construct):
    def __init__(self, scope: Construct, cid: str, *, vpc: ec2.IVpc, storage: Storage, model_id: str | None):
        super().__init__(scope, cid)
        stack = Stack.of(self)

        env = {
            "STORE": "dynamodb",
            "TRIAGE_ACTIONS_TABLE": storage.actions.table_name,
            "TRIAGE_ESCALATIONS_TABLE": storage.escalations.table_name,
            "TRIAGE_HISTORY_TABLE": storage.history.table_name,
            "AWS_REGION": stack.region,
            "ORCHESTRATOR": "langgraph",
            # Without a model the runtime uses the mock provider: the whole path (network,
            # IAM, DynamoDB) is exercised with no model cost and no Bedrock permission.
            "LLM_PROVIDER": "bedrock" if model_id else "mock",
        }
        if model_id:
            env["BEDROCK_MODEL_ID"] = model_id

        self.runtime = agentcore.Runtime(
            self, "Runtime",
            runtime_name="fin_ops_triage",
            description="Transaction exception triage: the model reasons, the code decides",
            agent_runtime_artifact=agentcore.AgentRuntimeArtifact.from_asset(
                REPO_ROOT, target="agentcore",
                platform=ecr_assets.Platform.LINUX_ARM64),  # AgentCore runs ARM64 images only
            protocol_configuration=agentcore.ProtocolType.HTTP,
            network_configuration=agentcore.RuntimeNetworkConfiguration.using_vpc(
                self, vpc=vpc, vpc_subnets=WORKLOAD),
            authorizer_configuration=agentcore.RuntimeAuthorizerConfiguration.using_iam(),
            environment_variables=env,
        )

        role = self.runtime.role
        storage.actions.grant(role, "dynamodb:PutItem", "dynamodb:Scan")
        storage.escalations.grant(role, "dynamodb:PutItem", "dynamodb:Query", "dynamodb:Scan")
        storage.history.grant(role, "dynamodb:GetItem", "dynamodb:PutItem")
        # DynamoDB uses the table's KMS key on the caller's behalf, so the caller needs it too.
        storage.key.grant_encrypt_decrypt(role)
        if model_id:
            # Strands calls Converse/ConverseStream, which are authorized as these two actions.
            role.add_to_principal_policy(iam.PolicyStatement(
                actions=["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
                resources=bedrock_resources(stack, model_id)))

        # The one way in: a SigV4-signed InvokeAgentRuntime from a principal holding this
        # role. Any principal in the account that is allowed sts:AssumeRole on it can use it.
        self.invoker = iam.Role(self, "InvokerRole", assumed_by=iam.AccountRootPrincipal(),
                                description="May invoke the fin-ops triage runtime, nothing else")
        self.runtime.grant_invoke_runtime(self.invoker)

        self._acknowledge(stack, storage, model_id)

    def _acknowledge(self, stack: Stack, storage: Storage, model_id: str | None) -> None:
        """cdk-nag wildcard findings, each with its reason. Named one by one, so a new
        wildcard added later fails synth instead of hiding under a blanket suppression."""
        def logical_id(construct) -> str:
            return stack.resolve(stack.get_logical_id(construct.node.default_child))

        region = stack.region
        role_findings = {
            # The runtime's baseline role, as the CDK construct generates it. It matches
            # AWS's documented execution role (runtime-permissions.html).
            f"Resource::arn:<AWS::Partition>:logs:{region}:<AWS::AccountId>:log-group:/aws/bedrock-agentcore/runtimes/*":
                "AgentCore names the runtime's log group at creation, so the role is scoped to the AgentCore prefix.",
            f"Resource::arn:<AWS::Partition>:logs:{region}:<AWS::AccountId>:log-group:/aws/bedrock-agentcore/runtimes/*:log-stream:*":
                "Log streams are created per session under the AgentCore log-group prefix.",
            f"Resource::arn:<AWS::Partition>:logs:{region}:<AWS::AccountId>:log-group:*":
                "logs:DescribeLogGroups is a list action; it can't be scoped below the account and region.",
            "Resource::*":
                "ecr:GetAuthorizationToken and the X-Ray actions don't support resource scoping; "
                "cloudwatch:PutMetricData is limited to the bedrock-agentcore namespace by a condition.",
            f"Resource::arn:<AWS::Partition>:bedrock-agentcore:{region}:<AWS::AccountId>:workload-identity-directory/default/workload-identity/*":
                "Construct default for AgentCore workload identity. The runtime gets its identity at creation, "
                "so the name isn't known when the role is written.",
            # Our own grants.
            "Action::kms:ReEncrypt*": "CDK's standard encrypt/decrypt grant, limited to the one table key.",
            "Action::kms:GenerateDataKey*": "CDK's standard encrypt/decrypt grant, limited to the one table key.",
            f"Resource::<{logical_id(storage.escalations)}.Arn>/index/*":
                "Query on the escalations table's own by_status index.",
        }
        if model_id:
            for arn in bedrock_resources(stack, model_id):
                if "*" in arn:
                    role_findings[f"Resource::{arn}"] = (
                        "A cross-region inference profile can serve the call from any of its regions; "
                        "the model ID itself is fixed.")
        Validations.of(self.runtime.role).acknowledge(*[
            Acknowledgment(id=f"AwsSolutions::AwsSolutions-IAM5[{finding}]", reason=reason)
            for finding, reason in role_findings.items()])

        Validations.of(self.invoker).acknowledge(Acknowledgment(
            id=f"AwsSolutions::AwsSolutions-IAM5[Resource::<{logical_id(self.runtime)}.AgentRuntimeArn>/*]",
            reason="The construct's invoke grant also covers this runtime's endpoints (ARN/*); nothing else."))
