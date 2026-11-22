# Chat access to Product knowledge

Chat uses `chat-sandbox-gateway`, a separate authenticated Gateway deployment.
Door ingress must admit that deployment in `adp-gateway` on TCP 5100. The
sandbox namespace itself remains denied. The Gateway still checks the launch,
owner consent, Product membership and budget, and signs the scoped Door identity.

Platform tool calls do not retry an uncertain transport/server failure. The
request ID is correlation, not server-side deduplication. Knowledge explain waits
up to 45 seconds for the 30-second search and bounded accounting finalization;
its per-turn explain limit remains unchanged.

Door connections have a five-second connect/pool timeout. Only a connection or
pool failure, before HTTP bytes are sent, proves a search was not dispatched.
The existing finalizer releases that request at zero with a `not_started`
activity receipt. Read/write failures and outer cancellation remain unknown,
retaining the existing fail-closed accounting behavior. Redirects and transport
retries are disabled, so connection failures cannot hide an earlier dispatch.

Deploy the maintained `manifests/networkpolicy.yaml` through the Context
release path, Gateway code through the Gateway release and Chat transport
through the Chat worker release. Verify connectivity from the actual Chat
Gateway, then a new admitted Chat question with a cited Product source. A
successful human API call alone does not verify the Chat Gateway path.
