# Repair isolated ingestion DNS

When EKS managed DNS has no CoreDNS pods, the older ingestion policy prevents
workers from resolving the Gateway. The normal manifest includes the exact
cluster resolver. `agent-context-dns-repair.yml` installs only that missing peer
without redeploying Context services.

Use a clean, reviewed main checkout and the existing target kubeconfig/profile:

```bash
python modules/agent-context/scripts/repair-ingestion-dns.py --prepare /private/dns-plan.json
```

The read-only plan binds the cluster, original policy UID/resource version,
source revision and every current Context Deployment, ScaledJob and CronJob
specification. Review the exact DNS-only difference. Publish the exact bytes
as an encrypted, conditional-create object in the deployment evidence bucket at
`product-context/release/dns-repairs/<sha256>.json`.

Dispatch the workflow on main with that digest and the reviewed source revision.
It uses the existing Context deployment identity and concurrency lane, verifies
the private plan, and reserves an attempt through the existing activation ledger
before changing the policy. The retained receipt is a `context-dns-repair/v1`
maintenance plan, not a replacement grouped application release.

Only the missing DNS peer is added, using an atomic JSON Patch that tests the
original policy identity and complete specification. Other rules and all
workload specifications must remain unchanged. A changed target, already-present
rule or repeated workflow attempt is refused. Reconcile any failed attempt from
its retained proof and live policy before preparing a successor. No IAM, image,
migration, engine declaration or usage-accounting change is included.
