# Optional customer tools installation

`installer.py` prepares Browser, Web Search and Web Answer against an existing
ADP gateway. This is a separate owner installation path. The existing protected
tools deployment and native qualification workflows remain the release path.
Successful installation reports **prepared**, with `qualification_status:
not_run`. It does not grant organization access, consent, execute paid tools,
write qualified release parameters, or establish Browser/Search/Answer acceptance.

Follow the [agent deployment guide](../../docs/adp-platform-deployment/deploy-with-agent.md)
for target confirmation and source selection. Use a clean, reviewed checkout
containing this installer. Do not copy the bundled tools environment overlays:
they are not portable customer inputs.

## Customer inputs

Create a private JSON file outside the checkout. These fictional references
illustrate the schema; replace them with the existing deployment's actual values.
The backend bucket/key pairs must be the original tools states, including after
an interrupted installation. An empty state is established by a successful exact
S3 key inventory, never by ignoring a failed state read.

```json
{
  "version": 1,
  "aws_profile": "customer",
  "account": "000000000000",
  "region": "us-east-1",
  "environment": "dev",
  "source_revision": "0000000000000000000000000000000000000000",
  "deployment_verifier_role_arn": "arn:aws:iam::000000000000:role/example-deployment-operator",
  "backends": {
    "bootstrap": {
      "bucket": "example-tools-state",
      "key": "tools/bootstrap/dev.tfstate",
      "region": "us-east-1",
      "encrypt": true,
      "use_lockfile": true
    },
    "shared": {
      "bucket": "example-tools-state",
      "key": "tools/agentcore/shared/dev.tfstate",
      "region": "us-east-1",
      "encrypt": true,
      "use_lockfile": true
    },
    "platform": {
      "bucket": "example-tools-state",
      "key": "tools/platform/dev.tfstate",
      "region": "us-east-1",
      "encrypt": true,
      "use_lockfile": true
    }
  },
  "core": {
    "cluster": "example-cluster",
    "oidc_provider_arn": "arn:aws:iam::000000000000:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/EXAMPLE",
    "rest_api_id": "example123",
    "api_stage": "dev",
    "browser_namespace": "adp-tools"
  },
  "repositories": {
    "lambda": "example-shared-tools",
    "browser": "example-tools-browser",
    "create": true
  },
  "runtime": {
    "browser_session_seconds": 600,
    "browser_admission": false,
    "search_admission": false
  }
}
```

Supply the reviewed checkout's actual full commit as `source_revision`. The
installer requires us-east-1 because the selected Web Answer connector is
available there. `runtime` selects provider admission under the owner's existing
authority; enabling it does not create a tenant permission or a native test
approval. False leaves admission closed. Web Answer's connector is provisioned
when Search admission is selected. Browser admission is applied only after the
facade and gateway are connected. Code Interpreter remains disabled.

Existing core prerequisites are an active EKS cluster and OIDC provider, the
gateway namespace and selected Browser namespace, the real REST API/stage and
Task authority routes, the gateway's API invoke URL parameter, the retained
facade/reconciler roles, and the explicitly selected deployment operator role. The
installer does not create or adopt those core resources. Each S3 backend must
already be versioned and locked. Use `dynamodb_table` with its original name
instead of `use_lockfile` when that is the existing backend configuration.

`deployment_verifier_role_arn` must identify the active profile's assumed role.
The installer verifies its exact STS session ARN/UserId against IAM GetRole's
ARN/RoleId before proceeding. It passes this as the release root's primary
verifier and does not create or use another connection role. Preserve
`gateway_primary_verifier_role_arn` in subsequent customer release inputs. When
that override is omitted, the existing maintenance default remains
`ADP-Agent-<environment>-platform`. IAM gateway admission still requires the
facade's signed assertion, including discovery; it does not authorize native
tests, tenant access or KMS signing by the operator.

Set `repositories.create` only when the original bootstrap state owns or will
own the two new shared repositories. False reuses external repositories without
importing them. Both must use immutable tags. The facade repository remains in
its canonical bootstrap address. IAM prerequisites appear in the fresh plans;
temporary operator grants never belong in these states.

## Plan, install and resume

```bash
python3 modules/tools/installer.py validate --config /private/tools-install.json

python3 modules/tools/installer.py plan \
  --config /private/tools-install.json \
  --work-dir /private/tools-install-operation \
  --stage foundation

# Within the confirmed installation authority:
python3 modules/tools/installer.py install \
  --config /private/tools-install.json \
  --work-dir /private/tools-install-operation
```

`plan` reads the confirmed profile and original backends but does not apply,
publish images, or call paid tools. Later executable stages can be inspected
with `--stage shared`, `gateway`, or `targets` once their real prerequisites
exist. There is no saved-plan apply interface. Installation validates fresh
plans immediately before applying each stage:

