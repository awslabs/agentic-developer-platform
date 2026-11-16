# Product Context evaluation engine decisions

The versioned baseline tasks compare **literal direct repository/file search** with the
existing scoped Context document-search endpoint on the same pinned source facts.
They do not establish a benefit over direct search or qualify a future generated
answer, repository graph, or deployed feature. S12 owns the final enhanced
comparison after the feature owners deliver their selectors.

`baseline-tasks.json` pins an ADP Python evaluator file at the evaluated source
revision, Requests Python code and p-limit JavaScript at immutable public commits,
a Click document at an immutable public commit, and an existing synthetic L5
fixture at the evaluated source revision. Each task identifies an independently
specified expected fact, source span and, for code, two lexical edge tokens.
Lexical co-occurrence is **not** evidence that a semantic code dependency exists.
The L5 fixture is synthetic, not a native production or deployed L5 readback.

For each task the private report records source revision and byte digest, observed
assertions, citation span, elapsed time and usage. Local literal search uses no
model requests; its `usd: 0` refers only to that local search, not settlement for
the whole evaluation. Current Context usage is recorded only when returned by its
endpoint; unknown usage and model identity remain `null`, never inferred to be
zero or to match another model. Only the Click document is registered in the
currently qualified Context fixture. Code and synthetic L5 tasks explicitly show
`current: unavailable`, not an invented success or a reason to discard direct
search. A failed direct task cannot be selected as a valid fallback.

The optional tree-sitter package's installed version/license metadata and
availability are inspected without importing it. OpenWiki, Graphify and Understand
Anything are not probed, installed or compared; availability/version/license are
unknown. None is required for this baseline and none is selected. A future
comparison would need independently pinned inputs, a compatible license and
observed benefit before selecting a different engine. These are selection rules,
not claims that optional engines passed qualification.
