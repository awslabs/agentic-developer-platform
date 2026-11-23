# Shared operation authority

This app-owned child module defines Superplane producer/worker registration,
Gateway queue and database-read permissions, and namespaced runtime metadata
RBAC. The protected webhook Terraform owner composes it with explicit inputs.
The registry, Gateway role, shared cluster and shared state keep their owners.

Every configured native binding sets `current_identity_enforced: true`. The
owner supplies this mandatory setting after Terraform's typed input conversion,
so it cannot be discarded as an extra input field or disabled by callers. The
published binding revision hashes the same complete payload sent to Gateway.
Empty/default installations still publish no binding or additional authority.

Producer readiness also needs `dynamodb:DescribeTable` on the existing shared
authority table. The shared root passes its exact ARN into the app-owned Gateway
policy. This grants no table data access, mutation or ownership of that table.

The shared root contains six whole-resource `moved` blocks, including indexed
instances. Existing names, registration documents, backend keys, trust and
permission scopes remain unchanged. Review the saved plan before applying;
source relocation does not establish that any live state has migrated. No
registration replay or resource replacement is expected from relocation.

The registration command lives in `scripts/`; its former webhook path is a
compatibility wrapper. Run `terraform init -backend=false` and `terraform test`
for the mocked authority checks. The shared root separately tests Gateway
configuration composition, and the existing registration tests exercise this
canonical command against a mocked AWS service.

For original issue-agent execution, the existing API producer additionally needs
`credential:assume-role`. The canonical registration command upgrades only its
exact active legacy producer row, preserving the unchanged worker. `--check`
reports `upgrade-required` without writing. Revoked, foreign, partial or altered
pairs are refused. The transaction conditions every maintained predecessor
attribute and changes only the producer scope set and registration revision.
The selected installation operator needs `dynamodb:UpdateItem` and
`dynamodb:ConditionCheckItem` on the existing registry table for this transition;
runtime roles receive no registry write permission. The script digest triggers
Terraform reconciliation through the original shared webhook backend. Review the
saved plan and use that existing operator; do not replace rows manually.

The app control-plane producer policy separately permits the exact Gateway POST
`controller-execution/issue-admission` and `credential-assume-role` routes. The
ordinary broker still verifies the original issue run, Pod proof, Product owner
and current connection access. Registry capability alone grants no credentials.
