# Contributing to ADP

Thanks for your interest in ADP. Bug reports, docs fixes, new tools, new agent personas and new provider adapters are all welcome.

## Ways to contribute

| You want to… | Start here |
|---|---|
| Report a bug | [Open a bug report](../../issues/new?template=bug_report.yml) |
| Suggest a feature | [Open a feature request](../../issues/new?template=feature_request.yml) |
| Ask a question or share what you built | [Open an issue](../../issues/new) |
| Make your first code contribution | Issues labelled [`good first issue`](../../issues?q=is%3Aopen+label%3A%22good+first+issue%22) |
| Report a security issue | [SECURITY.md](SECURITY.md). Please don't open a public issue |

## Where things live

| Area | Path | What it is |
|---|---|---|
| Gateway | `modules/gateway/` | Identity, budgets, routing and the tool façade (FastAPI + React) |
| Cloud agents | `modules/agent-factory/` | Persona agents (Claude Agent SDK and Codex SDK), webhook ingress |
| Dev Box | `modules/user-services/dev-box/` | Per-developer cloud desktop with Kiro Crew |
| Context | `modules/agent-context/` | Code and product knowledge, served over MCP |
| Tools | `modules/tools/` | Tool gateway adapters (AgentCore) |
| AWS frontier agents | `modules/L5-services/` | Security, DevOps, Well-Architected, Transform and FinOps adapters |
| Platform | `platform/` | VPC, EKS, IAM and shared infrastructure |

For the big picture, read [ARCHITECTURE.md](ARCHITECTURE.md).

## Development workflow

1. Fork the repo and create a branch from `main`.
2. Make your change in the right module, with tests.
3. Run the module's checks locally (below).
4. Open a pull request using the template. CI runs automatically.
5. A maintainer reviews it. After approval and merge, CI/CD takes it from there.

### Run checks locally (gateway example)

```bash
cd modules/gateway
docker compose up -d db redis       # local Postgres + Redis
uv sync
uv run pytest tests/ -v
uv run ruff check src/ tests/
uv run ruff format --check src/ tests/
```

## Code style

For public documentation changes, follow [the publishing guide](docs/PUBLISHING.md) and run `python3 scripts/check-public-docs.py` from the repository root.

- **Python:** `ruff` for linting and formatting.
- **TypeScript:** `eslint` and `prettier`.
- **Terraform:** `terraform fmt`.

## Commit messages

Use [conventional commits](https://www.conventionalcommits.org/):

- `feat(gateway): add rate limiting`
- `fix(agent-factory): handle timeout errors`
- `docs: update architecture diagram`

## Adding a new module

```bash
./platform/scripts/add-module.sh <module-name>
```

Then implement your code, add any module Terraform and CI workflows, and update the docs.

## Code of conduct

This project follows the [Amazon Open Source Code of Conduct](CODE_OF_CONDUCT.md).

## License

By contributing, you agree that your contributions are licensed under the [Apache License 2.0](LICENSE).
