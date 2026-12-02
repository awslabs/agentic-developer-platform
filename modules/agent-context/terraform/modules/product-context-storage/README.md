# Product Context storage policy ownership

By default this module retains its native Gateway broker inline policy.
Existing state addresses move to `aws_iam_role_policy.gateway_broker[0]`
without replacing the policy. Storage remains disabled by default in the root.

For a Gateway role at its inline/attachment quota, the existing Gateway data
managed policy can own the exact broker grants instead:

1. In Gateway configuration, set `product_context_storage_session_role_arn` to
   the exact session role ARN (`<context name_prefix>-context-product-session`).
   Review the rendered policy against live state, preserving all other grants.
   Apply/verify this managed-policy update first. No new attachment is needed.
2. In Context configuration, set
   `product_context_storage_manage_gateway_broker_policy = false` and
   `product_context_storage_enabled = true`. Plan against refreshed state.
   On an existing installation, removing the inline broker is safe only after
   the equivalent managed grant has been verified. On a new installation,
   only the session role/policy and key/alias need creation.
3. Verify native scoped storage access and ConfigMap bindings before ingestion.
   Keep `product_context_deny_gateway_direct_access` unchanged; its final
   cutover has separate runtime and acceptance requirements.

Gateway owns its managed policy in Gateway state; Context owns the session
role/policy and keys in Context state. Do not import a policy into both states,
apply a stale create plan after external provisioning, or use this change to
consolidate unrelated policies. External IAM provisioning requires exact
source-matched documents, subsequent imports/refresh, and a reviewed new plan.

The two broker statements preserve the native action/resource semantics;
Gateway adds unique Sids for its consolidated document. The metadata grant is
scoped to this account/region's KMS keys. Product isolation continues to rely
on the session role trust, principal tags, source identity and per-request
session policy; no direct object-access grant is added to Gateway.

Quota tests preserve the 1,024-character growth reserve for default grants.
Opting into storage may consume up to 512 characters of the data policy's
reserve (all-feature fixture: 5,490 / 6,144); identity/agents retain 1,024.
Terraform also rejects any rendered managed policy above the hard IAM limit.

The trust policy evaluates each STS action with its supported condition keys.
`sts:AssumeRole` requires both Product ownership tags and the exact
`knowledge-ingestion` source identity. `sts:TagSession` keeps the ownership tag
checks but cannot test `sts:SourceIdentity`; `sts:SetSourceIdentity` keeps the
audit identity check but cannot test `aws:RequestTag` or `aws:TagKeys`. All three
statements retain the same Gateway principal. Assumption still requires every
original condition; the split does not grant an untagged session.
