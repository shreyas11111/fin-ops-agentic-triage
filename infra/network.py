"""A VPC with no way out: isolated subnets, no internet gateway, no NAT.

The runtime reaches AWS only through VPC endpoints, so the route table, not a security
group rule, is what keeps traffic inside AWS. Each interface endpoint costs about
$7.30 per AZ per month, so only the ones the runtime actually calls are created.
"""
from __future__ import annotations

from aws_cdk import Acknowledgment, RemovalPolicy, Validations
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_logs as logs
from constructs import Construct

WORKLOAD = ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED)


class Network(Construct):
    def __init__(self, scope: Construct, cid: str, *, availability_zones: list[str], bedrock_endpoint: bool):
        super().__init__(scope, cid)

        flow_log_group = logs.LogGroup(self, "FlowLogs", retention=logs.RetentionDays.ONE_WEEK,
                                       removal_policy=RemovalPolicy.DESTROY)
        self.vpc = ec2.Vpc(
            self, "Vpc",
            ip_addresses=ec2.IpAddresses.cidr("10.40.0.0/16"),
            # Pinned by name because AgentCore only supports some AZ IDs, and the
            # name -> ID mapping differs per account. See docs/RUNBOOK.md.
            availability_zones=availability_zones,
            nat_gateways=0,  # Phase 5 adds an integration subnet with NAT for Salesforce
            subnet_configuration=[ec2.SubnetConfiguration(
                name="workload", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED, cidr_mask=24)],
            # Rejected packets only: cheap, and it's exactly the evidence you want when
            # something tries to leave the VPC.
            flow_logs={"rejected": ec2.FlowLogOptions(
                destination=ec2.FlowLogDestination.to_cloud_watch_logs(flow_log_group),
                traffic_type=ec2.FlowLogTrafficType.REJECT)},
        )

        # Gateway endpoints are free. S3 serves ECR image layers.
        self.vpc.add_gateway_endpoint("S3", service=ec2.GatewayVpcEndpointAwsService.S3, subnets=[WORKLOAD])
        self.vpc.add_gateway_endpoint("DynamoDB", service=ec2.GatewayVpcEndpointAwsService.DYNAMODB,
                                      subnets=[WORKLOAD])

        # What AgentCore needs to pull the image and write logs with no internet route.
        interface = {
            "EcrApi": ec2.InterfaceVpcEndpointAwsService.ECR,
            "EcrDocker": ec2.InterfaceVpcEndpointAwsService.ECR_DOCKER,
            "Logs": ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_LOGS,
        }
        if bedrock_endpoint:  # only when a real model is configured; the mock never calls Bedrock
            interface["BedrockRuntime"] = ec2.InterfaceVpcEndpointAwsService.BEDROCK_RUNTIME
        for name, service in interface.items():
            endpoint = self.vpc.add_interface_endpoint(name, service=service, subnets=WORKLOAD)
            # The rule can't evaluate the ingress source because it's an intrinsic
            # (the VPC's CIDR), so it reports an error rather than a pass.
            Validations.of(endpoint).acknowledge(Acknowledgment(
                id="AwsSolutions::AwsSolutions-EC23",
                reason="Endpoint security group allows 443 from the VPC CIDR only, never 0.0.0.0/0."))
