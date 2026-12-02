<h1 align="center">ADP · Agentic Developer Platform</h1>

<p align="center">
  <b>AI agents that deliver software from idea to production, self-hosted on your own AWS account — from one laptop to thousands of agents.</b>
</p>

<p align="center">
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/badge/license-Apache%202.0-blue"></a>
  <img alt="Runs on AWS" src="https://img.shields.io/badge/runs%20on-AWS-FF9900">
  <img alt="Agents" src="https://img.shields.io/badge/agents-Claude%20Code%20%7C%20Codex-black">
  <a href="https://github.com/aws-e/adp/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/aws-e/adp?style=social"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#what-you-get">What you get</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#how-adp-compares">How ADP compares</a> ·
  <a href="#roadmap">Roadmap</a>
</p>

---

## Why ADP

One developer with a coding agent is easy. **Five hundred developers, each running five agents, overnight, is not.** You need:

- one secure way in, with no API keys on laptops,
- a hard budget before every model call,
- agents that keep working when the laptop lid closes,
- and a record of what all that spend delivered.

ADP is the open-source platform that gives you all of that on AWS. Developers keep the tools they like. Platform teams get one place to control identity, tools, spend and scale.

<p align="center"><img src="docs/assets/stages.svg" alt="Three stages: story level, epic level, release level" width="820"></p>

ADP grows with you in **three stages**. Start with Stage 1 on day one and add the others when you're ready.

## What you get

### Stage 1: every developer, one secure gateway

| Capability | What it does |
|---|---|
| <img src="docs/assets/icons/identity.svg" width="28" alt=""> **Any coding agent, one unified login** | One `adp login` is all it takes to use Claude Code, Codex, Kimi Code, or the Claude and ChatGPT desktop apps. Sign in once with GitHub and every tool gets short-lived credentials — no API keys ever sit on a laptop. |
| <img src="docs/assets/icons/aws-agentcore.png" width="28" alt=""> **Tools, not just models** | One MCP tool gateway (Amazon Bedrock AgentCore) gives every agent [web search and cited web answers](docs/tools/web-answer.md), a [code sandbox](docs/tools/shared-agentcore-tools.md), a [browser](docs/tools/shared-agentcore-tools.md), [code search](docs/agent-context/knowledge-layer-design.md), [GitHub](docs/tools/connections-onboarding.md) and [Jira](modules/tools/atlassian-forge/README.md) — using the same sign-in as model access, so there's one login for tools and models. |
| <img src="docs/assets/icons/aws-ec2.svg" width="28" alt=""> **Cloud Dev Box** | A per-developer cloud desktop on EC2, pre-loaded with Claude Code, Codex and [Kiro Crew](docs/kiro-crew/), already signed in to GitHub and GitLab. It backs up its memory to S3 every few minutes, so a crash or a lost box never loses your work. |
| <img src="docs/assets/icons/budget.svg" width="28" alt=""> **Budgets before the call** | Per-run, daily and team caps are checked *before* each Bedrock call. Each team can **bring its own AWS account**, so its usage lands on its own bill and uses its own quota. |
| <img src="docs/assets/icons/measure.svg" width="28" alt=""> **Measure what it delivered** | Cost is joined to stories and delivery: lead time, cost per story, rework. |

### Stage 2: agents in the cloud, many stories at once

| Capability | What it does |
|---|---|
| <img src="docs/assets/icons/agent.svg" width="28" alt=""> **@mention an agent** | Tag `@agent-developer` on a GitHub issue. A persona agent (developer, architect, reviewer, ops) starts on EKS and opens a PR. Each persona runs on either harness — tag `@agent-codex-developer` instead of `@agent-developer` to run it on Codex rather than Claude Code. See the [agent catalogue](docs/agent-catalogue.md) for every persona and its exact mention string. You can pause, steer or abort it while it runs. |
| <img src="docs/assets/icons/engine.svg" width="28" alt=""> **Delivery engine** | Turn an epic into a plan graph. A person approves the plan, and agents run its stories in parallel. **No agent ever approves its own PR.** |
| <img src="docs/assets/icons/aws-eventbridge.svg" width="28" alt=""> **Self-healing CI** | A broken pipeline raises an event and a fix agent opens a PR. The Task API lets any app or agent start work the same way. |
| <img src="docs/assets/icons/aws-eks.svg" width="28" alt=""> **Fleet scale** | KEDA plus EKS Auto Mode, scaling from 0 to thousands of sessions by turning settings, not by redesigning. |

### Stage 3: agents that ship and operate the product

Stage 3 is under active development. Availability and setup vary by service; see the [service documentation](docs/l5-services/) for deployment requirements and verification status.

