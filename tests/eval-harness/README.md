# Software development evaluation harness

Measures whether routing a coding task to a cheaper model keeps accuracy high
while saving cost. Four pluggable pieces, reusable by any ADP coding tool that
picks a model or a persona for a task — not specific to the Smart Endpoint,
which is just the first consumer wired up here (#9710).

| Piece | File | Pluggable unit |
|---|---|---|
| Dataset adapter | `eval_datasets/exercism_python.py` | loads tasks + the hidden tests that score them |
| Arm | `arms/smart_endpoint.py` | answers a task through one real gateway path (a pinned tier, or routed) |
| Scorer | `scorer.py` | pass/fail from a candidate answer, by actually running it |
| Cost + report | `harness.py`, `cost.py` | real recorded USD summed from the gateway's own usage ledger for exactly the run's time window, never a hand-built price table |

No new dependencies: the scorer runs `pytest` (already used everywhere in this
repo); the gateway calls use the standard library, the same way
`modules/smart-gateway/endpoint/scripts/live_verify.py` already does.

## Dataset

21 [Exercism Python](https://github.com/exercism/python) practice exercises,
vendored under `eval_datasets/exercism_python_vendor/` at commit
`479f11b44b02337b0413e805b948491c2179615a` (MIT licensed — `LICENSE` is
vendored alongside the exercises). Each exercise carries its real markdown
instructions, the stub a student would see, and its own hidden unit tests —
nothing synthetic. Difficulty labels (`easy`/`medium`/`hard`) were assigned by
this harness's maintainer for a spread across the set; they are not sourced
from the upstream track, which carries no difficulty metadata of its own.
`reference_solution.py` per exercise is the upstream canonical solution, held
out for the harness's own tests only — never shown to a model under test.

## Scoring

The same protocol Aider's original Exercism benchmark established: the
candidate's code is written to an isolated temp directory next to the
exercise's own hidden test file, `pytest` decides pass/fail, and on failure the
Arm gets exactly one retry carrying pytest's real failure text — the same
thing a developer sees, never a paraphrase.

## Running it

The scorer executes model-generated code: untrusted, exactly like anything
downloaded rather than written by the operator. `run.py` therefore refuses to
run at all unless you pick one of two explicit security postures — see
[Candidate execution safety](#candidate-execution-safety) below. The example
here uses the "whole harness is disposable" posture; swap in `--sandbox-command`
if you are running on a host you intend to keep using afterward.

```bash
# Token files: 0600, never printed, never committed — same discipline as live_verify.py.
python3 tests/eval-harness/run.py \
  --gateway-url https://gateway.example.com/api \
  --admin-token-file /private/path/admin-token \
  --test-token-file /private/path/test-token \
  --tasks 15 \
  --allow-unsandboxed-candidates \
  --output /tmp/eval-harness-report.json
```

Runs all four Smart Endpoint arms in order — `haiku-only`, `sonnet-only`,
`opus-only`, `routed` — against the same task set, and writes a JSON report
plus a summary table of pass-rate and real cost per arm. `--arms` selects a
subset; `--difficulty` and `--tasks` bound the run.

## Candidate execution safety

A model's answer is written to disk and run with `pytest` to score it. Running
that directly, even in a fresh temp directory, lets it do anything the
operator's own OS identity can do: read a file mode 0600 protects (same
identity defeats that), read an environment variable holding a credential, and
echo either back into the next prompt via `retry_hint` — a real exfiltration
path a security review of this module (#9710) demonstrated concretely.
`PytestScorer` fails closed: `run.py` will not start without exactly one of

- `--sandbox-command "<argv...>"`: ONE shell-quoted string, the prefix that
  execs the trailing `python -m pytest` invocation inside a real sandbox —
  bubblewrap or firejail, denying network and binding only the scoring
  directory, ending in whatever separator that tool needs (e.g. `--`). It
  must be a single quoted argument, not separate words — `argparse` would
  otherwise mistake the sandbox tool's own flags (e.g. `--ro-bind`) for
  harness options and refuse to start; `run.py` splits it with `shlex`
  before use. Write `{workdir}` anywhere in it and it is replaced with the
  real per-task scoring directory, so the sandbox can bind exactly that path
  and nothing else. Example:
  `--sandbox-command "bwrap --ro-bind /usr /usr --bind {workdir} {workdir} --unshare-net --"`
- `--allow-unsandboxed-candidates`: an explicit acknowledgement that isolation
  is handled at a different layer — the whole harness already runs inside a
  disposable container or throwaway VM with no secrets mounted, so another
  sandbox per candidate would be redundant. This is the only option verified
  locally on this dev box, which has `docker` but no `bwrap`/`firejail`; the
  real sandboxed path has not been exercised end-to-end here, so treat
  `--sandbox-command` runs as needing their own verification on whatever host
  runs them.

Either way, the scoring subprocess's own environment is always replaced with a
minimal, explicit set (`PATH` plus `HOME`, nothing else) — no ambient
credential this process happens to hold (an AWS profile, an ADP token) is ever
visible to candidate code via `os.environ`, regardless of which posture above
is chosen.

Cost comes from `GET /usage/logs` — the general usage ledger, not
`GET /me/persona-models/costs`, which looked like the obvious choice but is
scoped to AI *persona* spend (Agent Factory's developer/reviewer/etc.
bindings); a live run against it reported zero calls for every Smart Endpoint
arm. `/usage/logs` is filtered by org, user and the exact `[started_at,
ended_at)` the arm's own tasks ran in, and the harness sums its real `cost_usd`
column — never a recomputed price. This needs an admin token with
`USAGE_READ`/`LOGS_READ`, in addition to the Smart Endpoint admin permission
the `routed` arm's enable/disable already needs.

The `routed` arm enables the Smart Endpoint and leaves it enabled only for the
duration of its own run, then disables it again in cleanup — it does not wait
for the GPU node to scale down; confirm with `adp admin smart-endpoint status`
or `kubectl` afterward if you care about the node's lifetime.

## Unit tests

```bash
python3 -m pytest tests/eval-harness/tests
```

No network calls and no live gateway required; the Smart Endpoint arm and the
cost reader are tested against fakes/mocks (`tests/test_cost.py`), and the
scorer and dataset adapter run for real against the vendored exercises
(`tests/test_scorer.py`, `tests/test_exercism_python.py`).

## Extending it

- **Another dataset:** add a module beside `exercism_python.py` that returns a
  `list[harness.Task]`. LiveCodeBench and SWE-bench Lite are the documented
  next candidates (see issue #9710) — heavier to stand up, but real
  difficulty-graded and real-repository signal respectively.
- **Another arm:** implement `answer(task, *, retry_hint=None) -> harness.Answer`
  against any real ADP entry point. Agent Factory's persona/model binding
  (`modules/agent-factory/webhook-ingress/lambda/common/persona_model_client.py`,
  `modules/gateway/src/agentauth/model_policy.py`) is the next obvious
  consumer — not built here.