1. Foundation, reusing the core facade role and preserving any actual existing
   gateway/provider grants.
2. Immutable shared and facade images through the bootstrap-owned CodeBuild
   projects, and the source-hashed interceptor through its existing publisher.
3. Shared runtime in its original state, then a fresh foundation plan binding
   the actual provider roles and signing keys.
4. First-create only the gateway, read back its actual identity, then make a
   fresh full target/resource-policy plan and bind its actual ARN in bootstrap.
5. Prepare the five named facade objects and update only the three existing
   gateway tools configuration fields. Roll the workloads, then apply the
   explicitly selected runtime admission.

The first gateway plan is intentionally targeted. All subsequent target and
foundation plans are full plans. Replacements, deletions, imports/moves,
unrelated mutations, unknown gateway authority and caller-supplied gateway IDs
are refused. Existing out-of-state objects require ownership reconciliation;
the installer does not force adoption.

Resume with the same command, configuration and operation directory. Every
attempt receives new plan files and preserves before/after state snapshots,
lineages and serials. A partial apply retains its original state. Completed
source images are reused, including one image from a partially completed shared
build. A lost build-start response is reconciled by its unique original source
location; an ambiguous result stops without starting another job. An interrupted
interceptor publication with no verifiable live alias stops with its original
operation journal for owner reconciliation. Fix the cause and review actual
state before starting a new operation with a new source revision.

### Browser rejected during its first create

A Browser Deployment rejected by the namespace's restricted PodSecurity policy
can exist without any Pods while Terraform marks its failed create as tainted.
Use the fixed source with RuntimeDefault seccomp, dropped capabilities and no
privilege escalation. The shared module pins Kubernetes provider `~> 3.2.1`:
this includes the upstream fix for all-null resource identities left by failed
creates. The three existing Kubernetes addresses remain unchanged.
If this checkout still locks Kubernetes 2.x, initialization preserves a private
copy of that dependency lock and replaces only its obsolete Kubernetes selection.
Normal Terraform initialization resolves the new version and checksums; other
provider selections and the original backend/state remain in place.

The installer supports an explicit, state-only recovery for this case:

```bash
python3 modules/tools/installer.py install \
  --config /private/tools-fixed-source.json \
  --work-dir /private/tools-recovery-operation \
  --recover-failed-browser /private/failed-browser-review.json
```

Prepare and review the private recovery input from the original failed journal
and current Kubernetes reads. Its exact fields are `version: 1`, the absolute
`original_stage_directory` (`attempt-…/shared-…`), `files_sha256`, and `live`.
The file hashes bind `config.json` in the original operation directory,
`deployment-verifier.private.json` in its attempt directory, and these original
stage files: `backend.json`, `before.private.json`, `after.private.json`,
`variables.tfvars.json`, `plan.tfplan`, `plan.private.json`, and `review.json`.
`live` contains the actual Deployment `uid`, `generation: 1`, and `spec_sha256`;
the last is SHA-256 of its JSON `spec`, sorted keys, compact separators, and one
trailing newline. Do not modify the original journals or supply saved plans to
the installer.

Recovery requires the unchanged original backend/account/operator, an original
create-only plan with no prior Browser, exactly one tainted Browser, its reviewed
UID/spec, zero Pods and the original ReplicaSet's PodSecurity rejection. A fresh
plan must show only that expected taint replacement. The installer then runs
native Terraform untaint on that one address, checks that only its taint and the
state serial changed, and generates a new plan through the unchanged no-delete
gate. It never applies the replacement preview, edits raw state, imports a
resource, or relaxes namespace security. The Deployment UID is retained.

The operation records `failed-browser-state-recovery.private.json` before the
state write. An interrupted recovery is not replayed automatically. Reconcile
that receipt and the original backend first; after a verified successful state
recovery, subsequent retries omit the recovery flag and use the ordinary fresh
plan path. The successful recovery journal retains the Deployment UID for every
subsequent fresh-plan and immediate pre-apply identity check. Any healthy
workload, extra taint, changed ownership or different
failure requires separate owner reconciliation.

Private `prepared.private.json` and attempt evidence contain actual target
references. Do not publish them. The optional `ADP_TOOLS_PREPARED_BINDINGS` facade
input reads those private installation bindings without writing or pretending
to be qualified SSM release outputs. Without that input the existing facade
maintenance preconditions and release configuration are unchanged.

## Verify the selected behavior

After preparation, run the existing protected release verification against
these actual resources with the target's real source, native approval and owned
fixture inputs. Do not repoint a shared protected environment from another
account. Search smoke alone does not prove Browser or Answers. Verify discovery,
an actual Search result, an Answer with citations, and the Browser lifecycle at
their authorized scopes, followed by owned cleanup. Organization enablement
and user consent remain ordinary product access requirements.

This owner entrypoint is explicit; the public release launcher does not yet
select it automatically. It does not change protected workflow target selection.
