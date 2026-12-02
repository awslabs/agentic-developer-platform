# Product explain API

The human-authorized `POST /agent-context/products/{product_id}/explain` endpoint
combines authorized Product search hits with current repository understanding,
guide sections and admitted L5 service reads. It is available when Product
Context is enabled. It does not alter personal search or target-based understand.
The later client delivery owns Ask/Chat, MCP and CLI integration.

Example request, using a fictional Product identifier:

```json
{
  "question": "How is the service implemented and documented?",
  "source_filters": [],
  "max_items": 20,
  "max_tokens": 4000,
  "freshness_policy": "current"
}
```

`source_filters` optionally selects exact source IDs (repository bindings,
assets or contributions). It accepts up to 50 IDs of at most 128 characters.
`max_items` ranges from 1 to 50; `max_tokens` ranges from 1 to 16000. The
configured Product model-token limit may lower the effective answer limit.
Unknown fields, invalid bounds and invalid freshness policies receive 422.
Unavailable required search/configuration receives 503; inaccessible Products
retain the existing not-found response.

The response has `sections` containing extractive claims. Every released claim
includes its source ID, native and analyzed revisions, exact admitted evidence
spans and a deterministic `citation_id`. Formatting cannot add unsupported
claims or citation IDs. The `corrections` and `mixed_revisions` lists identify
known changes or disagreement. `coverage` distinguishes missing optional
source types and unavailable service detail; `truncation` reports whether
claims were omitted, lower-bound omission counts, and the effective token
limit. Token admission conservatively counts the UTF-8 bytes of each complete
serialized claim, including its citation, as an upper bound on claim tokens.
The response is `Cache-Control: no-store` and uses the existing billed Product
search once per question. It does not create an answer cache or L5 assessment.

When a reader reports incomplete coverage, `coverage.partial_sources` preserves
its source ID, source kind and original coverage metadata, including guide-level
truncation and native service omissions. Having all three source kinds does not
make an answer complete when one of them is partial. These source omissions are
separate from the answer's local item/token truncation counts.

By default, claims with different native and analyzed revisions, or an L5
publication that differs from the current service revision, are withheld
and their mixed revisions remain visible. `include_stale` permits those claims
only while their current Product, source and contribution authority still
passes; the response retains the conflict and partial-coverage indicator.
All selected evidence is rechecked before response release. If that evidence
changes during assembly, the endpoint denies the response rather than sending
a partially revoked citation.
After the last service comparison, the endpoint revalidates all collected L5
contributions through the existing authority reader with transaction-held read
locks. Delegations, parent grants, bindings and other rows read by that authority
check remain locked through response construction; expiry is checked after the
last authorization read. No parallel authorization policy or authority cache is
introduced.
