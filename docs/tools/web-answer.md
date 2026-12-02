# Cited web answers

`websearch___answer` answers a focused question using current public web sources
and returns text with citation links. `websearch___search` remains available for
ranked source results that the calling agent will analyze itself.

Users reuse their existing ADP login and MCP connection. The new operation is
available on the next tool-list refresh once it is deployed and entitled. It
does not require a provider account, API key, OAuth connection or local AWS
credentials.

## Example

An agent calls the tool through the existing ADP MCP connection:

```json
{
  "name": "websearch___answer",
  "arguments": {
    "query": "Does a failed Kubernetes readiness probe restart the container? Explain the difference from a liveness probe.",
    "filters": {
      "domainFilter": {"include": ["kubernetes.io"]}
    }
  }
}
```

The result includes `answer` with inline source links and a `sources` list of
distinct URLs. Keep those links when using the answer in a user-facing response.
The existing operation receipt and artifact helpers retain the result and
support recovery without submitting the same paid question again.

Optional inputs are:

| Input | Meaning |
| --- | --- |
| `filters.domainFilter.include` / `exclude` | Up to 50 domains per list. Runtime filters can narrow administrator restrictions. |
| `filters.publishedDateFilter.from` / `to` | Inclusive ISO-8601 date or date-time bounds. A date-only upper bound covers the whole UTC day. |
| `userLocation.country` | Two-letter country code, such as `US`. |

Questions must contain 1–30,000 characters. Asking for official sources in the
question is a preference; use domain filters when source restrictions matter.
Answers can still mix documentation versions, so verify version-sensitive
implementation advice against the linked sources.

## Administration and deployment

The shared AgentCore tools module adds a managed `web-answer` connector version
`1.1.0` to its existing Web Search gateway in `us-east-1`. The
`webanswer_enabled` option defaults to true alongside configured, enabled Web
Search in that Region. Set it to false to disable execution. Optional
`webanswer_target_includes` and `webanswer_target_excludes` constrain sources at
the provider. When using an externally managed search gateway, configure its
Web Answer target and service-role permission, then supply `webanswer_target`.

Terraform grants the gateway service role only
`bedrock-agentcore:InvokeWebAnswer` on the regional AWS-owned Web Answer tool
resource. The connector uses the gateway role; users do not supply credentials.
The shared tools Lambda and existing facade expose the ADP operation. Deployment
uses the existing shared-tools, facade, gateway and tools-platform workflows.

Enable `websearch.answer` through the existing tenant/team tool entitlements,
with a per-call cost ceiling of at least USD 0.01. ADP reserves the published
USD 0.01 provider estimate; normal Gateway/runtime charges also apply. Existing
default-consent behavior makes tenant-granted tools available automatically,
while explicit consent and user opt-outs remain enforced.

## Runtime behavior

The answer operation has a separate bounded provider deadline; synthesis can
take longer than the existing raw-search timeout. It validates input before
reserving an ADP operation. A definite provider rejection is retained as a
completed error and can be inspected without keeping cleanup pending. A lost
response remains an unknown outcome; receipt recovery never blindly repeats
the paid provider call.

The connector returns both markdown text and structured answer blocks. ADP
preserves the supplied inline URLs and deduplicates the separate source list.
It does not reconstruct links from citation-array positions, which may contain
duplicate entries. Both JSON-RPC errors and MCP `isError` are checked; HTTP 200
alone does not establish success.

See the [AWS connector documentation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-connector-web-answer-tool.html)
for provider availability and usage terms.
