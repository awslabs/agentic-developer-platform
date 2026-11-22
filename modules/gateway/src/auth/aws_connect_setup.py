"""Portable CloudFormation handoff for a saved personal or product AWS connection.

The package keeps the saved ExternalId and ownership tags so an AWS administrator
can apply it after the console URL expires. Model routing continues to use the
separate :mod:`src.auth.routing_setup` package and authorization.
"""

import base64
import io
import json
import shlex
import zipfile
from urllib.parse import parse_qs, urlsplit

#: Filenames in the package. The CLI validates against exactly this set.
PACKAGE_FILES = ("template.yaml", "parameters.json", "README.md")


def connect_setup_download(
    *, launch_url: str, account_id: str, role_arn: str, region: str, template: str, product_id: str | None = None, purpose: str = "general"
) -> str:
    """Base64 ZIP holding the template, its parameters and apply instructions.

    Parameters are read back out of ``launch_url`` rather than rebuilt, so the
    downloaded package and the console Quick-Create launch cannot disagree about
    the ExternalId or the session tag.
    """
    query = parse_qs(urlsplit(launch_url).fragment.split("?", 1)[1])
    parameters = [
        {"ParameterKey": key.removeprefix("param_"), "ParameterValue": values[0]} for key, values in query.items() if key.startswith("param_")
    ]
    stack_name = query["stackName"][0]
    cli_region = shlex.quote(region)
    cli_stack = shlex.quote(stack_name)
    instructions = f"""# ADP personal AWS connection

Target AWS account: {account_id}
Region: {region}
Expected role ARN: {role_arn}

An AWS administrator with CloudFormation and IAM role/policy creation permissions
can apply these files. ADP access alone does not grant those AWS permissions.

## AWS Console

1. Sign in to account {account_id} and open CloudFormation in {region}.
2. Create a stack with template.yaml. Enter the values from parameters.json.
3. Acknowledge creation of a named IAM role and wait for CREATE_COMPLETE.
4. Return to ADP > Settings > Credentials and verify the connection, or run
   `adp aws verify` with this connection's ID.

## AWS CLI

From this extracted directory, using credentials for account {account_id}:

```sh
aws sts get-caller-identity
aws cloudformation create-stack --region {cli_region} --stack-name {cli_stack} \\
  --template-body file://template.yaml --parameters file://parameters.json \\
  --capabilities CAPABILITY_NAMED_IAM
aws cloudformation wait stack-create-complete --region {cli_region} --stack-name {cli_stack}
```

Check the account returned by the first command before creating the stack.
The stack creates one read-only role and its trust policy. Keep the parameter
values unchanged so ADP can assume the expected role: the role trusts ADP only
for the one ADP user named in the UserSessionTag parameter, and only with this
ExternalId. This package therefore contains the connection's ExternalId — share
it only with the AWS administrator.

The downloaded files do not expire. ADP verifies the saved account and role; it
does not need your AWS login or access keys. This connection lets ADP read that
account on your behalf. It does not route anyone's Bedrock model calls to it —
that is a separate, separately authorized decision.
"""
    if product_id:
        instructions = instructions.replace("ADP personal AWS connection", "ADP product AWS connection")
        instructions = instructions.replace("ADP > Settings > Credentials", "ADP > Product > Profile")
        instructions = instructions.replace("`adp aws verify`", f"`adp aws verify --product {product_id}`")
        instructions = instructions.replace(
            "The stack creates one read-only role and its trust policy.",
            "The stack creates one role with the selected access level and its trust policy.",
        )
        instructions = instructions.replace(
            "for the one ADP user named in the UserSessionTag parameter", "for the product and tenant named in ProductId and TenantId"
        )
        instructions = instructions.replace(
            "This connection lets ADP read that\naccount on your behalf.",
            "Current product team members and authorized product agents can request temporary sessions within this role's permissions.",
        )
    if purpose == "superplane":
        instructions = instructions.replace("ADP product AWS connection", "ADP Superplane AWS connection")
        instructions = instructions.replace(
            "one role with the selected access level", "one role for the selected EKS cluster and tagged Lattice connection resources"
        )
        instructions += """
## Superplane scope and next steps

This role describes the selected existing EKS cluster and manages the target side
of its Lattice connection: resource gateway/configuration, RAM share to the ADP
account, and security group rules. It does not provision GPU instances, modify
EKS clusters, or grant Kubernetes access. Resource changes require running the
Superplane connectivity Terraform plan/apply workflow separately.

Verify in ADP checks role trust and the selected cluster's identity, VPC, security
group, ACTIVE status and private endpoint setting. It does not prove network
reachability, all write permissions, or Kubernetes authorization. The cluster
owner must provide the required Kubernetes access mapping/RBAC before workspace
registration. Run the connectivity probe from the actual ADP caller, then register
the existing cluster using this Product connection. Existing service-linked roles
for VPC Lattice must be present (the role cannot create IAM service-linked roles).

The connection name must match the Terraform connection_name. Use a distinct name
for every cluster pair. Do not edit saved target parameters in CloudFormation;
create a new connection if the intended target changes.
"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("template.yaml", template)
        bundle.writestr("parameters.json", json.dumps(parameters, indent=2) + "\n")
        bundle.writestr("README.md", instructions)
    return base64.b64encode(buffer.getvalue()).decode("ascii")
