# Gateway database connection pooling

The Kubernetes gateway enables the existing IAM-authenticated PostgreSQL pool
for its long-lived HTTP workers. Without pooling, the approval, budget and rate
limit session providers reset their database engine, and each session establishes
a new connection. Reusing the engine and connections avoids that setup on the
Delivery Flows page and its startup requests. Authorization and accounting still
run for every request; this is not a response or permission cache.

The settings live on the gateway Deployment, not its shared ConfigMap. The
orchestration tick Lambda keeps its default `NullPool` behavior. The pool retains
two connections and permits one overflow connection per worker, with the existing
10-second acquisition timeout, 600-second recycle interval, connection health
check, TLS verification and fresh IAM password callback for new connections.
Authenticated connections need not be closed when their original IAM token
expires; replacement connections receive a current token.

## Capacity and rollout

The default image runs four workers, so the maximum is 12 connections per pod
and 144 at the default 12-pod HPA ceiling. Include terminating pods when budgeting
a rollout: 25 simultaneously live pods would permit 300 connections. That is a
planning example, not a guarantee that overlapping rollouts cannot create more.
Inspect live and terminating pods, database `max_connections`, reserved slots,
other applications and observed usage before deployment. Leave headroom for
migrations, operators and the tick. Recalculate if worker counts, HPA ceilings,
pool settings or deployment concurrency change. The optional LLM proxy profile
has its own worker and pool settings and needs its own capacity calculation.

After rollout, verify the serving source, worker settings and gateway/tick image
parity. Check connection counts, pool acquisition failures, authorization errors,
pod health and the original API/browser latency gates using the
[Delivery Flow validation runbook](delivery-flow-read-validation.md). Repository
tests and isolated connection diagnostics do not establish live page acceptance.

For rollback, set `BG_RDS_POOL_ENABLED=false` on the gateway Deployment and roll
the workers through the supported deployment procedure. Existing in-flight work
must drain; verify restored settings, health and reads. Record the rollback in
the deployment source so the next automated deployment preserves it. Do not
disable TLS verification or relax authorization checks to recover performance.
