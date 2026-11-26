# Authenticate and measure the admitted serving workload

The installed serving runtime requires **`X-Superplane-Token`** on every HTTP
route, including `/healthz`, `/v1/models` and `/v1/chat/completions`. An OpenAI-style
`Authorization: Bearer` header does not satisfy this middleware. Preserve any
additional requirements of the selected installed runtime.

The server-rendered workload names the existing workspace Secret in its `auth`
volume. The Secret's `token` key is mounted read-only at `/run/superplane-auth/token`;
`SUPERPLANE_AUTH_TOKEN_FILE` points to that file in the serving container. Use
that admitted workload's secret/mount through the existing registered connection.
Do not invent a token, select another namespace's Secret, or create an auth bypass.
Read the token in memory inside an original Pod or an authorized private probe,
strip surrounding whitespace, and set exactly one `X-Superplane-Token` header.
Keep it out of command-line arguments, shell tracing, printed headers and receipts.
A probe inside the original serving container can construct the header with:

```python
import os
from pathlib import Path

headers = {
    "Content-Type": "application/json",
    "X-Superplane-Token": Path(os.environ["SUPERPLANE_AUTH_TOKEN_FILE"])
        .read_text().strip(),
}
```

Use the model name and supported request shape from the admitted request. The
rendered manifest gives the original namespace, workload, port and private Service;
use those values instead of assuming a model name or destination. A 401 calls for
checking this header and the admitted secret binding, not another GPU allocation.
A model listing or a Ready Pod alone does not establish inference success.

Separate transport success, generation and task correctness. Use the standard
chat/messages interface with the server's installed tokenizer/template for an
instruction-tuned model; do not guess a raw prompt or hardcode a model-specific
chat template. Choose enough output tokens to evaluate the requested task and
record truncation/finish reasons. HTTP 200 and nonempty text prove a response, not
that an answer is correct. Check expected factual answers or run the requested
code's relevant tests; report correctness separately from load-test throughput.
A raw completions probe with repetitive or truncated text is only transport and
generation evidence until its task result is validated.

Measure the original replicas separately from shared-endpoint routing. A
`kubectl port-forward service/...` selects one backing Pod for that tunnel; it
does not exercise Service load balancing or prove traffic reached every replica.
Use the supported private path to the real Service for routing tests and correlate
requests with the original Pod identities. Per-Pod port-forwards can validate each
replica but only measure that transport. If shared routing cannot be exercised,
report it as unverified instead of labeling one tunnel a group benchmark.

For each measured path, record attempts, successful requests, errors, concurrency,
duration and latency. Require nonempty actual responses from the requested model;
HTTP success, model listing or empty response content alone is insufficient.
Report successful requests per second separately from attempts; report token
throughput only when actual token counts are available. Bound probes by the
approved workload budget and cleanup cutoff. Distinguish transport bottlenecks
from model performance; no additional benchmark service is required.

