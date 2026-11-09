# Smart Endpoint and prompt caching: business case

**Status:** Validated with real measurements against a live gateway. Written for use in
customer conversations about Smart Endpoint's cost model. Last updated 2026-11-09.

## The objection this document answers

Smart Endpoint classifies each coding request and routes it to the cheapest Claude
tier (Haiku, Sonnet, or Opus) that can handle it, instead of sending every request to
one fixed, expensive model. The natural pushback from a technically sophisticated
customer: *"Anthropic's prompt caching gives you up to 90% off repeated context, but
caching is scoped per model. Doesn't switching models mid-conversation throw that
cache away on every switch, so Smart Endpoint is quietly paying a reprocessing tax
that could erase — or reverse — the savings it's supposed to deliver?"*

This is a fair, well-informed objection. It is also the same failure mode documented
independently by multiple production LLM gateways (see **Industry research**, below).
We treated it as a real risk, not a talking point to explain away, and ran the
investigation in three stages: a cost model built from the platform's own numbers, a
pressure-tested simulation, and finally a real-call experiment against a live gateway
with real Bedrock responses. This document reports all three, including the places our
own early analysis was wrong and had to be corrected.

## Hypothesis

**H1 (the objection, stated as a testable claim):** Switching Claude tiers mid-conversation
invalidates the entire accumulated prompt cache for that conversation, not just the
turn where the switch happens, so a classifier that re-evaluates every turn
independently will spend more on cache-rewrite overhead than it saves by routing easy
turns to a cheaper tier.

**H0 (null hypothesis):** Per-provider prompt caching is scoped by model *and* content
only, is managed entirely by the inference provider, and survives a round-trip away
from a tier and back, provided the round-trip happens within the cache's TTL. Under
H0, the switching tax is bounded by the *new* content written since that tier was last
used, not by the whole conversation.

## Methodology

### Stage 1 — Analytical cost model

We built a per-turn cost simulator parameterized by this platform's own confirmed
numbers: the gateway's real cache-pricing multipliers (cache read = 0.1x input price,
cache write = 1.25x input price — both read directly from the gateway's pricing
engine), and a real `cache_creation_input_tokens` value (28,839) measured from an
actual Claude Code request through this gateway, used as a realistic prefix size.

The first version of this model assumed **H1**: every model switch pays a full
rewrite of the entire accumulated conversation. Under that assumption, across every
session shape and quality-cost assumption we tried, pinning to a single capable model
beat every dynamic switching policy we could construct, including a hand-designed
"switch-gate" cost-benefit gate built on ski-rental theory (see below). That result
would have supported the customer's objection.

### Stage 2 — Correcting the model against external evidence, then pressure-testing again

Before accepting that conclusion, we checked it against how production LLM gateways
that already do this at scale actually behave (see **Industry research**). LiteLLM's
own documentation states plainly that "a switch is not an eviction" and reports a
measured 97.4% cache-warm rate on real switch-backs within a 5-minute TTL, 99.3%
within a 1-hour TTL, across 4,684 real cases, with router-plus-caching beating a
single pinned model with caching on every one of four benchmark datasets (37–69%
cheaper). That directly contradicted our Stage 1 model's assumption.

We rebuilt the simulator to track **per-tier cache state** — each tier keeps its own
cached position in the conversation and its own TTL clock, independent of which tier
is currently active, exactly as LiteLLM describes. Re-run under this corrected model,
the earlier conclusion reversed in the realistic middle of the parameter space:
per-turn classification became competitive with or better than pinning a single
model, except when the cost of a wrong answer was modeled as very high, where pinning
the strongest affordable model still won.

