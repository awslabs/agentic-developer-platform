# Confirmed intent: <short outcome>

Describe the measurable outcome, selected Product, delivery home, expected boundaries and decisions confirmed by the owner. The JSON record below is consumed by `scripts/plan_writer.py`; replace the fictional example with confirmed issue aliases and repositories, never fabricated installation IDs or GitLab project IDs. Record the selected provider and ADP Project as well as the Product. GitLab currently supports code-only waves with human evaluation; the operational example below applies only to supported GitHub adapters.

```json
{
  "epic": "epic",
  "title": "Example delivery",
  "description": "Deliver a feature with independently checked waves.",
  "story_repositories": {
    "story-one": "example/home",
    "story-two": "example/component"
  },
  "waves": [
    {"ref": "w1", "title": "Foundation", "description": "Add the foundation", "stories": ["story-one"], "evaluation": "eval-one"},
    {"ref": "w2", "title": "Integration", "description": "Integrate the component", "stories": ["story-two"], "evaluation": "eval-two"}
  ],
  "edges": [],
  "policy": {"limits": {"max_spend_usd": "600"}}
}
```

For a wave with deployment or operations authority, declare `actions` drawn from the policy's allowed actions. For external spend beyond agent runs or irreversible work, declare `effects`. Every such wave needs a confirmed human checkpoint, for example:

```json
{
  "ref": "w3",
  "title": "Deployment",
  "description": "Deploy only after the owner confirms readiness",
  "stories": ["story-deploy"],
  "evaluation": "eval-deploy",
  "actions": ["deploy"],
  "effects": ["external_spend"],
  "readiness_gate": {"title": "Owner confirms deployment readiness"}
}
```

Incorporate that wave into the first JSON record only if confirmed, with its repository mapping and published issue aliases. Omitted wave actions remain code-only; omitted effects mean none. The gate follows the previous evaluation and precedes all stories in that wave, independently of the engine's initial acceptance gate. Operational policy authority without a corresponding declared gated wave is refused. A confirmed `policy.expires_at` must be a timestamp with a timezone later than `facts.emitted_at`; it is preserved exactly. Omit it only when the owner confirms the fourteen-day default.

Record each story's executable prerequisites in `node_contracts`, keyed by story alias, following `_shared/prerequisites.md`. Every story in an operational wave requires an explicit executor. The deployment example also requires a complete deployment contract and `operate` in both the proposed policy and the operational wave actions. A readiness gate alone is insufficient. The writer resolves `node:` aliases and release predecessor aliases to final addresses; unknown aliases or incomplete contracts are refused before plan artifacts are written.
