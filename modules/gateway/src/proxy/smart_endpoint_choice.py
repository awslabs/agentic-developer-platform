"""Calibrated Claude Code routing choices from the Smart Gateway evaluation set."""

CHOICE_SCHEMA = {
    "type": "choice",
    "instructions": "Route this coding request to a Claude tier; choose the higher tier on a tie.",
    "criteria": {
        "opus": "Hard reasoning: cross-module design, ambiguous bugs, concurrency or security, large refactors, long-task planning.",
        # #9710-routing: a single function with a nontrivial algorithm or several
        # edge cases to get right was mispredicted as haiku purely on file-count
        # scope; sonnet's own description never admitted that case. Verified
        # locally against the real wfzyx/von weights: this wording plus haiku's
        # below holds the original 36-example eval set's accuracy (27/36 ->
        # 28/36, no regression) while covering five new narrow-scope-but-hard
        # probes the old wording got wrong. Only haiku/sonnet changed; opus and
        # the instructions line are untouched -- an earlier attempt that also
        # reworded opus collapsed accuracy to 12/36 by pulling almost
        # everything toward opus, so this edit is deliberately narrow.
        "sonnet": (
            "Everyday coding: multi-file changes within one module, tests, stack-trace debugging, "
            "well-scoped refactors, or a single function that needs a real algorithm or several edge "
            "cases handled correctly."
        ),
        "haiku": (
            "Lookups and low-reasoning edits with an obviously correct result: explain one function, "
            "renames, formatting, commit messages, small single-file fixes that do not require working "
            "through an algorithm or nontrivial edge cases."
        ),
    },
}

TIER_ALIASES = {"opus": "opus5", "sonnet": "sonnet5", "haiku": "haiku45"}
