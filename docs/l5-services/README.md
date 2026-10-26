# L5 Services

Design proposal for Product-configured services, initially Security threat
modeling and static code review. **No service runtime is implemented here.**
The Python distribution will be `adp-l5-services`, imported as `l5_services`.
Gateway hosts the HTTP API and shared clients; this module owns domain logic,
state, migrations, workers, adapters, infrastructure and tests.

This folder is the canonical home for L5 documentation, contract specifications,
audit evidence and their offline validation tools. Runtime implementation belongs
in [modules/L5-services](../../modules/L5-services/README.md).

- [Canonical architecture](architecture.md): decisions, boundaries and open prerequisites.
- [Version 1 contracts](contracts/v1/README.md): API, data, examples and client parity.
- [Implementation backlog](backlog.md): all 16 existing Security stories; no new dispatch.
- [Autonomous delivery waves](delivery-plan.md): grouped development, normal auto-deploys and one coordinated L5 release.
- [Story file plan](story-files.md): files to create, existing files to modify, predecessor-owned files and shared edit coordination for each node.
- [Repository audit](audit.md): complete tracked-artifact and entry-point inventory.
- [Consistency and verification](verification.md): evidence limits and acceptance mapping.
- [DevOps Agent configuration manual](devopsagnent/configuration/README.md): AWS setup steps, existing CLI operations and the Product Profile configuration mapping.
- [DevOps Agent implementation backlog](devopsagnent/backlog.md): common architecture, 19 stories, shared Security dependencies, delivery waves and advisory file groups.

Status: proposed for the repository's normal PR review. An issue reference to
this document is not approval. The accepted revision must be recorded only after
actual review evidence exists; Security acceptance does not complete other L5
services in [the parent epic](https://github.com/aws-e/adp/issues/8150).

Offline checks from the repository root (Python 3.12+, PyYAML and jsonschema):

```sh
python3 docs/l5-services/audit_inventory.py --check
python3 docs/l5-services/contracts/v1/validate.py
python3 scripts/check-public-docs.py
```

These commands make no cloud/provider calls. All runtime paths, commands and
endpoints described in this module are proposed unless explicitly identified as
existing evidence. Production setup requires the existing
[deployment authority and playbook](../adp-platform-deployment/deploy-with-agent.md).