| Capability | What it does |
|---|---|
| <img src="docs/assets/icons/product.svg" width="28" alt=""> **Describe the product once** | Code, environments (team AWS accounts), backlog and knowledge go into one Product Profile that every agent and teammate shares. |
| <img src="docs/assets/icons/lifecycle.svg" width="28" alt=""> **Build · Release · Operate · Insights** | Integrations are being developed for <img src="docs/assets/icons/aws-security-agent.svg" width="18" alt=""> **Security Agent** (threat model, code review), <img src="docs/assets/icons/aws-well-architected-agent.svg" width="18" alt=""> **Well-Architected Agent**, <img src="docs/assets/icons/aws-devops-agent.svg" width="18" alt=""> **DevOps Agent** (release readiness, incident investigation), <img src="docs/assets/icons/aws-transform.svg" width="18" alt=""> **AWS Transform** (refactor, upgrade) and <img src="docs/assets/icons/aws-finops-agent.svg" width="18" alt=""> **FinOps Agent**. |
| <img src="docs/assets/icons/partners.svg" width="28" alt=""> **Room for partners** | A shared adapter contract is the foundation for future provider integrations. |

<p align="center"><img src="docs/assets/lifecycle.svg" alt="Profile, Build, Release, Operate, Insights with the five AWS frontier agents" width="820"></p>

## Quick start

### Already have ADP at work? Start coding in 2 minutes

Install your coding tool first. You'll need an approved ADP account and a deployment with GitHub sign-in enabled. Replace `YOUR_ADP_DOMAIN` with your deployment's domain.

```bash
curl -fsSL https://YOUR_ADP_DOMAIN/api/cli/install.sh -o adp-install.sh
sh adp-install.sh --gateway-url https://YOUR_ADP_DOMAIN/api   # then open a new terminal
adp login           # sign in with GitHub
adp claude setup    # or: adp codex setup
adp claude          # or: adp codex
```

Kimi Code, the Claude desktop app and the ChatGPT desktop app all use this same ADP login — no second sign-in. Each needs a short one-time setup step (Kimi needs a separately configured adapter; the desktop apps need `adp claude-desktop setup` or the equivalent). See **Apps & CLI Setup** in your deployment for tool-specific instructions.

### Deploy ADP in your AWS account: choose your depth

Start small and add stages when you're ready. Each one builds on the previous one.

From a clean checkout, select a published release and confirm your target AWS account. For a fresh installation, set your real administrator email so Cognito can send the invitation:

```bash
gh release list --repo aws-e/adp
aws sts get-caller-identity --profile YOUR_PROFILE \
  --query '{Account:Account,Arn:Arn}' --output table
export ADP_BOOTSTRAP_ADMIN_EMAIL='operator@your-company.example'
```

Replace `YOUR_PROFILE` and `ADP_RELEASE` in the commands below with your profile and an existing published release tag.

| Stage | What you get | Command | Runtime GitHub App setup |
|---|---|---|:---:|
| **1 · Gateway** | Platform and gateway; cloud agents are skipped | `./deploy.sh --aws-profile YOUR_PROFILE --release ADP_RELEASE --skip-agents` | Configure after installation if using GitHub sign-in |
| **2 · Cloud agents** | Platform, gateway and cloud agent stack | `./deploy.sh --aws-profile YOUR_PROFILE --release ADP_RELEASE` | Configure after installation for repository agents |
| **3 · Release level** | Product-configured services, with availability varying by provider | Requires service-specific deployment and product configuration. See [Stage 3 documentation](docs/l5-services/) | Depends on the service |

You'll need an AWS account, AWS CLI v2, Git, Python 3.12+, Terraform 1.14+, kubectl, Node.js 22+, npm, Bash 4.4+, `flock` and an authenticated GitHub CLI. Images build in AWS CodeBuild, so Docker is optional unless using local builds. On macOS, install a newer Bash and `flock` as described in the [deployment quickstart](docs/adp-platform-deployment/deploy-quickstart.md). That guide also covers optional Dev Box setup and upgrades; add `--update` when upgrading an existing installation. Prefer to let an agent do it? Point your coding agent at the [agent deployment guide](docs/adp-platform-deployment/deploy-with-agent.md).

