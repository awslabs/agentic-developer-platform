"""Calibrated Claude Code routing choices from the Smart Gateway evaluation set."""

CHOICE_SCHEMA = {
    "type": "choice",
    "instructions": "Route this coding request to a Claude tier; choose the higher tier on a tie.",
    "criteria": {
        "opus": "Hard reasoning: cross-module design, ambiguous bugs, concurrency or security, large refactors, long-task planning.",
        "sonnet": "Everyday coding: multi-file changes within one module, tests, stack-trace debugging, well-scoped refactors.",
        "haiku": "Lookups and low-reasoning edits: explain one function, renames, formatting, commit messages, small single-file fixes.",
    },
}

TIER_ALIASES = {"opus": "opus5", "sonnet": "sonnet5", "haiku": "haiku45"}