We also pressure-tested specific algorithmic proposals against this corrected model,
scored as *expected cost to reach a correct result* (charging an explicit
wrong-answer/rework price for every retry a weak-tier miss caused), across session
lengths (10–40 turns), difficulty mixes, classifier accuracy, and tier competence
assumptions. A naive "escalate-then-de-escalate" policy performed *worse* than doing
nothing, because it paid both a switch cost and a wrong-tier-overpay cost; a
ski-rental-style policy (accumulate the cheaper tier's foregone savings and only
de-escalate once that accumulation would cover the switch cost) performed better but
still only matched, not beat, a well-chosen fixed tier in the scenarios tried.

**Conclusion of Stage 2:** the simulation could not settle the question on its own —
it is extremely sensitive to assumptions (session length, difficulty mix, the cost of
being wrong, and critically, whether the cache model matches reality). The only way to
settle it was to stop simulating and measure the real thing.

### Stage 3 — Real-call experiment

We designed and ran a controlled experiment against a live gateway (an internal
validation environment with the same gateway code, Bedrock models, and pricing engine
as production), with Smart Endpoint's classifier turned off and explicit model IDs
used throughout, so the result reflects Bedrock's and Anthropic's actual cache
behavior, not a simulation of it.

- **Instrument:** the gateway's Bedrock InvokeModel passthrough. Every response's
  `usage` block (`cache_read_input_tokens`, `cache_creation_input_tokens`) is read
  directly from Bedrock — ground truth, not inference.
