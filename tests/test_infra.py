"""The CDK stack, checked at synth time: no internet path, encrypted tables, least privilege,
and a clean cdk-nag run. No AWS calls. Skipped unless infra/requirements.txt is installed.
"""
import importlib.util
import json
import unittest

HAS_CDK = all(importlib.util.find_spec(m) is not None for m in ("aws_cdk", "cdk_nag"))
MODEL = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"


def synth(model_id=None):
    """Synthesize through infra.app.build, so cdk-nag runs exactly as in `cdk synth`."""
    import aws_cdk as cdk
    from aws_cdk.assertions import Template
    from infra.app import build
    app = cdk.App(context={"model_id": model_id} if model_id else {})
    stack = build(app)
    app.synth()  # raises if any cdk-nag finding is unacknowledged
    return Template.from_stack(stack).to_json()["Resources"]


def of_type(resources, kind):
    return [r for r in resources.values() if r["Type"] == kind]


def statements(resources, role_fragment):
    out = []
    for logical_id, r in resources.items():
        if r["Type"] == "AWS::IAM::Policy" and role_fragment in logical_id:
            out += r["Properties"]["PolicyDocument"]["Statement"]
    return out


def actions(stmts):
    found = set()
    for s in stmts:
        found.update([s["Action"]] if isinstance(s["Action"], str) else s["Action"])
    return found


@unittest.skipUnless(HAS_CDK, "aws-cdk-lib and cdk-nag not installed")
class InfraTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = synth()
        cls.real = synth(MODEL)

    def test_no_path_to_the_internet(self):
        for kind in ("AWS::EC2::InternetGateway", "AWS::EC2::NatGateway", "AWS::EC2::EIP"):
            self.assertEqual(of_type(self.mock, kind), [], kind)
        for subnet in of_type(self.mock, "AWS::EC2::Subnet"):
            self.assertFalse(subnet["Properties"].get("MapPublicIpOnLaunch", False))

    def test_runtime_is_in_the_vpc_and_iam_only(self):
        (runtime,) = of_type(self.mock, "AWS::BedrockAgentCore::Runtime")
        self.assertEqual(runtime["Properties"]["NetworkConfiguration"]["NetworkMode"], "VPC")
        # No JWT authorizer configured means SigV4/IAM is the only way to invoke.
        self.assertNotIn("AuthorizerConfiguration", runtime["Properties"])
        self.assertEqual(runtime["Properties"]["ProtocolConfiguration"], "HTTP")

    def test_only_needed_interface_endpoints(self):
        def interface_count(resources):
            return sum(1 for e in of_type(resources, "AWS::EC2::VPCEndpoint")
                       if e["Properties"].get("VpcEndpointType") == "Interface")
        self.assertEqual(interface_count(self.mock), 3)  # ECR api, ECR dkr, Logs
        self.assertEqual(interface_count(self.real), 4)  # + Bedrock runtime

    def test_tables_are_encrypted_recoverable_and_removable(self):
        tables = of_type(self.mock, "AWS::DynamoDB::Table")
        self.assertEqual(len(tables), 3)
        for t in tables:
            p = t["Properties"]
            self.assertEqual(p["SSESpecification"]["SSEType"], "KMS")
            self.assertIn("KMSMasterKeyId", p["SSESpecification"])
            self.assertTrue(p["PointInTimeRecoverySpecification"]["PointInTimeRecoveryEnabled"])
            self.assertEqual(t["DeletionPolicy"], "Delete")  # cdk destroy removes everything that bills

    def test_no_bedrock_permission_without_a_model(self):
        self.assertFalse(any(a.startswith("bedrock:") for a in actions(statements(self.mock, "ExecutionRole"))))

    def test_bedrock_permission_names_the_model(self):
        stmts = [s for s in statements(self.real, "ExecutionRole") if "bedrock:InvokeModel" in s["Action"]]
        self.assertEqual(len(stmts), 1)
        resources = json.dumps(stmts[0]["Resource"])
        self.assertIn(f"inference-profile/{MODEL}", resources)
        self.assertNotIn('"*"', resources)

    def test_runtime_dynamodb_access_is_exact(self):
        ddb = {a for a in actions(statements(self.mock, "ExecutionRole")) if a.startswith("dynamodb:")}
        self.assertEqual(ddb, {"dynamodb:PutItem", "dynamodb:Scan", "dynamodb:Query", "dynamodb:GetItem"})

    def test_invoker_can_only_invoke(self):
        self.assertEqual(actions(statements(self.mock, "InvokerRole")), {"bedrock-agentcore:InvokeAgentRuntime"})

    def test_nothing_reads_the_secret_yet(self):
        everything = json.dumps([s for s in statements(self.real, "") if "secretsmanager:" in json.dumps(s)])
        self.assertEqual(everything, "[]")


if __name__ == "__main__":
    unittest.main()
