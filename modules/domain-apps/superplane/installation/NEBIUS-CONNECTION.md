# One Nebius connection on the installed SkyPilot service

The maintained `installation.nebius_connection` command projects a compute
service-account JSON file into the existing SkyPilot backend. It uses SkyPilot's
standard `~/.nebius/credentials.json` and `NEBIUS_TENANT_ID.txt`, pins one tenant and
project in the existing bootstrap configuration, and preserves the AWS provider
configuration. Only the backend mounts the Secret. The model agent, API and
transport sidecar receive no private key.

This deliberately supports **one configured Nebius connection per installation**.
It does not isolate arbitrary users' Nebius accounts. The original agent's normal
workspace, plan, provider-credential consent and execution checks still govern
launches. Installing credentials does not add a Nebius execution profile or make
the current AWS-only execution API support Nebius. Provider inventory, hybrid join
and cleanup must be validated before claiming an end-to-end deployment.

Use an authorized Nebius service-account key file, not an Object Storage access
key/secret pair. The official [headless CLI guide](https://docs.nebius.com/cli/no-browser)
describes generating this file with `nebius iam auth-public-key generate`.
The setup parses a real RSA private key and checks the SDK's JWT/RS256 structure.
Authentication is a separate live read-only check; parsing is not permission proof.

## Store and select the connection

Use the existing owner CLI or Settings Credentials UI to store the file in ADP.
For example, with private paths and identifiers supplied by the owner:

```sh
adp credential add --service nebius --type config_file \
  --value-file "$PRIVATE_CREDENTIAL_FILE" --label "$CONNECTION_LABEL" \
  --nebius-tenant-id "$NEBIUS_TENANT_ID" --operation-id "$CREDENTIAL_ID"
```

Keep the returned credential UUID. Grant agent consent using the existing owner
control when the original agent needs to use this connection; storing a file does
not create that consent. Never put keys or the JSON contents in an issue, shell
argument or agent prompt.

Create a private connection JSON containing only `credential_id`, `tenant_id` and
`project_id`. The tenant/project IDs are actual provider IDs, not display names.
The authorized operator supplies an explicit kubeconfig for the existing ADP
management cluster. A fixed Secret name prevents silently adding a second
connection; a foreign installation or different credential binding is refused.

## Plan and apply

Use Python 3.12 with this installer's [requirements.txt](requirements.txt),
including `cryptography` for RSA service-account key validation. This installer
environment is separate from the pinned native credential host runtime.
Run from this Superplane module using those installed dependencies:

```sh
python -m installation.nebius_connection --kubeconfig "$MANAGEMENT_KUBECONFIG" \
  --environment "$INSTALLATION_ENVIRONMENT" --namespace skypilot \
  --connection "$PRIVATE_CONNECTION_JSON" --plan "$PRIVATE_PLAN"
```

Review the saved plan and its printed SHA256. It contains the existing target,
installation ownership, before/after manifests and credential references, never
private material. Run while SkyPilot has no active provisioning requests: applying
the connection restarts its single backend to load the new configuration. Do not
overlap another installation or release operation. Every resource update retains
the observed Kubernetes resourceVersion; changed state requires a fresh plan.
When the installation requires its shared maintenance lock, the existing owner
installer holds that lock around this setup command. The helper's local receipt
lock does not replace it. In the native delivery case, the outer authorized
operator retains that responsibility; the isolated recipient receives only its
explicit Kubernetes transport and never regains ambient AWS credentials.

For an already available owner-private file:

```sh
python -m installation.nebius_connection --kubeconfig "$MANAGEMENT_KUBECONFIG" \
  --environment "$INSTALLATION_ENVIRONMENT" \
  --namespace skypilot --connection "$PRIVATE_CONNECTION_JSON" --plan "$PRIVATE_PLAN" \
  --apply --approved-plan-sha256 "$REVIEWED_PLAN_SHA256" \
  --credentials-file "$PRIVATE_CREDENTIAL_FILE"
```

For a file stored only in ADP, use the **existing native credential delivery**.
It requires its normal native-host setup, current owner/tool/credential consent,
and approval of the exact command. It decrypts into an unlinked private file
descriptor, exposed only to that command as `ADP_CREDENTIAL_FILE`:

```sh
adp credential use --credential-id "$CREDENTIAL_ID" --service nebius \
  --label "$CONNECTION_LABEL" --operation materialize --use-seconds 900 \
  --cwd "$SUPERPLANE_MODULE" -- \
  "$INSTALLER_PYTHON" -m installation.nebius_connection \
  --kubectl "$KUBECTL_ABSOLUTE_PATH" --kubeconfig "$PRIVATE_EXPLICIT_KUBECONFIG" \
  --environment "$INSTALLATION_ENVIRONMENT" \
  --namespace skypilot --connection "$PRIVATE_CONNECTION_JSON" --plan "$PRIVATE_PLAN" \
  --apply --approved-plan-sha256 "$REVIEWED_PLAN_SHA256"
```

The native recipient intentionally has no ambient AWS credentials. Supply an
explicit, still-valid Kubernetes authentication context issued by the authorized
installation operator; do not restore ambient AWS credentials or change native
approval gates. The interpreter and kubectl paths must be absolute. A native
delivery refusal does not authorize a raw-read fallback.

The source file is never written into the plan, process arguments or receipts.
Secret bytes go to Kubernetes on stdin. The resulting read-only service Secret
persists for the configured connection; native local-file cleanup does not revoke
that provider key or remove the installed projection. The owner must revoke the
key and remove its service projection when retiring the connection. This is an
explicit installed-provider credential, not a per-operation delivery lease.

## Verify and retain the configuration

After rollout, run:

```sh
python -m installation.nebius_connection --kubeconfig "$MANAGEMENT_KUBECONFIG" \
  --environment "$INSTALLATION_ENVIRONMENT" \
  --namespace skypilot --connection "$PRIVATE_CONNECTION_JSON" --plan "$PRIVATE_PLAN" \
  --verify
```

Verification checks the configured tenant/project, calls the SDK's real compute
credential check, and reads the exact project and its parent tenant. It launches
no nodes. A projected Secret, a ready pod and successful provider authentication
are distinct results. Failure output omits credential and provider response text.

Successful apply writes the same three nonsecret fields under `nebius_connection`
in the supplied private installation environment file. Its previous digest is
part of the reviewed plan; concurrent environment changes are refused. The normal
renderer then retains the same backend-only mount and project configuration. It expects
the Secret supplied by this setup command; it does not retrieve user vault keys.
The original private plan permits review of partial effects after an interrupted
apply. Inspect those exact resources and make a fresh plan; never create another
connection or launch a GPU to hide a failed setup.

Reapplying the same stored key is supported. Replacing its bytes under the same
credential UUID is refused: rotation needs an explicit backend reload so a fresh
verification subprocess cannot hide a cached old key in the running server.
Verification also compares the mounted file to the installed Secret before
making provider calls.