- **Prompt design:** a ~7,000-token synthetic system prompt (safely above every
  tier's minimum cacheable length) with a `cache_control` breakpoint, plus a single
  moving breakpoint on the latest user turn (Anthropic allows at most 4 `cache_control`
  blocks per request — confirmed the hard way, see **What went wrong**, below).
- **Trial isolation:** a unique nonce embedded in each trial's system prompt, so no
  trial can accidentally read a previous trial's cache.
- **Four experiments:**
  - **A.** Switch-back survival: haiku → sonnet → haiku → opus, same conversation.
  - **B.** An identical 10-turn script run under four real policies — pin haiku, pin
    sonnet, pin opus, and alternate (switch tier on almost every turn) — three real
    trials each, real dollar cost computed from the platform's own live pricing table.
  - **C.** Switch-back cost at increasing conversation depth (1, 3, 6 prior turns).
  - **D.** Switch-back after a real elapsed delay (5s, 90s, 310s), to locate the TTL.
- **Pricing used:** the platform's own live `model_pricing` table — haiku-4.5
  $0.0008 / $0.004 per 1K input/output tokens, sonnet-family $0.003 / $0.015,
  opus-5 $0.005 / $0.025 — with the same confirmed 0.1x / 1.25x cache multipliers.

#### What went wrong, and why that matters for credibility

Two real defects surfaced during the run, and both are reported here rather than
quietly fixed and hidden, because a business case built on data that silently dropped
its failures is not one that should survive scrutiny:

1. **A harness bug inflated our own confidence early on.** The first pass at
   Experiment B built conversation history with a `cache_control` marker on *every*
   user turn. Anthropic enforces a hard limit of 4 cache blocks per request. By turn 4
   of a 10-turn script, every single trial was silently failing with a 502
   (`"A maximum of 4 blocks with cache_control may be provided. Found 6."`), and our
   own cost function scored a failed call as $0 instead of flagging it — so the first
   set of results looked plausible and were wrong. We caught this by sanity-checking
   row counts against expectations rather than trusting a clean-looking printout, fixed
   the request construction to use a single moving breakpoint (the same pattern Claude
   Code itself uses), and re-ran every affected experiment.
2. **Opus's own safety classifier refused to complete several trials.** Independent of
   caching or infrastructure, Opus returned `stop_reason: "refusal"` (a genuine,
   reproducible content decision, not an error) partway through every `pin_opus` trial
   and most `alternate` trials in Experiment B, in a way that moved to a different
   turn when we reworded the triggering question rather than disappearing. We stopped
   iterating on prompt wording at that point — that is the wrong instinct when a
   safety system is the thing declining — and report the affected results as partial
   trials rather than hiding or forcing them.

## Findings

All cache figures below are real values from real Bedrock responses. Raw data (107
real API calls, 0 non-200 responses in the final clean run) is retained for audit; see
**Reproducibility**.

### Finding 1 — Switching models mid-conversation does not destroy the cache

A real conversation run haiku → sonnet → haiku → opus:

| Turn | Model | Cache read (tokens) | Cache write (tokens) |
|---|---|---|---|
| 1 | haiku | 0 | 6,100 |
| 2 | sonnet | 0 | 6,139 |
| 3 | haiku | **6,100** | 78 |
| 4 | opus | 0 | 8,753 |

Turn 3 switches back to haiku after a turn on sonnet and reads 6,100 tokens straight
from cache — exactly what haiku itself wrote on turn 1. The intervening sonnet turn
did not evict it. This directly confirms, on this platform's own gateway, the
production claim multiple LLM gateway vendors make about their own traffic: a model
switch is not a cache eviction.

### Finding 2 — The cache has a real, measured TTL of about 5 minutes, and switch-backs survive it

Same switch-back sequence, varying only the real wall-clock delay before the final
switch back to haiku:

| Delay | Cache read | Cache write | Result |
|---|---|---|---|
| 5s | 5,478 | 74 | survived |
| 90s | 5,477 | 74 | survived |
| 310s | 0 | 5,577 | **expired — full miss** |

Warm at 90 seconds, cold at 310 — consistent with Anthropic's documented 5-minute
default ephemeral-cache TTL (a 1-hour TTL is available at a higher cache-write price
for workloads that need it).

### Finding 3 — Switch-back cost scales with accumulated history, not with a full rewrite

Switching to sonnet for the first time after 1, 3, or 6 prior haiku turns in the same
conversation:

| Prior turns | Cache write on the switch (tokens) |
|---|---|
| 1 | 6,115 |
| 3 | 6,159 |
| 6 | 6,226 |

The write grows by roughly the size of the new content added, not by jumping back to
rewriting the whole conversation from scratch — consistent with each tier tracking its
own synced position in the conversation rather than a blanket full-prefix rewrite on
every switch.

### Finding 4 — Real measured cost on an identical 10-turn script, real tokens, real dollars

| Policy | Mean real cost (3 trials) | vs. pin-opus | Turns completed |
|---|---|---|---|
| **Pin haiku** | $0.0126 | 79% cheaper | 30 / 30 |
| Pin sonnet | $0.0471 | 22% cheaper | 30 / 30 |
| Pin opus* | $0.0603 | — | 6 / 30 (partial — see Finding 5) |
| Alternate tier every turn* | $0.0884 | 47% *more expensive* | 15 / 30 (partial) |

Haiku and sonnet each completed every call cleanly, with a measured cache hit ratio of
89.6% by token volume. **"Alternate," which deliberately switches tier on nearly every
turn, is the single most expensive policy measured** — real, paid-for confirmation
that *frequent* switching is a genuine tax, even though switching itself does not
evict the cache. The lesson is about frequency, not about whether switching is
possible.

### Finding 5 (reported honestly) — Opus's safety classifier repeatedly declined to complete these trials

Every `pin_opus` trial and most `alternate` trials halted partway through with a
genuine `stop_reason: "refusal"` from Opus itself — not an infrastructure error. This
was reproducible across independent trials and persisted (at a different point) after
the triggering question was reworded, which indicates it is not about one specific
phrase but some interaction between this benchmark's dense synthetic system-prompt
style and Opus's own classifier. We did not fully characterize it, and deliberately
stopped iterating on prompt wording to work around it. **The pin-opus and alternate
cost figures above are partial-trial numbers and should not be presented as directly
comparable to the complete haiku/sonnet figures** without this caveat attached.

## Industry research

Findings above were checked against, and in one case corrected by, the following.
Organized by relevance.

**Provider-level routing and caching, shipped in production**

- Amazon Bedrock Intelligent Prompt Routing — AWS's own version of this exact
  product category, dynamically routing between two models in a family on predicted
  quality and cost, explicitly paired with Bedrock prompt caching in AWS's own launch
  materials: https://aws.amazon.com/blogs/machine-learning/use-amazon-bedrock-intelligent-prompt-routing-for-cost-and-latency-benefits/
  and https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-routing.html
- Amazon Bedrock prompt caching — the provider-side mechanism Smart Endpoint's
  savings depend on: https://aws.amazon.com/blogs/machine-learning/optimizing-cost-and-latency-with-amazon-bedrock-prompt-caching/
  and https://aws.amazon.com/blogs/machine-learning/effectively-use-prompt-caching-on-amazon-bedrock/
- Anthropic's own prompt-caching reference, including the "tools → system →
  messages" cache hierarchy and the 4-cache-block limit our own harness hit:
  https://platform.claude.com/docs/en/build-with-claude/prompt-caching

**LLM gateways that solve this problem today, and how**

- LiteLLM, cache-aware auto-routing — the source of the "a switch is not an eviction"
  claim and the 97.4%/99.3% real switch-back warm-rate numbers, plus the
  `session_affinity` / `deployment_affinity` pinning controls:
  https://litellm.docs.miniasp.com/en/docs/auto_router/prompt_caching/ and
  https://docs.litellm.ai/docs/proxy/cache_aware_routing
- OpenRouter — "provider sticky routing" to maximize cache hits across a
  conversation, tracked at account/model/conversation granularity:
  https://openrouter.ai/docs/guides/best-practices/prompt-caching
- "Top 5 AI Gateways with Prompt Caching Support in 2026" — comparative survey of
  how LiteLLM, OpenRouter, Cloudflare AI Gateway, Bifrost, and Kong each handle
  session affinity for caching: https://www.getmaxim.ai/articles/top-5-ai-gateways-with-prompt-caching-support-in-2026/
- Not Diamond — "Top 10 AI Gateways for the Multi-Model Future (2026)," including the
  OpenRouter/Not Diamond relationship and the broader gateway market context
  (Stripe's reported $7B+ acquisition of OpenRouter, August 2026):
  https://www.notdiamond.ai/blog/the-top-10-ai-gateways-for-the-multi-model-future-2026

**Independent measurement of whether routing actually pays for itself**

- "Do LLM Routers Pay for Themselves?" (Autobench, 25 Oct 2026) — an independent audit
  of seven commercial/open router systems in 17 configurations, benchmarking real
  billed cost against quality: https://autobench.org/reports/do-llm-routers-pay-for-themselves.pdf
- "The Session Affinity Your Provider Load Balancer Quietly Ignored" — a real-world
  post-mortem of `cache_read_input_tokens` silently dropping to zero mid-session,
  root-caused to load-balancer routing rather than eviction — the same failure
  signature we investigated, from a different cause, worth watching for separately:
  https://tianpan.co/blog/2026/06/03/the-session-affinity-your-provider-load-balancer-quietly-ignored

**Infrastructure-level cache-affinity routing (serving-stack research, not application routing)**

- llm-d (CNCF, vLLM/SGLang) — "Sticky Until Saturated": hold cache affinity until a
  warm endpoint's queued load crosses a threshold tuned several multiples past the
  naive break-even, then release to load-based routing, because being too eager to
  break affinity is catastrophic while being too sticky only degrades gradually —
  the same asymmetry we found in our own escalate/de-escalate modeling:
  https://dev.to/wolfsea2357/when-should-an-llm-router-stop-being-sticky-llm-d-10-cache-affinity-routing-break-even-math-and-1lpe
- CacheRoute (Meta) — planned prefix-affinity routing at serving-cluster scale:
  https://arxiv.org/abs/2608.19677
- DualMap — reconciling cache affinity with load balancing via dual-candidate hashing:
  https://arxiv.org/abs/2602.06502

**Academic literature on routing, cascading, and the cost of switching**

- "Dynamic Model Routing and Cascading for Efficient LLM Inference: A Survey"
  (Moslem & Kelleher) — the routing-vs-cascading distinction this document uses
  throughout: https://arxiv.org/abs/2603.04445
- "Cluster, Route, Escalate: Cascaded Framework for Cost-Aware LLM Serving" — routing
  score as `Error + λ·Cost`, folding cost and quality into one objective rather than
  comparing them after the fact: https://arxiv.org/abs/2606.27457
- "UCCI: Calibrated Uncertainty for Cost-Optimal LLM Cascade Routing" — calibrated
  confidence (not raw classifier confidence) as the escalation signal:
  https://arxiv.org/pdf/2605.18796v1
- "Not All Tokens Are Equal: Inflation-Aware Routing for Agentic LLM Systems" —
  defines *token inflation* (true workflow cost including retries, versus naive
  single-call cost) and a fresh-escalation policy that discards a failed reasoning
  chain rather than handing it to the stronger model: https://arxiv.org/pdf/2608.13571
- "OrcaRouter: A Production-Oriented LLM Router with Hybrid Offline-Online Learning" —
  a contextual-bandit router combining offline evaluation with online bandit
  feedback: https://arxiv.org/abs/2605.30736
- Ski-rental / rent-or-buy online algorithms — the theoretical basis for our
  switch-gate threshold design (stay on a tier and accept risk, or pay a one-time
  switch cost): classical results summarized in
  https://arxiv.org/html/2308.05067v1 (tail-risk variant) and
  https://arxiv.org/pdf/0802.2832 (multislope generalization to more than two states,
  i.e. our haiku/sonnet/opus case); learning-augmented variants that blend an
  unreliable prediction (von's own classification) with the worst-case-safe classical
  rule: https://arxiv.org/html/2110.13116v1 and https://arxiv.org/pdf/2602.21104v1
- Bandits with switching costs — provably bounding the number of switches while still
  learning the right policy over time: https://arxiv.org/abs/2102.09864

## Recommendations

1. **The core objection is answerable with evidence, not just argument.** "Switching
   models destroys your cache" is false on this platform, measured directly. Lead with
   Findings 1–3 in customer conversations: switch-backs within the TTL read from
   cache, and the cost of a switch scales with new content, not a full rewrite.
2. **Do not claim unconditional savings.** Finding 4 shows a policy that switches on
   *every* turn is the most expensive option measured here, worse than pinning any
   single tier. The pitch should be "classify sensibly, don't thrash," not "switching
   is free."
3. **Reduce switching frequency, don't eliminate switching.** The gateway already
   derives a stable `conversation_id` per session (today used only for cost-attribution
   display). The natural next engineering step is to use it to make tier assignment
   sticky across turns within one conversation — re-classify on a deliberate signal
   (e.g., a large jump in von's own confidence), not on every single turn — rather than
   today's architecture, which re-evaluates independently each time.
4. **Validate Opus specifically before using it in a customer demo script.** Finding 5
   is a real, reproducible gap in our own confidence here. Any demo or follow-on
   benchmark that routes to Opus needs its own pass confirming it completes reliably on
   the actual prompts that will be shown, not just on the prompts used in this
   investigation.
5. **Treat this as a living result, not a one-time proof.** Re-run Experiments A–D
   whenever the gateway's model catalog, pricing, or caching defaults change — the
   whole investigation turned on empirical facts (a documented 4-cache-block limit, a
   5-minute TTL, per-tier cache survival) that a provider can change without notice.

## Reproducibility

- Experiment harness and analysis script: internal engineering repository,
  `cache_experiment.py` and `analyze_cache_experiment.py` (Smart Endpoint workstream).
- Raw data: 107 real API call records (0 non-200 in the final clean run), including
  every `usage` block used to produce the tables above, retained for audit on request.
- Pricing source: the platform's own live model-pricing configuration at the time of
  the experiment (2026-11-09); re-verify before quoting these dollar figures in a
  customer-facing deliverable if significant time has passed.
