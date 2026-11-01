# Security worker runtime

The installed Security worker uses `l5_services.runtime:factory`. The gateway's
L5 infrastructure module supplies the selected regional API Gateway stage,
RDS IAM database identity, versioned private archive bucket and owned work
queue. It registers the worker's exact IAM role as the internal `l5-worker`
service, with only `l5:credential-session` as its credential capability. The
repair function uses the same installed assembly but only has database and
queue permissions beyond logging and VPC networking; it cannot invoke the Gateway or access source archives.

The worker signs internal Product and credential-broker requests with its
Lambda execution role. That role is **transport authority only**: it does not
have Security Agent permissions or read provider secrets. Before source
materialization, the worker checks each pinned receipt through the current
Product API under its claimed work lease. Before each provider step, it asks
the broker for a selected-connection session using the run's durable grant,
work ID, lease owner and fence. The broker checks current Product rights and
bounds the session policy by the work lease, even though STS issues a longer
underlying session. Missing registration, lease, binding, readback or broker
response stops the provider step. A queue message never grants authority.

For setup, the broker checks the persisted intent and operation, the selected
configuration, current parent grant and Product rights, and the setup work's
lease owner and fence. It does not bind the reusable parent grant to one setup
attempt. The installed binding adapter requests a scoped session and rechecks
the current work before each native setup call; a revoked grant or replaced
fence cannot authorize another effect. The repair sweep re-enqueues owed setup
and run work from SQL rather than inferring authority from a queue delivery.

The worker uses an IAM-authenticated, TLS-verified RDS connection and places
sealed source archives under an owned prefix in the private, versioned release
bucket. It verifies the object version and digest on read. The regional API
Gateway URL uses a NAT path; an execute-api interface endpoint must not replace
that public regional route. The deployed environment must also permit the
worker's actual source IP through any configured internal-route source filter.
Neither offline fixtures nor artifact publication establish that network
readback or a live provider result.

To check code changes locally, run the Gateway mounted Security fixture, the
L5 runtime and deployment tests, and the mocked Terraform scope test. These
checks substitute offline STS, native provider, storage and Gateway transport
boundaries; installation and live qualification remain separate release work.
