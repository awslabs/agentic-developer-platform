#!/usr/bin/env python3
"""Allow narrowly defined deployment replacements; protect existing integrations."""
import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path
import sys

spec = importlib.util.spec_from_file_location("actions", Path(__file__).with_name("plan-delete-actions.py"))
actions = importlib.util.module_from_spec(spec)
spec.loader.exec_module(actions)
chat_spec = importlib.util.spec_from_file_location("chat_retirement", Path(__file__).with_name("upgrade-chat.py"))
chat = importlib.util.module_from_spec(chat_spec)
chat_spec.loader.exec_module(chat)

# The reviewed gateway rollout change in #6729 only extends its bounded wait.
# Keep this migration explicit: another script change must review the gate again.
WORKER_ROLLOUT_TIMEOUT_MIGRATION = (
    "c77563053075fc3ef8487094a1b99e12aba81d006eb37e5c281d7a5c5fb5165d",
    "a7445dc5de28a2001adb32c29d98e93cbf0dc97bbffa044aeb96bf86551bc5a6",
)
# The #6880 change removes the retired Door key from the readiness check.
# This exact script-only transition has no destroy provisioner.
WORKER_ROLLOUT_IDENTITY_MIGRATION = (
    WORKER_ROLLOUT_TIMEOUT_MIGRATION[1],
    "4a9163e763cf07e984b2e7f39c64dbf77c969a2c1f85e589b5857dd49357aba3",
)


def legacy_worker_upgrade(plan, account):
    """Retain an existing identity; never use this input for a fresh launch/downgrade."""
    values = {k: v.get('value') for k, v in plan.get('variables', {}).items()}
    environment = values.get('environment')
    if environment not in ('dev', 'staging', 'prod') or not re.fullmatch('[0-9]{12}', account or ''):
        return False
    arn = f'arn:aws:iam::{account}:role/adp-{environment}-agent-scaledjob-role'
    if values.get('agent_legacy_upgrade_role_arn') != arn or any(values.get(k) is not False for k in (
            'agent_authority_enabled', 'agent_legacy_worker_admin_retired',
            'agent_task_source_isolation_confirmed', 'agent_worker_admission_paused')):
        return False
    role = next((r['change'] for r in plan['resource_changes'] if r['address'] == 'aws_iam_role.agent_scaledjob'), {})
    before, after = role.get('before') or {}, role.get('after') or {}
    if (role.get('actions') not in (['no-op'], ['update']) or before.get('arn') != arn or after.get('arn') != arn
            or before.get('permissions_boundary') or after.get('permissions_boundary')):
        return False
    rollout = next((r['change'] for r in plan['resource_changes']
                    if r['address'] == 'terraform_data.worker_security_rollout'), {})
    old = (rollout.get('before') or {}).get('input') or {}
    new = (rollout.get('after') or {}).get('input') or {}
    return (rollout.get('actions') in (['no-op'], ['update'])
            and old.get('active') is new.get('active') is False
            and old.get('paused') is new.get('paused') is False)


def retained_dispatch_repository(resource, plan, account):
    """Forget only #8650's retired global setting, keeping its live value intact.

    The first infrastructure pass precedes gateway/schema cutover. Even a
    populated parameter must survive for old readers and migration evidence;
    neither deletion nor deriving accepted bindings from its value is safe.
    The removed block keeps the remote SecureString without reading its value.
    """
    change = resource['change']
    before = change.get('before') or {}
    variables = plan.get('variables', {})
    environment = variables.get('environment', {}).get('value')
    region = variables.get('aws_region', {}).get('value')
    if (environment not in ('dev', 'staging', 'prod')
            or not re.fullmatch(r'[0-9]{12}', account or '')
            or not re.fullmatch(r'[a-z]{2}-[a-z]+-[0-9]', region or '')):
        return False
    address = 'aws_ssm_parameter.orchestration_dispatch_repo'
    name = f'/adp/{environment}/gateway/orchestration-dispatch-repo'
    provenance = {'Project': 'adp', 'Environment': environment, 'Module': 'gateway',
                  'ManagedBy': 'terraform', 'Owner': 'gateway-team'}
    tags = before.get('tags') or {}
    return (resource.get('address') == address
            and resource.get('mode') == 'managed'
            and resource.get('type') == 'aws_ssm_parameter'
            and resource.get('provider_name') == 'registry.terraform.io/hashicorp/aws'
            and resource.get('module_address') is None and resource.get('deposed') is None
            and sum(item.get('address') == address for item in plan['resource_changes']) == 1
            and change['actions'] == ['forget'] and change.get('after') is None
            and before.get('name') == before.get('id') == name
            and before.get('arn') == f'arn:aws:ssm:{region}:{account}:parameter{name}'
            and before.get('region') in (None, region)
            and before.get('type') == 'SecureString'
            and isinstance(tags, dict)
            and all(tags.get(key) == value for key, value in provenance.items()))


def retired_internal_key_mirror(resource, plan, account):
    """Delete only #6880's obsolete SSM mirror, never the source secret.

    Match the resource identity, provenance and target without reading/logging
    its sensitive value. Admission must be paused or fully protected in the
    saved plan. This does not authorize a worker cutover.
    """
    change = resource['change']
    before = change.get('before') or {}
    variables = plan.get('variables', {})
    value = lambda name: variables.get(name, {}).get('value')
    environment, region = value('environment'), value('aws_region')
    if (environment not in ('dev', 'staging', 'prod')
            or not re.fullmatch(r'[0-9]{12}', account or '')
            or not re.fullmatch(r'[a-z]{2}-[a-z]+-[0-9]', region or '')):
        return False
    name = f'/adp/{environment}/gateway/internal-api-key'
    safe_admission = legacy_worker_upgrade(plan, account) or value('agent_worker_admission_paused') is True or all(
        value(key) is True for key in (
            'agent_authority_enabled', 'agent_authority_runtime_ready',
            'agent_authority_legacy_workers_drained', 'agent_legacy_worker_admin_retired',
            'agent_task_source_isolation_confirmed'))
    return (resource.get('address') == 'aws_ssm_parameter.gateway_internal_api_key[0]'
            and resource.get('type') == 'aws_ssm_parameter'
            and resource.get('deposed') is None
            and change['actions'] == ['delete'] and change.get('after') is None
            and before.get('name') == before.get('id') == name
            and before.get('arn') == f'arn:aws:ssm:{region}:{account}:parameter{name}'
            and before.get('type') == 'SecureString'
            and before.get('tags') == {'Purpose': 'adversarial-e2e', 'Source': 'secrets-manager-mirror',
                                       'Issue': '3377', 'Component': 'credential-binding'}
            and safe_admission)