> **What it costs.** The deployment reference gives a rough **$170/month** idle estimate for a basic dev installation, before model usage and optional services. Validate it for your region, release and enabled components. Model calls are billed by Amazon Bedrock, to the platform account or to each team's own account. See [scopes and costs](docs/adp-platform-deployment/deployment-reference.md#choose-your-scope).
>
> **Clean up anytime.** Preview the removal with `./platform/scripts/undeploy.sh --aws-profile YOUR_PROFILE --dry-run`, then run it without `--dry-run`. See [remove a deployment](docs/adp-platform-deployment/deploy-quickstart.md#remove-a-deployment).

### Run your first cloud agent (about 15 minutes after Stage 2)

1. Complete the administrator invitation reported by deployment, sign in, create an organization and add your team.
2. Open **Settings → Connections → Set up GitHub App**, complete the browser flow and connect a test repo.
3. Open an issue and comment `@agent-developer add a greeting doc`.
4. Watch it live in **Agent Activity**, then review the PR.

Step-by-step guide: [first run](docs/first-run.md).

### Just want agents on your existing EKS cluster?

The [lightweight install](docs/lightweight-install.md) configures a fork for the ARC-based workflow in about 15 minutes once EKS, ARC runners, AWS permissions and GitHub App credentials are already set up.

## Architecture

<p align="center"><img src="docs/assets/architecture.svg" alt="ADP reference architecture on AWS" width="900"></p>

The platform runs in **your** AWS account, using EKS, Bedrock, AgentCore and standard AWS data services. The diagram groups the main components; exact topology depends on the release and enabled modules. Team accounts hold their own Bedrock spend and quota. To go deeper, see [ARCHITECTURE.md](ARCHITECTURE.md).

## Design principles

- **No long-lived keys.** Every human and agent uses short-lived credentials.
- **Spend is decided before the call,** not discovered on the bill.
- **People approve plans and production. Agents do the rest.**
- **Your tools, your account, your data.** ADP is open source and runs in your AWS account.
- **Every limit is a setting.** The same architecture runs at 50 sessions or 5,000.

## How ADP compares

| | Single coding agent | Hosted agent service | **ADP** |
|---|:---:|:---:|:---:|
| Bring your own tool (Claude Code, Codex) | <img src="docs/assets/icons/check.svg" width="18" alt="yes"> | <img src="docs/assets/icons/dash.svg" width="18" alt="no"> | <img src="docs/assets/icons/check.svg" width="18" alt="yes"> |
| No API keys on laptops | <img src="docs/assets/icons/dash.svg" width="18" alt="no"> | <img src="docs/assets/icons/check.svg" width="18" alt="yes"> | <img src="docs/assets/icons/check.svg" width="18" alt="yes"> |
| Budgets enforced before each call | <img src="docs/assets/icons/dash.svg" width="18" alt="no"> | <img src="docs/assets/icons/dash.svg" width="18" alt="no"> | <img src="docs/assets/icons/check.svg" width="18" alt="yes"> |
| Spend billed to each team's AWS account | <img src="docs/assets/icons/dash.svg" width="18" alt="no"> | <img src="docs/assets/icons/dash.svg" width="18" alt="no"> | <img src="docs/assets/icons/check.svg" width="18" alt="yes"> |
| Cloud agents you can pause and steer | <img src="docs/assets/icons/dash.svg" width="18" alt="no"> | <img src="docs/assets/icons/check.svg" width="18" alt="yes"> | <img src="docs/assets/icons/check.svg" width="18" alt="yes"> |
| Pre-signed-in cloud desktop (Claude Code, Codex, Kiro Crew) | <img src="docs/assets/icons/dash.svg" width="18" alt="no"> | Varies | <img src="docs/assets/icons/check.svg" width="18" alt="yes"> |
| One login for both tools and models | <img src="docs/assets/icons/dash.svg" width="18" alt="no"> | Varies | <img src="docs/assets/icons/check.svg" width="18" alt="yes"> |
| Epic-level planning, no self-approved PRs | <img src="docs/assets/icons/dash.svg" width="18" alt="no"> | <img src="docs/assets/icons/dash.svg" width="18" alt="no"> | <img src="docs/assets/icons/check.svg" width="18" alt="yes"> |
| AWS Security, DevOps and Well-Architected integrations | Varies | Varies | In development; see Stage 3 |
| Runs in your own AWS account, open source | <img src="docs/assets/icons/dash.svg" width="18" alt="no"> | <img src="docs/assets/icons/dash.svg" width="18" alt="no"> | <img src="docs/assets/icons/check.svg" width="18" alt="yes"> |

## Roadmap

ADP is built in the open. Some Stage 3 capabilities are still being completed. Follow along in [Issues](../../issues).

- [x] Gateway, budgets, team AWS accounts, Dev Box
- [x] Cloud persona agents and the delivery engine
- [ ] Learned model router (smart endpoint)
- [ ] One-click setup for all five AWS frontier agents
- [ ] Partner providers

## Community

- **Star the repo** if ADP is useful. It helps other platform teams find it.
- Ask questions or share what you've built through [Issues](../../issues/new).
- Found a bug or have an idea? [Open an issue](../../issues/new/choose).
- Read [CONTRIBUTING.md](CONTRIBUTING.md) to get involved. Look for `good first issue`.
- Security issue? Please follow [SECURITY.md](SECURITY.md). Don't open a public issue.

## License

[Apache License 2.0](LICENSE)
