# Protected runner identity

GitHub runners do not include the worker-only `adp-cred` CLI. Publication,
collection observations, timed operating observations and cleanup use the
existing `source_credentials.py` adapter with GitHub OIDC. Private workstation
commands continue to use the selected ADP connection.

Configure the existing `adp-devlake-publisher`, `adp-devlake-campaign` and
`adp-devlake-finalizer` environments for the default branch, with no reviewer
wait on scheduled cleanup. Keep the role trust restricted to its exact
repository and protected environment. This configuration does not qualify a
deployment or authorize deletion.

Each environment supplies `ADP_DEVLAKE_ACCOUNT`, `ADP_DEVLAKE_REGION` and a
private `ADP_DEVLAKE_SOURCE_ROLES` JSON object mapping selected connection labels
to exact role ARNs. Use the labels already present in the private source and
finalizer configuration. Include only roles needed by that environment.

- Publication, its failure finalizer, collection readback and infrastructure
  readback acquire `ADP_DEVLAKE_SOURCE_BASE_ROLE`.
- Timed campaign and closure jobs acquire their existing
  `ADP_DEVLAKE_CHECKPOINT_ROLE`. The adapter uses that same verified session as
  its base, so acquiring checkpoint credentials cannot silently change the
  adapter's identity. Configure this role for the artifact finalizer before
  its first manual or scheduled probe, even before a campaign is registered.
- The base role needs only its direct checkpoint permissions and permission
  to assume its selected roles. Each target role must trust the base and keep
  its own bounded grants. A label may select the base role itself; this does
  not require self-assumption.

The adapter verifies the protected workflow context, account and base role,
then obtains and verifies a fresh bounded session for each selected-role
operation. Missing configuration, an unselected label or a mismatched role
refuses the operation. It never falls back to runner instance credentials.
The existing finalizer still independently verifies its own role, ledger,
resource ownership and cleanup authority. Publisher credentials do not gain
ledger write or cleanup permissions.

The changes add no services, workflow dispatches, infrastructure applies or
acceptance passes. The live prerequisites remain the external ledger and
checkpoints, reviewed scoped IAM, immutable image intents, verified finalizer
probes, complete evidence producers and the accepted native target bindings.
