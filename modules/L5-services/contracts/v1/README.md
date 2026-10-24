# Contract v1

Proposed, not deployed. [Architecture](../../docs/architecture.md) is normative for
authorization, transitions and concurrency constraints that JSON Schema alone
cannot express. `catalog.py` generates the strict schemas, OpenAPI 3.1 definition,
positive/negative fixtures and complete client-operation matrix.

All objects reject unknown fields. References preserve Product's six-field shape.
Server-derived scope, delegation and credentials are deliberately absent from
public request bodies. Native resource references are candidates to authorize,
never proof of rights. Run requests cannot enable endpoint validation or remediation.

Public mutation replay still requires current authority. Configuration updates
replace the complete explicit settings payload; refresh is separate and retains
overrides. Binding create/link need a pinned configuration revision; existing
binding mutations additionally need its ETag. Schema validation does not enforce
conditional HTTP headers, row-level authorization, native ownership or semantic
source immutability: host tests must exercise those checks independently.

Reproduce from repository root with Python 3.12+ and `jsonschema`, `PyYAML`,
`openapi-spec-validator` installed in an isolated environment:

```sh
python3 modules/L5-services/contracts/v1/catalog.py
python3 modules/L5-services/contracts/v1/validate.py
```

Generated JSON examples use fictional identities and no provider calls. The check
does not prove Lambda behavior, client delivery, provider access or Context reuse.
`scenarios.json` supplies independent expected scope/pinning/retry decisions and
owned lifecycle traces. The validator checks these against the written contract's
invariants and state vocabulary; it is not a state-machine or authorization implementation.
Compatible additions use optional fields only; breaking field/state/operation
changes require a new contract version and explicit consumer compatibility tests.