def agent_factory_retirement(resource, plan, account):
    """Retire only the runner grants removed by the reviewed automation split.

    The intake policy is a separate ordered cutover: the managed replacement
    must already be attached and contain every permission in the old inline
    policy. Any drift in a retired grant keeps the destroy gate closed.
    """
    change = resource["change"]
    before = change.get("before") or {}
    if change["actions"] != ["delete"] or change.get("after") is not None:
        return False
    variables = plan.get("variables", {})
    environment = variables.get("environment", {}).get("value")
    region = variables.get("aws_region", {}).get("value")
    runner = variables.get("runner_role_name", {}).get("value")
    if (environment not in ("dev", "staging", "prod")
            or not re.fullmatch(r"[0-9]{12}", account or "")
            or not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", region or "")
            or not re.fullmatch(rf"adp-{environment}-agent-(?:factory-)?runner-role", runner or "")):
        return False
    address = resource["address"]
    gateway_role = f"adp-{environment}-role-gateway-service"
    runner_arn = f"arn:aws:iam::{account}:role/{runner}"
    retained = next((item for item in plan["resource_changes"]
                     if item["address"] == "module.runner_iam.aws_iam_role.runner"), None)
    if retained is None or retained["change"]["actions"] not in (["no-op"], ["update"]):
        return False
    old_role = retained["change"].get("before") or {}
    new_role = retained["change"].get("after") or {}
    if any(old_role.get(key) != new_role.get(key) for key in ("name", "arn", "permissions_boundary")):
        return False
    if old_role.get("name") != runner or old_role.get("arn") != runner_arn:
        return False

    if address == "aws_eks_access_policy_association.runner_edit":
        allowed_namespaces = {"adp-agents", "adp-gateway", "adp-gateway-agents",
                              "agent-context", "arc-runners", "arc-systems", "keda"}
        scopes = before.get("access_scope") or []
        return (resource.get("type") == "aws_eks_access_policy_association"
                and before.get("cluster_name") == f"adp-{environment}-eks-cluster"
                and before.get("principal_arn") == runner_arn
                and before.get("policy_arn") == "arn:aws:eks::aws:cluster-access-policy/AmazonEKSEditPolicy"
                and len(scopes) == 1 and scopes[0].get("type") == "namespace"
                and bool(scopes[0].get("namespaces"))
                and set(scopes[0]["namespaces"]) <= allowed_namespaces)

    policy_names = {
        "aws_iam_role_policy.gateway_intake_access[0]": (gateway_role, f"adp-{environment}-policy-gateway-intake"),
        "aws_iam_role_policy.runner_gateway_dynamodb": (runner, "gateway-dynamodb"),
        "aws_iam_role_policy.runner_gateway_sqs": (runner, "gateway-sqs"),
        "module.runner_iam.aws_iam_role_policy.bedrock_invocation_logging": (runner, "bedrock-invocation-logging-deploy"),
        "module.runner_iam.aws_iam_role_policy.runner_security_scan_upload[0]": (runner, "security-scan-s3-upload"),
    }
    if address not in policy_names or resource.get("type") != "aws_iam_role_policy":
        return False
    role, name = policy_names[address]
    if before.get("role") != role or before.get("name") != name or before.get("id") != f"{role}:{name}":
        return False
    try:
        document = json.loads(before["policy"])
    except (ValueError, TypeError, KeyError):
        return False
    if document.get("Version") != "2012-10-17":
        return False
    statements = document.get("Statement")
    if not isinstance(statements, list) or any(
            not isinstance(item, dict) or item.get("Effect") != "Allow" for item in statements):
        return False

    sessions = f"arn:aws:dynamodb:{region}:{account}:table/adp-{environment}-agent-gateway-sessions"
    scan_bucket = f"arn:aws:s3:::adp-{environment}-security-scans-{account}"
    if address == "aws_iam_role_policy.gateway_intake_access[0]":
        policy_address = "aws_iam_policy.gateway_intake_access[0]"
        attachment_address = "aws_iam_role_policy_attachment.gateway_intake_access[0]"
        managed = next((item for item in plan["resource_changes"] if item["address"] == policy_address), None)
        attachment = next((item for item in plan["resource_changes"] if item["address"] == attachment_address), None)
        if (not managed or not attachment or managed["change"]["actions"] != ["no-op"]
                or attachment["change"]["actions"] != ["no-op"]):
            return False
        managed_before = managed["change"].get("before") or {}
        attached_before = attachment["change"].get("before") or {}
        if (managed_before.get("name") != name
                or managed_before.get("arn") != f"arn:aws:iam::{account}:policy/{name}"
                or attached_before.get("role") != gateway_role
                or attached_before.get("policy_arn") != managed_before["arn"]):
            return False
        try:
            replacement = json.loads(managed_before["policy"])
        except (ValueError, TypeError, KeyError):
            return False
        old_by_sid = {item.get("Sid"): item for item in statements}
        new_statements = replacement.get("Statement", [])
        if not isinstance(new_statements, list) or any(not isinstance(item, dict) for item in new_statements):
            return False
        new_by_sid = {item.get("Sid"): item for item in new_statements}
        legacy_sids = {"IntakeSessionsRead", "IntakeDraftRead", "IntakeTablesKMSDecrypt", "IntakeDispatchInvoke"}
        current_sids = legacy_sids | {"HostedTaskChatSessionsWrite"}
        # Delegated chat (#7899) adds one bounded write grant on the chat-context
        # table (retained chat input + session mailbox partitions). It is accepted
        # only with exactly these actions (the #7983 shape adds the transaction
        # ConditionCheck and partition Query), resource and leading-key condition.
        chat_data_sids = current_sids | {"ChatDataPlaneWrite"}
        # The delegated chat memory and artifact stores (#8028) add three bounded
        # grants together: the agent-memory and chat-artifacts tables under their
        # key prefixes, and the per-session artifact object path. Accepted only as a
        # complete set with exactly these actions, resources and conditions.
        chat_store_sids = chat_data_sids | {"ChatMemoryStore", "ChatArtifactCatalog", "ChatArtifactObjects"}
        # Crew on an EC2 Dev Box (#8223) adds one bounded lease grant on the chat-context
        # table's crew# partition; accepted with or without the chat stores.
        lease_sids = {"CrewHostLeaseWrite"}
        accepted_sids = (legacy_sids, current_sids, chat_data_sids, chat_store_sids,
                         chat_data_sids | lease_sids, chat_store_sids | lease_sids)
        if (set(old_by_sid) not in accepted_sids
                or len(old_by_sid) != len(statements) or len(new_by_sid) != len(new_statements)
                or set(new_by_sid) not in accepted_sids[1:]
                or set(old_by_sid) - set(new_by_sid)
                or replacement.get("Version") != document["Version"]):
            return False
        chat_context = f"arn:aws:dynamodb:{region}:{account}:table/adp-{environment}-chat-context"
        agent_memory = f"arn:aws:dynamodb:{region}:{account}:table/adp-{environment}-agent-memory"
        chat_artifacts = f"arn:aws:dynamodb:{region}:{account}:table/adp-{environment}-chat-artifacts"
        artifact_objects = f"arn:aws:s3:::adp-{environment}-chat-artifacts-{account}/o/*/t/*/u/*/s/*/*"
        chat_store_grants = {
            "ChatMemoryStore": ({"dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem"}, [agent_memory],
                                {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["memory#*", "memory-owner#*"]}}),
            "ChatArtifactCatalog": ({"dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:ConditionCheckItem"},
                                    [chat_artifacts], {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["session#*"]}}),
            "ChatArtifactObjects": ({"s3:GetObject", "s3:PutObject"}, [artifact_objects], None),
            # Crew host lease on the chat-context table (#8223): exactly the conditional put
            # and the retiring delete under the owner's crew# partition.
            "CrewHostLeaseWrite": ({"dynamodb:PutItem", "dynamodb:DeleteItem"}, [chat_context],
                                   {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["crew#*"]}}),
        }
        for sid, (actions, resource, condition) in chat_store_grants.items():
            grant = new_by_sid.get(sid)
            if grant is not None and (grant.get("Effect") != "Allow" or set(grant.get("Action", [])) != actions
                                      or grant.get("Resource") != resource or grant.get("Condition") != condition):
                return False
        if "ChatDataPlaneWrite" in new_by_sid:
            grant = new_by_sid["ChatDataPlaneWrite"]
            if (grant.get("Effect") != "Allow"
                    or set(grant.get("Action", [])) not in ({"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"},
                                                     {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
                                                      "dynamodb:ConditionCheckItem", "dynamodb:Query"})
                    or grant.get("Resource") != [chat_context]
                    or grant.get("Condition") != {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["chat-input#*", "session#*"]}}):
                return False
        for sid, old in old_by_sid.items():
            new = new_by_sid[sid]
            if (new.get("Effect") != "Allow" or new.get("Resource") != old.get("Resource")
                    or new.get("Condition") != old.get("Condition")
                    or not set(old.get("Action", [])) <= set(new.get("Action", []))):
                return False
        expected_actions = {
            "IntakeSessionsRead": {"dynamodb:GetItem", "dynamodb:Query"},
            "HostedTaskChatSessionsWrite": {"dynamodb:PutItem"},
            "IntakeDraftRead": {"dynamodb:GetItem"},
            "IntakeTablesKMSDecrypt": {"kms:Decrypt", "kms:DescribeKey", "kms:GenerateDataKey"},
            "IntakeDispatchInvoke": {"lambda:InvokeFunction"},
        }
        if any(set(new_by_sid[sid].get("Action", [])) != actions
               for sid, actions in expected_actions.items() if sid in new_by_sid):
            return False
        kms_resource = new_by_sid["IntakeTablesKMSDecrypt"].get("Resource") or []
        return (
            new_by_sid["IntakeSessionsRead"].get("Resource") == [sessions, f"{sessions}/index/*"]
            and new_by_sid["HostedTaskChatSessionsWrite"].get("Effect") == "Allow"
            and new_by_sid["HostedTaskChatSessionsWrite"].get("Resource") == [sessions]
            and new_by_sid["HostedTaskChatSessionsWrite"].get("Condition") == {
                "ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["chat-*"]}}
            and new_by_sid["IntakeDraftRead"].get("Resource") == [
                f"arn:aws:dynamodb:{region}:{account}:table/adp-{environment}-chat-context"]
            and len(kms_resource) == 1
            and bool(re.fullmatch(rf"arn:aws:kms:{region}:{account}:key/[0-9a-f-]{{36}}", kms_resource[0]))
            and new_by_sid["IntakeDispatchInvoke"].get("Resource") == [
                f"arn:aws:lambda:{region}:{account}:function:adp-{environment}-agent-gateway-ingest"]
        )

    if address == "aws_iam_role_policy.runner_gateway_sqs":
        return statements == [
            {"Effect": "Allow", "Action": ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes", "sqs:GetQueueUrl"],
             "Resource": f"arn:aws:sqs:{region}:{account}:adp-{environment}-agent-gateway-tasks"},
            {"Effect": "Allow", "Action": ["sqs:SendMessage", "sqs:GetQueueAttributes"],
             "Resource": f"arn:aws:sqs:{region}:{account}:adp-{environment}-agent-gateway-responses.fifo"},
        ]
    if address == "module.runner_iam.aws_iam_role_policy.runner_security_scan_upload[0]":
        return statements == [
            {"Sid": "SecurityScanUpload", "Effect": "Allow", "Action": ["s3:PutObject"],
             "Resource": [f"{scan_bucket}/sarif/*", f"{scan_bucket}/findings/*"]},
            {"Sid": "SecurityScanReadFindings", "Effect": "Allow", "Action": ["s3:GetObject"],
             "Resource": f"{scan_bucket}/findings/*"},
            {"Sid": "SecurityScanListFindings", "Effect": "Allow", "Action": ["s3:ListBucket"],
             "Condition": {"StringLike": {"s3:prefix": ["findings/*"]}}, "Resource": scan_bucket},
        ]
    if address == "aws_iam_role_policy.runner_gateway_dynamodb":
        if len(statements) != 2:
            return False
        kms_arn = (statements[1].get("Resource") or [None])[0]
        if not re.fullmatch(rf"arn:aws:kms:{region}:{account}:key/[0-9a-f-]{{36}}", kms_arn or ""):
            return False
        return statements == [
            {"Effect": "Allow", "Action": ["dynamodb:GetItem", "dynamodb:Query"],
             "Resource": [sessions, f"{sessions}/index/*"]},
            {"Sid": "DynamoDBKMSAccess", "Effect": "Allow",
             "Action": ["kms:Decrypt", "kms:GenerateDataKey*", "kms:DescribeKey"], "Resource": [kms_arn]},
        ]
    if address == "module.runner_iam.aws_iam_role_policy.bedrock_invocation_logging":
        return statements == [
            {"Sid": "BedrockInvocationLogging", "Effect": "Allow", "Resource": "*",
             "Action": ["bedrock:GetModelInvocationLoggingConfiguration", "bedrock:PutModelInvocationLoggingConfiguration",
                        "bedrock:DeleteModelInvocationLoggingConfiguration", "logs:DescribeLogGroups"],
             "Condition": {"StringEquals": {"aws:RequestedRegion": region}}},
            {"Sid": "BedrockInvocationLogGroups", "Effect": "Allow",
             "Action": ["logs:CreateLogGroup", "logs:DeleteLogGroup", "logs:ListTagsForResource",
                        "logs:ListTagsLogGroup", "logs:PutRetentionPolicy", "logs:DeleteRetentionPolicy",
                        "logs:AssociateKmsKey", "logs:DisassociateKmsKey", "logs:TagLogGroup",
                        "logs:TagResource", "logs:UntagLogGroup", "logs:UntagResource"],
             "Resource": [f"arn:aws:logs:{region}:{account}:log-group:/aws/bedrock/adp-{environment}-agent/model-invocations",
                          f"arn:aws:logs:{region}:{account}:log-group:/aws/bedrock/adp-{environment}-agent/model-invocations:*"]},
            {"Sid": "BedrockLogBucketOwnership", "Effect": "Allow",
             "Action": ["s3:GetBucketOwnershipControls", "s3:PutBucketOwnershipControls", "s3:DeleteBucketOwnershipControls"],
             "Resource": f"arn:aws:s3:::adp-{environment}-agent-bedrock-logs-{account}-{region}"},
        ]
    return False


GATEWAY_ROLE_POLICY_GROUPS = ("identity", "data", "agents")


def _statement_list(value):
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _statement_covered(replacement, retired):
    """A retired statement survives when the replacement carries it unchanged (actions may only grow)."""
    for candidate in replacement.get("Statement", []):
        if not isinstance(candidate, dict) or candidate.get("Effect") != "Allow":
            continue
        if retired.get("Sid") and candidate.get("Sid") != retired["Sid"]:
            continue
        if sorted(_statement_list(candidate.get("Resource"))) != sorted(_statement_list(retired.get("Resource"))):
            continue
        if candidate.get("Condition") != retired.get("Condition"):
            continue
        if set(_statement_list(retired.get("Action"))) <= set(_statement_list(candidate.get("Action"))):
            return True
    return False


def gateway_role_policy_consolidation(resource, plan, account):
    """Retire a gateway-role grant only once its consolidated replacement is attached (#7944).

    modules/gateway/infra/gateway-role-policies.tf replaces this module's inline
    policies and its two separate managed policies with adp-<env>-policy-gateway-
    {identity,data,agents}. Pass 2 of that cutover destroys the retained legacy
    grants. Each destroy is routine only when a consolidated policy is already
    attached to the gateway role (attachment no-op; policy no-op or an update
    whose before and after both preserve the retired grants)
    and contains every retired statement: same Sid where one exists, Effect
    Allow, identical Resource and Condition, and at least the same Actions. Any
    other difference keeps the destroy gate closed.
    """
    change = resource["change"]
    before = change.get("before") or {}
    if (change["actions"] != ["delete"] or change.get("after") is not None
            or resource.get("deposed") is not None):
        return False
    environment = plan.get("variables", {}).get("environment", {}).get("value")
    if environment not in ("dev", "staging", "prod") or not re.fullmatch(r"[0-9]{12}", account or ""):
        return False
    gateway_role = f"adp-{environment}-role-gateway-service"
    address = resource["address"]
    kind = resource.get("type")
    retired_managed = {
        "aws_iam_policy.gateway_tools_catalogue_read[0]": f"bedrockgw-{environment}-gateway-tools-catalogue-read",
        "aws_iam_policy.gateway_cognito_lifecycle[0]": f"bedrockgw-{environment}-policy-gateway-cognito-lifecycle",
    }
    if kind == "aws_iam_role_policy":
        legacy = re.fullmatch(r'aws_iam_role_policy\.gateway_role_legacy\["([a-z0-9-]+)"\]', address)
        if (not legacy or before.get("role") != gateway_role
                or not re.fullmatch(rf"bedrockgw-{environment}-(?:policy-)?gateway-{re.escape(legacy.group(1))}", before.get("name") or "")
                or before.get("id") != f"{gateway_role}:{before.get('name')}"):
            return False
        source = before
    elif kind == "aws_iam_policy":
        if address not in retired_managed or before.get("name") != retired_managed[address]:
            return False
        if before.get("arn") != f"arn:aws:iam::{account}:policy/{before['name']}":
            return False
        source = before
    elif kind == "aws_iam_role_policy_attachment":
        retired_attachments = {
            "aws_iam_role_policy_attachment.gateway_tools_catalogue_read[0]": "aws_iam_policy.gateway_tools_catalogue_read[0]",
            "aws_iam_role_policy_attachment.gateway_cognito_lifecycle[0]": "aws_iam_policy.gateway_cognito_lifecycle[0]",
        }
        if address not in retired_attachments or before.get("role") != gateway_role:
            return False
        policy = next((item for item in plan["resource_changes"]
                       if item["address"] == retired_attachments[address]), None)
        if (not policy or policy.get("type") != "aws_iam_policy" or policy.get("deposed") is not None
                or policy["change"]["actions"] != ["delete"] or policy["change"].get("after") is not None):
            return False
        source = policy["change"].get("before") or {}
        name = retired_managed[policy["address"]]
        if (source.get("arn") != before.get("policy_arn") or source.get("name") != name
                or source.get("arn") != f"arn:aws:iam::{account}:policy/{name}"):
            return False
    else:
        return False
    try:
        document = json.loads(source["policy"])
    except (ValueError, TypeError, KeyError):
        return False
    statements = document.get("Statement")
    if (document.get("Version") != "2012-10-17" or not isinstance(statements, list) or not statements
            or any(not isinstance(item, dict) or item.get("Effect") != "Allow" for item in statements)):
        return False

    replacements = []
    for group in GATEWAY_ROLE_POLICY_GROUPS:
        name = f"adp-{environment}-policy-gateway-{group}"
        managed = next((item for item in plan["resource_changes"]
                        if item["address"] == f'aws_iam_policy.gateway_role["{group}"]'), None)
        attachment = next((item for item in plan["resource_changes"]
                           if item["address"] == f'aws_iam_role_policy_attachment.gateway_role["{group}"]'), None)
        if (not managed or not attachment or managed["change"]["actions"] not in (["no-op"], ["update"])
                or attachment["change"]["actions"] != ["no-op"]):
            continue
        managed_before = managed["change"].get("before") or {}
        attached_before = attachment["change"].get("before") or {}
        if (managed_before.get("name") != name
                or managed_before.get("arn") != f"arn:aws:iam::{account}:policy/{name}"
                or attached_before.get("role") != gateway_role
                or attached_before.get("policy_arn") != managed_before["arn"]):
            continue
        documents = [managed_before.get("policy")]
        if managed["change"]["actions"] == ["update"]:
            documents.append((managed["change"].get("after") or {}).get("policy"))
        try:
            replacements.append([json.loads(item) for item in documents])
        except (ValueError, TypeError):
            continue
    if not replacements:
        return False
    return all(any(all(_statement_covered(version, statement) for version in versions)
                   for versions in replacements)
               for statement in statements)


def auto_mode_frontend_ingress_retirement(resource, plan, account):
    """Retire one redundant source-SG rule; leave Auto Mode permissions intact.

    Terraform's JSON places data read during refresh in prior_state and omits
    it from planned_values. Accept that known read, but never an apply-time
    data read or an unknown owner/permission. The original ALB, platform state,
    source SG and every adjacent retained rule must agree in this saved plan.
    """
    prefix = 'module.api_gateway[0].'
    internal = resource['address'].startswith(prefix + 'aws_security_group_rule.internal_plane_alb_from_vpc_link[')
    rule_name = 'internal_plane_alb_from_vpc_link' if internal else 'alb_from_vpc_link'
    rule_prefix = prefix + 'aws_security_group_rule.' + rule_name
    plane = 'internal' if internal else 'edge'
    provider = 'registry.terraform.io/hashicorp/aws'
    changes = plan['resource_changes']

    def unknown(value):
        if isinstance(value, dict):
            return any(unknown(item) for item in value.values())
        if isinstance(value, list):
            return any(unknown(item) for item in value)
        return value not in (None, False)

    def resources(module):
        for item in module.get('resources', []):
            yield item, module.get('address')
        for child in module.get('child_modules', []):
            yield from resources(child)

    def data(address, kind, source=provider):
        module_address = prefix[:-1] if address.startswith(prefix) else None
        matched_changes = [item for item in changes if item['address'] == address]
        if len(matched_changes) > 1 or any(
                item.get('mode') != 'data' or item.get('type') != kind
                or item.get('provider_name') != source or item.get('module_address') != module_address
                or item.get('deposed') is not None or item.get('previous_address') is not None
                or item['change']['actions'] != ['no-op']
                or unknown(item['change'].get('after_unknown'))
                or item['change'].get('before') != item['change'].get('after')
                for item in matched_changes):
            return {}
        values = []
        for section in (plan.get('planned_values', {}), plan.get('prior_state', {}).get('values', {})):
            matches = [(item, owner) for item, owner in resources(section.get('root_module', {}))
                       if item.get('address') == address]
            if len(matches) > 1:
                return {}
            if matches:
                item, owner = matches[0]
                if (owner != module_address or item.get('mode') != 'data' or item.get('type') != kind
                        or item.get('provider_name') != source
                        or item.get('module_address', module_address) != module_address
                        or not isinstance(item.get('values'), dict)):
                    return {}
                values.append(item['values'])
        if not values or any(value != values[0] for value in values[1:]):
            return {}
        if any(item['change'].get('after') != values[0] for item in matched_changes):
            return {}
        return values[0]

    def original(item):
        change = item['change']
        return (item.get('mode') == 'managed' and item.get('provider_name') == provider
                and (not item['address'].startswith(prefix) or item.get('module_address') == prefix[:-1])
                and item.get('deposed') is None and change['actions'] == ['no-op']
                and bool(change.get('before')) and change['before'] == change.get('after')
                and not unknown(change.get('after_unknown')))

    variables = plan.get('variables', {})
    value = lambda key: variables.get(key, {}).get('value')
    region, environment = value('aws_region'), value('environment')
    attachments = value('internal_plane_alb_security_group_ids' if internal else 'alb_security_group_ids')
    alb_arn = value('internal_plane_alb_arn' if internal else 'internal_alb_arn')

    def valid_groups(groups, minimum=0):
        return (isinstance(groups, list) and minimum <= len(groups) <= 16
                and all(isinstance(group, str) and re.fullmatch(r'sg-[0-9a-f]{8}(?:[0-9a-f]{9})?', group)
                        for group in groups) and len(set(groups)) == len(groups))

    if (not re.fullmatch(r'[0-9]{12}', account or '')
            or not re.fullmatch(r'[a-z]{2}-[a-z]+-[0-9]', region or '')
            or environment not in ('dev', 'staging', 'prod')
            or not valid_groups(attachments, 1)
            or not isinstance(alb_arn, str)
            or not re.fullmatch(rf'arn:aws:elasticloadbalancing:{region}:{account}:loadbalancer/app/[^/]+/[0-9a-f]+', alb_arn)):
        return False
    edge_groups = value('alb_security_group_ids') if internal else []
    if not valid_groups(edge_groups):
        return False
    # Legacy internal count indexes were already deduplicated against edge.
    # Filtering the frontend must preserve those indexes, not attachment indexes.
    groups = [group for group in attachments if group not in edge_groups]
    match = re.fullmatch(re.escape(rule_prefix) + r'\["(0|[1-9]|1[0-5])"\]', resource['address'])
    change = resource['change']
    before = change.get('before') or {}
    if (not match or int(match[1]) >= len(groups)
            or resource.get('previous_address') != f'{rule_prefix}[{match[1]}]'
            or resource.get('module_address') != prefix[:-1]
            or resource.get('mode') != 'managed' or resource.get('type') != 'aws_security_group_rule'
            or resource.get('provider_name') != provider or resource.get('deposed') is not None
            or change['actions'] != ['delete'] or change.get('after') is not None
            or unknown(change.get('after_unknown'))):
        return False
    retired_group = groups[int(match[1])]
    platform = data('data.terraform_remote_state.platform', 'terraform_remote_state', 'terraform.io/builtin/terraform')
    outputs = platform.get('outputs') or {}
    config = platform.get('config') or {}
    cluster, vpc = outputs.get('eks_cluster_name'), outputs.get('vpc_id')
    if (platform.get('backend') != 's3'
            or config.get('bucket') != f'adp-terraform-state-{account}'
            or config.get('key') != f'{environment}/platform/terraform.tfstate'
            or config.get('region') != region
            or not isinstance(cluster, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}', cluster)
            or not isinstance(vpc, str) or not re.fullmatch(r'vpc-[0-9a-f]{8}(?:[0-9a-f]{9})?', vpc)):
        return False
    alb = data(prefix + f'data.aws_lb.{plane}_ingress[0]', 'aws_lb')
    stack = 'adp-gateway/bedrockgateway-internal' if internal else 'adp-gateway/bedrockgateway'
    owner_tags = {'eks:eks-cluster-name': cluster, 'ingress.eks.amazonaws.com/stack': stack}
    if (alb.get('arn') != alb_arn or alb.get('internal') is not True
            or alb.get('load_balancer_type') != 'application' or alb.get('vpc_id') != vpc
            or alb.get('region') not in (None, region)
            or not isinstance(alb.get('security_groups'), list)
            or sorted(alb['security_groups']) != sorted(attachments)
            or any((alb.get('tags') or {}).get(key) != val for key, val in owner_tags.items())):
        return False
    group_data = {}
    for group in attachments:
        current = data(prefix + f'data.aws_security_group.{plane}_ingress["{group}"]', 'aws_security_group')
        if (current.get('id') != group or current.get('vpc_id') != vpc
                or current.get('arn') != f'arn:aws:ec2:{region}:{account}:security-group/{group}'
                or current.get('region') not in (None, region)):
            return False
        group_data[group] = current
    frontend = group_data[retired_group]
    if ([group for group in groups if (group_data[group].get('tags') or {}).get(
            'ingress.eks.amazonaws.com/resource') == 'ManagedLBSecurityGroup'] != [retired_group]
            or any((frontend.get('tags') or {}).get(key) != val for key, val in owner_tags.items())):
        return False
    inventory = data(prefix + f'data.aws_vpc_security_group_rules.{plane}_frontend["{retired_group}"]',
                     'aws_vpc_security_group_rules')
    native_ids = inventory.get('ids')
    if (inventory.get('filter') != [{'name': 'group-id', 'values': [retired_group]}]
            or inventory.get('region') not in (None, region)
            or not isinstance(native_ids, list) or not native_ids
            or any(not isinstance(native_id, str) or not re.fullmatch(r'sgr-[0-9a-f]{8}(?:[0-9a-f]{9})?', native_id)
                   for native_id in native_ids) or len(set(native_ids)) != len(native_ids)):
        return False
    public_ingress, native_rules = [], {}
    for native_id in native_ids:
        rule = data(prefix + f'data.aws_vpc_security_group_rule.{plane}_frontend["{native_id}"]',
                    'aws_vpc_security_group_rule')
        if (rule.get('id') != native_id or rule.get('security_group_rule_id') != native_id
                or rule.get('arn') != f'arn:aws:ec2:{region}:{account}:security-group-rule/{native_id}'
                or rule.get('security_group_id') != retired_group or rule.get('region') not in (None, region)):
            return False
        native_rules[native_id] = rule
        if (rule.get('is_egress') is False and rule.get('ip_protocol') == 'tcp'
                and rule.get('from_port') == rule.get('to_port') == 80 and rule.get('cidr_ipv4') == '0.0.0.0/0'
                and all(rule.get(key) in (None, '') for key in ('cidr_ipv6', 'prefix_list_id', 'referenced_security_group_id'))):
            public_ingress.append(native_id)
    if not public_ingress or before.get('security_group_rule_id') in public_ingress:
        return False
    source = [item for item in changes if item['address'] == prefix + 'aws_security_group.vpc_link']
    if len(source) != 1 or source[0].get('type') != 'aws_security_group' or not original(source[0]):
        return False
    source_group = source[0]['change']['before']
    source_id = source_group.get('id')
    if (not isinstance(source_id, str) or not re.fullmatch(r'sg-[0-9a-f]{8}(?:[0-9a-f]{9})?', source_id)
            or source_id in set(attachments + edge_groups) or source_group.get('vpc_id') != vpc
            or source_group.get('owner_id') != account
            or source_group.get('region') not in (None, region)
            or source_group.get('arn') != f'arn:aws:ec2:{region}:{account}:security-group/{source_id}'):
        return False

    def tuple_matches(rule, target):
        return (rule.get('type') == 'ingress' and rule.get('protocol') == 'tcp'
                and rule.get('from_port') == rule.get('to_port') == 80
                and rule.get('security_group_id') == target and rule.get('source_security_group_id') == source_id
                and rule.get('self') is False and rule.get('region') in (None, region)
                and all(rule.get(key) in (None, []) for key in ('cidr_blocks', 'ipv6_cidr_blocks', 'prefix_list_ids'))
                and bool(re.fullmatch(r'sgrule-[0-9]+', rule.get('id') or ''))
                and bool(re.fullmatch(r'sgr-[0-9a-f]{8}(?:[0-9a-f]{9})?', rule.get('security_group_rule_id') or '')))

    if not tuple_matches(before, retired_group):
        return False
    # Auto Mode can remove this redundant rule between provider refresh and
    # the data reads. If it is still present, both views must prove the same
    # source-SG tuple; never retire a contradictory native permission.
    native_retired = native_rules.get(before['security_group_rule_id'])
    if native_retired is not None and not (
            native_retired.get('is_egress') is False and native_retired.get('ip_protocol') == 'tcp'
            and native_retired.get('from_port') == native_retired.get('to_port') == 80
            and native_retired.get('referenced_security_group_id') == source_id
            and all(native_retired.get(key) in (None, '') for key in ('cidr_ipv4', 'cidr_ipv6', 'prefix_list_id'))):
        return False
    plane_rules = [item for item in changes if item['address'].startswith(rule_prefix + '[')]
    if len(plane_rules) != len(groups) or len({item['address'] for item in plane_rules}) != len(groups):
        return False
    for index, group in enumerate(groups):
        if group == retired_group:
            continue
        retained = [item for item in plane_rules if item['address'] == f'{rule_prefix}["{index}"]']
        if (len(retained) != 1 or retained[0].get('type') != 'aws_security_group_rule' or not original(retained[0])
                or retained[0].get('previous_address') not in (None, f'{rule_prefix}[{index}]')
                or not tuple_matches(retained[0]['change']['before'], group)):
            return False
    if internal:
        shared = [group for group in attachments if group in edge_groups]
        if shared:
            edge_alb = data(prefix + 'data.aws_lb.edge_ingress[0]', 'aws_lb')
            if (edge_alb.get('arn') != value('internal_alb_arn') or edge_alb.get('vpc_id') != vpc
                    or edge_alb.get('internal') is not True or edge_alb.get('load_balancer_type') != 'application'
                    or edge_alb.get('region') not in (None, region)
                    or not isinstance(edge_alb.get('security_groups'), list)
                    or sorted(edge_alb['security_groups']) != sorted(edge_groups)):
                return False
        for group in shared:
            index = edge_groups.index(group)
            edge_prefix = prefix + 'aws_security_group_rule.alb_from_vpc_link'
            retained = [item for item in changes if item['address'] == f'{edge_prefix}["{index}"]']
            if (len(retained) != 1 or retained[0].get('type') != 'aws_security_group_rule' or not original(retained[0])
                    or retained[0].get('previous_address') not in (None, f'{edge_prefix}[{index}]')
                    or not tuple_matches(retained[0]['change']['before'], group)):
                return False
    # A retained rule's refreshed ID cannot hide replacement/drift, and an
    # adjacent rule cannot add CIDRs or change permissions in this exception.
    network_types = {'aws_security_group', 'aws_security_group_rule',
                     'aws_vpc_security_group_ingress_rule', 'aws_vpc_security_group_egress_rule'}
    involved = set(attachments) | {source_id}
    retained_ids = set(native_ids) | {before['security_group_rule_id']}
    for item in changes + plan.get('resource_drift', []):
        if item is resource or item.get('mode') != 'managed' or item.get('type') not in network_types:
            continue
        touches = item['address'].startswith(prefix) or any(
            (item['change'].get(side) or {}).get(key) in involved
            for side in ('before', 'after') for key in ('id', 'security_group_id', 'source_security_group_id'))
        if touches:
            retained = item['change'].get('before') or {}
            if (not original(item) or not retained.get('id')
                    or retained.get('region') not in (None, region)
                    or item['type'] == 'aws_security_group_rule' and not re.fullmatch(
                        r'sgr-[0-9a-f]{8}(?:[0-9a-f]{9})?', retained.get('security_group_rule_id') or '')):
                return False
            if item['type'] == 'aws_security_group_rule' and any(item is candidate for candidate in changes):
                if retained['security_group_rule_id'] in retained_ids:
                    return False
                retained_ids.add(retained['security_group_rule_id'])
    return True


def gitlab_ingress_deployment(resource, plan, account):
    """Publish additive GitLab routing on the original webhook API and stage.

    Only the deployment snapshot may be replaced, create-before-delete. Every
    retained route and the resource policy must be unchanged. GitLab routes may
    already exist after a partial apply, but this exception cannot modify them.
    """
    address = 'aws_api_gateway_deployment.webhook'
    if resource.get('address') != address or resource['change']['actions'] != ['create', 'delete']:
        return False
    value = lambda key: plan.get('variables', {}).get(key, {}).get('value')
    region, environment = value('aws_region'), value('environment')
    if (not re.fullmatch(r'[0-9]{12}', account or '')
            or not re.fullmatch(r'[a-z]{2}(?:-gov)?-[a-z]+-[0-9]', region or '')
            or not re.fullmatch(r'[a-z][a-z0-9-]{0,23}', environment or '')
            or value('gitlab_webhook_enabled') is not True
            or value('gitlab_automation_table') != f'adp-{environment}-gitlab-automation'):
        return False

    def unknown(value):
        if isinstance(value, dict):
            return any(unknown(item) for item in value.values())
        if isinstance(value, list):
            return any(unknown(item) for item in value)
        return value not in (None, False)

    def item(name):
        rows = [row for row in plan['resource_changes'] if row['address'] == name]
        if len(rows) != 1:
            return None
        row = rows[0]
        if (row.get('mode') != 'managed' or row.get('type') != name.split('.')[0]
                or row.get('provider_name') != 'registry.terraform.io/hashicorp/aws'
                or row.get('module_address') is not None or row.get('deposed') is not None
                or row.get('previous_address') is not None or row['change'].get('importing')):
            return None
        return row['change']

    def retained(name):
        change = item(name)
        if (not change or change['actions'] != ['no-op'] or not change.get('before')
                or change['before'] != change.get('after') or unknown(change.get('after_unknown'))):
            return None
        return change['after']

    def references(name, field, target):
        rows = [row for row in plan.get('configuration', {}).get('root_module', {}).get('resources', [])
                if row['address'] == name.removesuffix('[0]')]
        if len(rows) != 1:
            return False
        owner = target.rsplit('.', 1)[0]
        expected = {target, owner, owner.removesuffix('[0]')}
        return set(rows[0].get('expressions', {}).get(field, {}).get('references', [])) == expected

    api = retained('aws_api_gateway_rest_api.webhook')
    role = retained('aws_iam_role.lambda_execution')
    if (not api or not role or api.get('name') != f'adp-{environment}-webhook-ingress'
            or api.get('execution_arn') != f"arn:aws:execute-api:{region}:{account}:{api.get('id')}"
            or not api.get('root_resource_id')
            or role.get('arn') != f'arn:aws:iam::{account}:role/adp-{environment}-webhook-lambda-role'):
        return False
    api_id = api['id']
    retained_routes = ('aws_api_gateway_resource.github', 'aws_api_gateway_method.post_github',
                       'aws_api_gateway_integration.github_webhook', 'aws_api_gateway_resource.agent',
                       'aws_api_gateway_resource.agent_trigger', 'aws_api_gateway_method.post_agent_trigger',
                       'aws_api_gateway_integration.agent_trigger', 'aws_api_gateway_rest_api_policy.webhook')
    for name in retained_routes:
        current = retained(name)
        if not current or current.get('rest_api_id') != api_id:
            return False
    # Also protect any additional installed routes, authorizers, or API controls.
    gitlab_routes = {'aws_api_gateway_resource.gitlab[0]', 'aws_api_gateway_method.post_gitlab[0]',
                     'aws_api_gateway_integration.gitlab_webhook[0]', 'aws_api_gateway_method_settings.throttle_gitlab[0]'}
    for row in plan['resource_changes']:
        if (row.get('mode') == 'managed' and row.get('type', '').startswith('aws_api_gateway_')
                and row['address'] not in gitlab_routes | {address, 'aws_api_gateway_stage.dev'}
                and retained(row['address']) is None):
            return False

    deployment, stage = item(address), item('aws_api_gateway_stage.dev')
    if not deployment or not stage or stage['actions'] != ['update']:
        return False
    old, new = deployment['before'], deployment.get('after') or {}
    old_stage, new_stage = stage.get('before') or {}, stage.get('after') or {}
    ignored = {'id', 'created_date', 'triggers'}
    old_fixed = {k: v for k, v in old.items() if k not in ignored}
    new_fixed = {k: v for k, v in new.items() if k not in ignored}
    if old_fixed.get('description') == '' and 'description' in new_fixed and new_fixed['description'] is None:
        # AWS reads an omitted description as ""; a replacement plans its
        # unconfigured optional argument as null. Accept only that exact
        # representation change, never clearing a configured description.
        definitions = [row for row in plan.get('configuration', {}).get('root_module', {}).get('resources', [])
                       if row.get('address') == address]
        if len(definitions) != 1 or 'description' in definitions[0].get('expressions', {}):
            return False
        old_fixed['description'] = None
    stage_unknown = stage.get('after_unknown') or {}
    if (old.get('rest_api_id') != api_id or new.get('rest_api_id') != api_id
            or old_fixed != new_fixed
            or unknown({k: v for k, v in (deployment.get('after_unknown') or {}).items() if k not in ignored})
            or old_stage.get('rest_api_id') != api_id or old_stage.get('stage_name') != environment
            or old_stage.get('deployment_id') != old.get('id')
            or {k: v for k, v in old_stage.items() if k != 'deployment_id'} != {k: v for k, v in new_stage.items() if k != 'deployment_id'}
            or stage_unknown.get('deployment_id') is not True
            or unknown({k: v for k, v in stage_unknown.items() if k != 'deployment_id'})
            or not references('aws_api_gateway_stage.dev', 'deployment_id', address + '.id')):
        return False
    old_triggers, new_triggers = old.get('triggers') or {}, new.get('triggers') or {}
    unknown_triggers = (deployment.get('after_unknown') or {}).get('triggers')
    if (set(old_triggers) != {'redeployment'} or not re.fullmatch(r'[a-f0-9]{40}', old_triggers['redeployment'])
            or set(new_triggers) - {'redeployment'}
            or not (unknown_triggers in (True, {'redeployment': True})
                    or re.fullmatch(r'[a-f0-9]{40}', new_triggers.get('redeployment') or ''))):
        return False

    additions = {}
    for name in gitlab_routes:
        change = item(name)
        if not change or change['actions'] not in (['create'], ['no-op']):
            return False
        if change['actions'] == ['no-op'] and retained(name) is None:
            return False
        additions[name] = change.get('after') or {}
        if additions[name].get('rest_api_id') != api_id:
            return False
    path = additions['aws_api_gateway_resource.gitlab[0]']
    method = additions['aws_api_gateway_method.post_gitlab[0]']
    integration = additions['aws_api_gateway_integration.gitlab_webhook[0]']
    throttle = additions['aws_api_gateway_method_settings.throttle_gitlab[0]']
    function = item('aws_lambda_function.gitlab_webhook[0]')
    target = (function or {}).get('after') or {}
    if (path.get('parent_id') != api['root_resource_id'] or path.get('path_part') != 'gitlab'
            or method.get('http_method') != 'POST' or method.get('authorization') != 'NONE'
            or integration.get('http_method') != 'POST' or integration.get('integration_http_method') != 'POST'
            or integration.get('type') != 'AWS_PROXY' or throttle.get('stage_name') != environment
            or throttle.get('method_path') != 'gitlab/POST'
            or not function or function['actions'] not in (['create'], ['no-op'], ['update'])
            or target.get('function_name') != f'adp-{environment}-gitlab-webhook'
            or target.get('role') != role['arn'] or target.get('handler') != 'handler.handler'):
        return False
    for name in ('aws_api_gateway_method.post_gitlab[0]', 'aws_api_gateway_integration.gitlab_webhook[0]'):
        if not references(name, 'resource_id', 'aws_api_gateway_resource.gitlab[0].id'):
            return False
        if path.get('id') and additions[name].get('resource_id') != path['id']:
            return False
    return references('aws_api_gateway_integration.gitlab_webhook[0]', 'uri', 'aws_lambda_function.gitlab_webhook[0].invoke_arn')


def routine(resource, module, account, plan):
    change = resource["change"]
    before, after = change.get("before") or {}, change.get("after") or {}
    order = change["actions"]
    address = resource["address"]
    if module == 'webhook-ingress' and gitlab_ingress_deployment(resource, plan, account):
        return True
    if module == "webhook-ingress" and retired_internal_key_mirror(resource, plan, account):
        return True
    if module == "agent-factory" and agent_factory_retirement(resource, plan, account):
        return True
    if module in ("gateway", "gateway-alb-wire", "gateway-final") and gateway_role_policy_consolidation(resource, plan, account):
        return True
    if module == "platform" and address == "null_resource.aggressive_packer_nodepool":
        # This marker has no destroy provisioner. Its delete-first replacement
        # only retires Terraform state; the create step reapplies the manifest.
        # Keep this exception tied to the exact marker and target cluster.
        old, new = before.get("triggers", {}), after.get("triggers", {})
        keys = {"manifest_sha", "cluster_name", "cluster_region"}
        return (resource.get("type") == "null_resource"
                and order == ["delete", "create"]
                and set(old) == set(new) == keys
                and old["cluster_name"] == new["cluster_name"]
                and old["cluster_region"] == new["cluster_region"]
                and bool(re.fullmatch(r"adp-(?:dev|staging|prod)-eks-cluster", old["cluster_name"]))
                and bool(re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", old["cluster_region"]))
                and all(re.fullmatch(r"[0-9a-f]{64}", value)
                        for value in (old["manifest_sha"], new["manifest_sha"])))
    if module in ("gateway", "gateway-alb-wire", "gateway-final"):
        if auto_mode_frontend_ingress_retirement(resource, plan, account):
            return True
        if retained_dispatch_repository(resource, plan, account):
            return True
        if address in ("module.lambda_authorizer[0].aws_lambda_layer_version.pyjwt",
                       "module.budget_lambda[0].aws_lambda_layer_version.psycopg2"):
            # A release publishes a new immutable version of the same layer.
            # Retain release versions so recovery can reuse their packages.
            fixed = ("layer_name", "compatible_runtimes", "compatible_architectures", "s3_bucket")
            return (order == ["create", "delete"] and after.get("skip_destroy") is True
                    and all(before.get(k) and before[k] == after.get(k) for k in fixed)
                    and before.get("s3_bucket") == f"adp-terraform-state-{account}"
                    and bool(re.fullmatch(r"adp-releases/sha256/[0-9a-f]{64}/(?:pyjwt-py313|psycopg2-py312)\.zip", after.get("s3_key", ""))))
        if address in ("null_resource.build_pyjwt_layer[0]", "null_resource.build_psycopg2_layer[0]"):
            # These have create-time build provisioners only; no destroy action
            # against AWS. In release mode the helper validates staged packages.
            old, new = before.get("triggers", {}), after.get("triggers", {})
            # Terraform reports replacements as create/delete when the
            # null_resource lifecycle can create the new marker first. These
            # markers have no destroy provisioner, so either ordering is safe;
            # the exact trigger contract below remains the security boundary.
            return (order in (["delete", "create"], ["create", "delete"])
                    and set(old) == set(new) == {"build_script", "layer_recipe", "state_bucket"}
                    and old["state_bucket"] == new["state_bucket"] == f"adp-terraform-state-{account}"
                    and all(re.fullmatch(r"[0-9a-f]{64}", new[k]) for k in ("build_script", "layer_recipe")))
        if address == "module.api_gateway[0].aws_api_gateway_deployment.main":
            return (order == ["create", "delete"] and bool(before.get("rest_api_id"))
                    and before["rest_api_id"] == after.get("rest_api_id"))
        if address == "module.budget_lambda[0].aws_lambda_permission.usage_tracker_s3":
            fixed = ("function_name", "action", "principal", "source_arn", "statement_id",
                     "principal_org_id", "event_source_token", "function_url_auth_type", "invoked_via_function_url")
            return (order in (["delete", "create"], ["create", "delete"])
                    and all(before.get(k) == after.get(k) for k in fixed)
                    # Older provider states store an omitted qualifier as "";
                    # newer plans use null. Both invoke the unqualified function.
                    and (before.get("qualifier") or None) == (after.get("qualifier") or None)
                    and before.get("principal") == "s3.amazonaws.com"
                    and before.get("action") == "lambda:InvokeFunction"
                    and bool(before.get("function_name")) and bool(before.get("source_arn"))
                    and not before.get("source_account") and after.get("source_account") == account
                    and bool(account))
    if module == "webhook-ingress" and address in (
            "null_resource.keda_scaledjob", "null_resource.agent_warm_pool", "null_resource.agent_image_prepull[0]"):
        old, new = before.get("triggers", {}), after.get("triggers", {})
        # The ScaledJob carrier uses create_before_destroy so Terraform skips
        # its destroy provisioner on replacement. The old delete/create order
        # could delete the live ScaledJob and is no longer a routine upgrade.
        expected = ["create", "delete"] if address == "null_resource.keda_scaledjob" else ["delete", "create"]
        return (
            order == expected
            and all(
                old.get(k) and old[k] == new.get(k)
                for k in ("namespace", "cluster_name", "cluster_region")
            )
            and set(old) == set(new)
            and set(new)
            <= {
                "namespace",
                "cluster_name",
                "cluster_region",
                "manifest_sha",
                "replicas",
            }
            and bool(old.get("manifest_sha"))
            and bool(new.get("manifest_sha"))
        )
    if (
        module == "webhook-ingress"
        and address == "terraform_data.worker_gateway_rollout[0]"
    ):
        # This carrier only runs the rollout script on create. The old marker
        # has no destroy provisioner, and protected authority stays disabled.
        # Repeated failed creates can leave a tainted marker and multiple
        # predecessors deposed. Retiring them only removes Terraform state.
        old, new = before.get("triggers_replace", {}), after.get("triggers_replace", {})
        variables = plan.get("variables", {})

        def value(name):
            return variables.get(name, {}).get("value")

        target_ok = (
            value("agent_authority_enabled") is False
            and value("environment") in ("dev", "staging", "prod")
            and value("eks_cluster_name") == f"adp-{value('environment')}-eks-cluster"
            and value("gateway_namespace") == "adp-gateway"
            and bool(re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", value("aws_region") or ""))
            and bool(re.fullmatch(r"[0-9]{12}", account or ""))
        )
        keys = {"configuration", "marker_version", "rollout_script"}
        old_valid = (
            set(old) == keys
            and old.get("marker_version") == "disabled"
            and all(
                re.fullmatch(r"[0-9a-f]{64}", old[k])
                for k in ("configuration", "rollout_script")
            )
        )
        if not (resource.get("type") == "terraform_data" and target_ok and old_valid):
            return False
        if resource.get("deposed") is not None:
            current = [
                item
                for item in plan["resource_changes"]
                if item["address"] == address and item.get("deposed") is None
            ]
            return (
                bool(re.fullmatch(r"[0-9a-f]{8}", resource["deposed"]))
                and order == ["delete"]
                and change.get("after") is None
                and len(current) == 1
                and current[0].get("action_reason") == "replace_because_tainted"
                and routine(current[0], module, account, plan)
                and old["rollout_script"]
                == current[0]["change"]["before"]["triggers_replace"]["rollout_script"]
            )
        return (
            order == ["create", "delete"]
            and set(new) == keys
            and new.get("marker_version") == "disabled"
            and (
                old["rollout_script"] == new["rollout_script"]
                or (old["rollout_script"], new["rollout_script"])
                in (WORKER_ROLLOUT_TIMEOUT_MIGRATION, WORKER_ROLLOUT_IDENTITY_MIGRATION)
            )
            and bool(re.fullmatch(r"[0-9a-f]{64}", new["configuration"]))
            and (
                (
                    old["configuration"] != new["configuration"]
                    and resource.get("action_reason") != "replace_because_tainted"
                )
                or (
                    resource.get("action_reason") == "replace_because_tainted"
                    and old["configuration"] == new["configuration"]
                )
                or (
                    (old['rollout_script'], new['rollout_script']) == WORKER_ROLLOUT_IDENTITY_MIGRATION
                    and old['configuration'] == new['configuration']
                    and resource.get('action_reason') == 'replace_because_cannot_update'
                )
            )
        )
    return False


def retained_operator_version(resource, plan, module, account):
    """Recognize operator-owned version migrations, never value deletion.

    The corresponding secret must remain managed with its identity and KMS key
    unchanged. Only recovery-window and tag metadata may change in this plan.
    """
    change = resource["change"]
    before = change.get("before") or {}
    names = {
        "github_app_id": "github-app/adp-agent-platform-id",
        "github_app_key": "github-app/adp-agent-platform-key",
        "marker_signing_key": "webhook-ingress/marker-signing-key",
        "webhook_secret": "webhook-ingress/github-webhook-secret",
        "gitlab_webhook_secret[0]": "gitlab-webhook-secret",
    }
    prefix = "aws_secretsmanager_secret_version."
    key = resource["address"][len(prefix):] if resource["address"].startswith(prefix) else ""
    environment = plan.get("variables", {}).get("environment", {}).get("value")
    if (module != "webhook-ingress"
            or key not in names or environment not in ("dev", "staging", "prod")
            or resource.get("type") != "aws_secretsmanager_secret_version"
            or change["actions"] != ["forget"] or change.get("after") is not None
            or not re.fullmatch(r"[0-9]{12}", account)):
        return False
    arn = before.get("secret_id", "")
    secret_name = f"adp/{environment}/{names[key]}"
    pattern = (r"arn:aws(?:-[a-z]+)*:secretsmanager:[a-z0-9-]+:" + account
               + r":secret:" + re.escape(secret_name) + r"-[A-Za-z0-9]{6}")
    if not re.fullmatch(pattern, arn) or before.get("arn") != arn or not before.get("version_id"):
        return False
    retained = [r for r in plan["resource_changes"]
                if r["address"] == "aws_secretsmanager_secret." + key
                and r.get("type") == "aws_secretsmanager_secret"]
    if len(retained) != 1:
        return False
    secret = retained[0]["change"]
    old, new = secret.get("before") or {}, secret.get("after") or {}
    permitted_metadata = {"recovery_window_in_days", "tags", "tags_all"}
    return (secret["actions"] in (["no-op"], ["update"])
            and (secret["actions"] != ["no-op"] or old == new)
            and (secret["actions"] == ["no-op"] or any(
                old.get(field) != new.get(field) for field in permitted_metadata))
            and old.get("arn") == new.get("arn") == arn
            and old.get("name") == new.get("name") == secret_name
            and all(old.get(field) == new.get(field)
                    for field in set(old) | set(new) if field not in permitted_metadata))


def evals_namespace_forget(resource):
    """Only #7651's state-only removal of the duplicate namespace owner."""
    change = resource["change"]
    before = change.get("before") or {}
    metadata = before.get("metadata") or []
    return (resource.get("address") == "kubernetes_namespace.gateway_evals"
            and resource.get("mode") == "managed"
            and resource.get("type") == "kubernetes_namespace"
            and resource.get("deposed") is None
            and change["actions"] == ["forget"] and change.get("after") is None
            and before.get("id") == "adp-gateway-evals"
            and len(metadata) == 1 and metadata[0].get("name") == "adp-gateway-evals"
            and isinstance(metadata[0].get("uid"), str) and bool(metadata[0]["uid"]))


def namespace_target(plan, account):
    values = plan.get("variables", {})
    environment = values.get("environment", {}).get("value")
    region = values.get("aws_region", {}).get("value")
    if (environment not in ("dev", "staging", "prod")
            or not re.fullmatch(r"[0-9]{12}", account or "")
            or not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", region or "")):
        raise ValueError("Invalid namespace migration target")
    return environment, region


def read_namespace_owner(plan, account):
    """Read the platform state after its apply, without exposing its contents."""
    environment, region = namespace_target(plan, account)
    result = subprocess.run([
        "aws", "s3", "cp",
        f"s3://adp-terraform-state-{account}/{environment}/platform/terraform.tfstate",
        "-", "--region", region, "--only-show-errors",
    ], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise ValueError("Cannot read platform namespace ownership")
    return json.loads(result.stdout)


def platform_owns_evals_namespace(resource, plan, account, state):
    if not evals_namespace_forget(resource) or not isinstance(state, dict):
        return False
    environment, region = namespace_target(plan, account)

    def owned(kind, name):
        matches = [r for r in state.get("resources", [])
                   if r.get("mode") == "managed" and r.get("module") == "module.eks"
                   and r.get("type") == kind and r.get("name") == name]
        if len(matches) != 1:
            return {}
        instances = matches[0].get("instances", [])
        if len(instances) != 1 or instances[0].get("deposed") is not None:
            return {}
        return instances[0].get("attributes") or {}

    cluster = owned("aws_eks_cluster", "main")
    namespace = owned("kubernetes_namespace", "gateway_evals")
    metadata = namespace.get("metadata") or []
    return (cluster.get("name") == f"adp-{environment}-eks-cluster"
            and bool(re.fullmatch(
                rf"arn:aws(?:-[a-z]+)*:eks:{region}:{account}:cluster/adp-{environment}-eks-cluster",
                cluster.get("arn", "")))
            and namespace.get("id") == "adp-gateway-evals"
            and len(metadata) == 1 and metadata[0].get("name") == "adp-gateway-evals"
            and metadata[0].get("uid") == resource["change"]["before"]["metadata"][0]["uid"])


def protected_change(resource):
    change = resource["change"]
    before, after = change.get("before"), change.get("after")
    if not before or change["actions"] in (["no-op"], ["read"]):
        return False
    kind = resource.get("type", "")
    # Ordinary code upgrades never destroy durable infrastructure or account
    # logging/scanning singletons, even with --confirm-destructive. Ownership
    # transfers must retain the live resource in a separate reviewed migration.
    if kind in ("aws_eks_cluster", "aws_iam_openid_connect_provider",
                "aws_db_instance", "aws_rds_cluster", "aws_ecr_repository",
                "aws_ecr_registry_scanning_configuration",
                "aws_bedrock_model_invocation_logging_configuration"):
        return bool(set(change["actions"]) & {"delete", "forget"})
    if kind in ("aws_secretsmanager_secret", "aws_secretsmanager_secret_version"):
        keys = ("name", "secret_id", "secret_string", "secret_binary")
        return after is None or any(before.get(k) != after.get(k) for k in keys)
    if kind == "aws_dynamodb_table_item":
        item = before.get("item", "")
        if any(key in item for key in ("github_installation_id", "org_installation")):
            return before.get("item") != (after or {}).get("item")
    if kind == "aws_dynamodb_table" and "identity" in before.get("name", ""):
        return "delete" in change["actions"] or "forget" in change["actions"]
    return False


def worker_migration_plan(plan, module, account, migration):
    """Authorize only the drained, qualified cutover's known webhook changes."""
    if not migration or module != 'webhook-ingress':
        return False
    values = {k: v.get('value') for k, v in plan.get('variables', {}).items()}
    return (migration.get('account') == account
            and migration.get('region') == values.get('aws_region')
            and migration.get('environment') == values.get('environment')
            and migration.get('phase') in ('drained', 'configured', 'verified', 'admitting')
            and values.get('eks_cluster_name') == f"adp-{migration['environment']}-eks-cluster"
            and values.get('gateway_namespace') == 'adp-gateway'
            and values.get('agent_image') == migration.get('worker_image')
            and values.get('agent_authority_worker_image_digests') == [migration['worker_image'].split('@')[1]]
            and all(values.get(k) is True for k in (
                'agent_authority_prepared', 'agent_authority_enabled', 'agent_authority_runtime_ready',
                'agent_authority_legacy_workers_drained', 'agent_task_source_isolation_confirmed',
                'agent_legacy_worker_admin_retired'))
            and values.get('agent_worker_admission_paused') is (migration['phase'] != 'admitting'))


def worker_installation_plan(plan, module, account, installation):
    """Only the target-bound installer's drained startup may change admission."""
    if not installation or module != 'webhook-ingress':
        return False
    values = {k: v.get('value') for k, v in plan.get('variables', {}).items()}
    if not (installation.get('schema') == 1 and installation.get('mode') == 'automatic-installation'
            and installation.get('account') == account
            and installation.get('region') == values.get('aws_region')
            and installation.get('environment') == values.get('environment')
            and installation.get('phase') in ('prepared', 'configured', 'verified', 'admitting', 'ready', 'maintenance')
            and (installation.get('pause_started') is True or installation.get('fresh') is True)
            and values.get('eks_cluster_name') == f"adp-{installation['environment']}-eks-cluster"
            and values.get('gateway_namespace') == 'adp-gateway'
            and values.get('agent_image') == installation.get('worker_image')
            and isinstance(installation.get('worker_image'), str) and '@sha256:' in installation['worker_image']
            and values.get('agent_authority_worker_image_digests') == [installation['worker_image'].split('@')[1]]):
        return False
    task = installation.get('human_tasks', {})
    if task and values.get('internal_human_tasks_enabled') is not task.get('declared_selection', task.get('selected')):
        return False
    if task.get('selected'):
        task_ready = task.get('phase') in ('admitting', 'ready')
        original = task.get('original_webhook', {})
        if not (values.get('internal_human_tasks_enabled') is True
                and values.get('internal_human_tasks_admission_ready') is task_ready
                and values.get('task_api_admission_enabled', False) is original.get('task_api_admission_enabled', False)
                and values.get('task_api_human_enabled', False) is original.get('task_api_human_enabled', False)):
            return False
        if task.get('phase') in ('prepared', 'admitting', 'ready'):
            if not (values.get('internal_task_artifact_bucket_name') == task.get('bindings', {}).get('bucket')
                    and values.get('task_api_worker_enabled') is True and values.get('task_api_recovery_enabled') is True):
                return False
        if task_ready and (installation['phase'] != 'ready' or not task.get('runtime_checks')
                           or task.get('model_proof', {}).get('status') != 'ready'):
            return False
    if installation['phase'] == 'prepared':
        return values.get('agent_worker_admission_paused') is True
    completed = installation['phase'] in ('admitting', 'ready', 'maintenance')
    expected_pause = not completed or installation.get('initial_mode') == 'maintenance'
    return (all(values.get(k) is True for k in ('agent_authority_prepared', 'agent_authority_enabled',
                'agent_authority_legacy_workers_drained', 'agent_legacy_worker_admin_retired'))
            and values.get('agent_task_source_isolation_confirmed') is installation.get('customer_source_enabled', False)
            and values.get('agent_authority_runtime_ready') is completed
            and values.get('agent_worker_admission_paused') is expected_pause)


def migration_rollout(resource, authorized):
    if not authorized or resource.get('address') != 'terraform_data.worker_gateway_rollout[0]':
        return False
    change = resource['change']
    before = (change.get('before') or {}).get('triggers_replace', {})
    after = (change.get('after') or {}).get('triggers_replace', {})
    # This carrier has no destroy provisioner. No resource other than this
    # marker gains a replacement exception from the migration receipt.
    return (resource.get('type') == 'terraform_data' and resource.get('deposed') is None
            and change['actions'] in (['delete', 'create'], ['create', 'delete'])
            and set(before) == set(after) == {'configuration', 'marker_version', 'rollout_script'}
            and after.get('rollout_script') == WORKER_ROLLOUT_IDENTITY_MIGRATION[1]
            and isinstance(after.get('marker_version'), str) and after['marker_version'] != 'disabled'
            and bool(after['marker_version'])
            and bool(re.fullmatch('[0-9a-f]{64}', after.get('configuration', ''))))


def evaluate(plan, module, account, migration=None, chat_retirement=None, platform_state=None, installation=None):
    actions.deletions(plan)
    allowed, blocked, protected = [], [], []
    cutover = worker_migration_plan(plan, module, account, migration) or worker_installation_plan(plan, module, account, installation)
    if installation is not None and module == 'webhook-ingress' and not worker_installation_plan(plan, module, account, installation):
        protected.append('automatic worker installation bindings')
    if (module == 'webhook-ingress' and plan.get('variables', {}).get('agent_legacy_upgrade_role_arn', {}).get('value')
            and not legacy_worker_upgrade(plan, account)):
        protected.append('legacy worker identity preservation')
    for resource in plan["resource_changes"]:
        if (module in ('gateway', 'gateway-alb-wire', 'gateway-final')
                and resource['address'].startswith('module.api_gateway[0].')
                and resource.get('type') in ('aws_security_group', 'aws_security_group_rule',
                                             'aws_vpc_security_group_ingress_rule', 'aws_vpc_security_group_egress_rule')
                and set(resource['change']['actions']) & {'delete', 'forget'}
                and not auto_mode_frontend_ingress_retirement(resource, plan, account)):
            # An ownership mismatch is not a general destructive override.
            protected.append(resource['address'])
        if module == 'webhook-ingress' and resource['address'] == 'terraform_data.worker_security_rollout':
            change = resource['change']
            before = (change.get('before') or {}).get('input') or {}
            after = (change.get('after') or {}).get('input') or {}
            # No destructive override can silently pause a serving deployment
            # or downgrade active protected identities as part of a code update.
            authorized_pause = cutover and after.get('paused') is True
            if (before.get('paused') is False and after.get('paused') is not False and not authorized_pause
                    or before.get('active') is True and after.get('active') is not True):
                protected.append(resource['address'])
        retained_version = retained_operator_version(resource, plan, module, account)
        if protected_change(resource) and not retained_version:
            protected.append(resource["address"])
        if set(resource["change"]["actions"]) & {"delete", "forget"}:
            (allowed if retained_version or migration_rollout(resource, cutover)
             or (module == "agent-factory" and platform_owns_evals_namespace(resource, plan, account, platform_state))
             or (module == 'agent-factory' and chat.permitted_deletion(resource, plan, account, chat_retirement))
             or routine(resource, module, account, plan) else blocked).append(resource["address"])
    return {"routine": allowed, "blocked": blocked, "protected": protected}


if __name__ == "__main__":
    try:
        migration = None
        installation = None
        chat_retirement = None
        if os.environ.get('ADP_CHAT_RETIREMENT_DIR'):
            chat_retirement = json.loads((Path(os.environ['ADP_CHAT_RETIREMENT_DIR']) / 'chat-retirement.json').read_text())
        if os.environ.get('ADP_WORKER_MIGRATION_EVIDENCE') and os.environ.get('UPGRADE_RUN_DIR'):
            migration = json.loads((Path(os.environ['UPGRADE_RUN_DIR']) / 'worker-migration.json').read_text())
        if os.environ.get('ADP_WORKER_INSTALLATION_DIR'):
            installation = json.loads((Path(os.environ['ADP_WORKER_INSTALLATION_DIR']) / 'worker-installation.json').read_text())
            source = subprocess.check_output(['git', '-C', str(Path(__file__).resolve().parents[2]), 'rev-parse', 'HEAD'], text=True).strip()
            if installation.get('source_sha') != source:
                raise ValueError('Worker installation source changed')
        plan = json.loads(Path(sys.argv[1]).read_text())
        actions.deletions(plan)
        platform_state = None
        if sys.argv[2] == "agent-factory" and any(evals_namespace_forget(r) for r in plan["resource_changes"]):
            platform_state = read_namespace_owner(plan, sys.argv[3])
        result = evaluate(plan, sys.argv[2], sys.argv[3], migration, chat_retirement, platform_state, installation)
        if result["protected"]:
            sys.exit("Upgrade would change protected infrastructure, account settings, credentials, worker admission or installation mappings: " + ", ".join(result["protected"]))
        for address in result["routine"]:
            print("Routine deployment replacement: " + address, file=sys.stderr)
        print("\n".join(result["blocked"]))
    except (ValueError, KeyError, TypeError, OSError, IndexError, subprocess.TimeoutExpired):
        sys.exit("Cannot validate Terraform upgrade plan")
