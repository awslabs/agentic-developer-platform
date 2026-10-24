# L5 Services

Design proposal for Product-configured services, initially Security threat
modeling and static code review. **No service runtime is implemented here.**
The Python distribution will be `adp-l5-services`, imported as `l5_services`.
Gateway hosts the HTTP API and shared clients; this module owns domain logic,
state, migrations, workers, adapters, infrastructure and tests.

- [Canonical architecture](docs/architecture.md): decisions, boundaries and open prerequisites.
- [Version 1 contracts](contracts/v1/README.md): API, data, examples and client parity.
- [Implementation backlog](docs/backlog.md): all 16 existing Security stories; no new dispatch.
- [Repository audit](docs/audit.md): complete tracked-artifact and entry-point inventory.
- [Consistency and verification](docs/verification.md): evidence limits and acceptance mapping.

Status: proposed for the repository's normal PR review. An issue reference to
this document is not approval. The accepted revision must be recorded only after
actual review evidence exists; Security acceptance does not complete other L5
services in [the parent epic](https://github.com/aws-e/adp/issues/8150).

Offline checks from the repository root (Python 3.12+, PyYAML and jsonschema):

```sh
python3 modules/L5-services/docs/audit_inventory.py --check
python3 modules/L5-services/contracts/v1/validate.py
python3 scripts/check-public-docs.py
```

These commands make no cloud/provider calls. All runtime paths, commands and
endpoints described in this module are proposed unless explicitly identified as
existing evidence. Production setup requires the existing
[deployment authority and playbook](../../docs/adp-platform-deployment/deploy-with-agent.md).
