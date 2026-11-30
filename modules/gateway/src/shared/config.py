from decimal import Decimal
from typing import Any, Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    smart_endpoint_von_url: str = "http://von.smart-gateway.svc.cluster.local:8000/v1/systemone"
    # 0.15 was set against a toy payload (single-letter criteria, a few words of
    # state). Measured live in integration-test against the real criteria text
    # and a realistic ~4000-char task description (~700 packed tokens): von's
    # own forward pass alone was ~156ms in fp32, so classification missed this
    # budget on every real request and silently fell back to the caller's
    # requested model (#9710-latency). Even after the fp16 autocast fix below
    # cut that to ~51-114ms, the full gateway round trip -- a fresh
    # httpx.AsyncClient per call plus this event loop's own concurrent load --
    # still intermittently exceeded 150ms. 0.5 is the value verified live
    # (combined with the fp16 image) to classify every call in a real Claude
    # Code session with zero fallbacks.
    smart_endpoint_von_timeout_seconds: float = 0.5

    # Database - fallback URL for local development (SQLite or password-based PostgreSQL)
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/bedrockgw"

    # RDS IAM Authentication settings
    # When rds_iam_auth=True, the app generates IAM auth tokens instead of using passwords
    rds_iam_auth: bool = False  # Set to True in production with RDS
    rds_host: str = ""  # RDS endpoint hostname (without port)
    rds_port: int = 5432  # RDS port
    rds_username: str = "bgadmin"  # Database username for IAM auth
    rds_dbname: str = "bedrockgateway"  # Database name
    agent_context_dbname: str = "agent_context"  # Knowledge Layer registry DB (Issue #2182)
    rds_tls_verify: bool = True  # Set BG_RDS_TLS_VERIFY=false only for emergency rollback
    # Opt-in for long-lived gateway workers. Lambda/short-lived callers retain NullPool.
    rds_pool_enabled: bool = False
    rds_pool_size: int = Field(default=5, ge=1, le=20)
    rds_pool_max_overflow: int = Field(default=5, ge=0, le=20)
    rds_pool_timeout_seconds: int = Field(default=10, ge=1, le=60)
    rds_pool_recycle_seconds: int = Field(default=600, ge=60, le=3600)
    rds_split_pool_enabled: bool = False
    rds_request_pool_size: int = Field(default=6, ge=1, le=6)
    rds_accounting_pool_size: int = Field(default=4, ge=1, le=4)
    rds_connect_timeout_seconds: int = Field(default=5, ge=1, le=10)
    rds_lock_timeout_ms: int = Field(default=1000, ge=100, le=5000)
    rds_statement_timeout_ms: int = Field(default=8000, ge=1000, le=20000)

    @model_validator(mode="after")
    def validate_split_pool(self) -> "Settings":
        if self.rds_split_pool_enabled:
            if not self.rds_pool_enabled:
                raise ValueError("split RDS pooling requires RDS pooling to be enabled")
            if self.rds_lock_timeout_ms >= self.rds_statement_timeout_ms:
                raise ValueError("RDS lock timeout must be shorter than statement timeout")
        return self

    # Redis (optional)
    redis_url: str | None = None
    # Display-only flow cost summaries; admission always reads the ledger.
    flow_cost_cache_enabled: bool = True
    flow_activity_cache_enabled: bool = True
    flow_read_cache_enabled: bool = True
    request_log_queue_enabled: bool = True

    # Redis / ElastiCache IAM authentication (Issue #4342)
    # ElastiCache has the `default` user disabled and an IAM-auth user provisioned,
    # so connections must present a SigV4 token as the password. Mirrors the
    # rds_iam_auth switch above; false keeps local dev / docker-compose passwordless.
    redis_iam_auth: bool = False
    redis_username: str = ""  # Provisioned ElastiCache IAM-auth user name
    redis_cache_name: str = ""  # Replication group id — what the token is signed against

    # AWS
    aws_region: str = "us-east-1"
    oauth_workload_name: str = ""
    oauth_return_url: str = ""
    atlassian_config_ref: str = ""
    atlassian_contract_revision: str = ""
    atlassian_metadata_sha256: str = ""
    atlassian_identity_compatibility_verified: bool = False
    github_pat_grace_days: int = Field(default=30, ge=0)
    # Tenant -> workspace -> AWS EC2 read-only validation profile. Empty grants
    # no validation capability; deployment supplies actual placement identifiers.
    credential_validation_profiles: str = "{}"

    # Auth
    api_key_duration_hours: int = 12
    helper_token_duration_minutes: int = 5
    token_secret_key: str = ""  # Required for JWT signing, must be set via BG_TOKEN_SECRET_KEY env var

    # Cognito OAuth Configuration
    cognito_user_pool_id: str = ""  # e.g., "us-east-1_5rYm3yrrY"
    cognito_client_id: str = ""  # Cognito app client ID
    # CLI-specific app client (web CLI login). Short refresh validity +
    # rotation, minted by src/auth/cli_login.py. Empty = feature disabled
    # (endpoints 503) — safe before the Terraform that creates it applies.
    cognito_cli_client_id: str = ""
    cognito_agent_client_id: str = ""
    cognito_gitlab_client_id: str = ""
    cognito_pentest_client_id: str = ""
    agent_clients_table: str = ""
    # Either a hosted-UI domain PREFIX ("bedrockgw-dev-auth") or a custom-domain
    # FQDN ("auth.example.com"). Consumers distinguish them on the presence of a
    # dot, since a prefix is a single DNS label — see agent_service.py, which
    # builds the agent M2M token endpoint from this value. Setting a prefix once a
    # custom domain has replaced it yields a host that no longer exists, and the
    # failure surfaces only when an agent attempts a token exchange.
    cognito_domain: str = ""
    apigw_provenance_secret: str = ""

    # Server
    host: str = "0.0.0.0"
    port: int = 8080
    log_level: str = "INFO"

    # CloudWatch (optional)
    cloudwatch_log_group: str | None = None

    # API Gateway Auth Trust
    # When true, accepts X-Auth-Source and X-Agent-* headers from API Gateway
    # Only enable this for API Gateway routes (where Lambda authorizer sets headers)
    trust_apigw_headers: bool = False

    # Issue #260: DynamoDB Agent Registry Table
    # Used for IAM-authenticated agents via API Gateway /agent/* path
    # FastAPI reads IAM identity from API Gateway headers and looks up agent in DynamoDB
    agent_registry_table: str = ""

    # Issue #144: Tracing Configuration
    # Phase 1: Timing headers (always enabled by default)
    timing_header_enabled: bool = True

    # Phase 2: OpenTelemetry/X-Ray distributed tracing (opt-in)
    otel_enabled: bool = False
    otel_service_name: str = "bedrock-gateway"
    otel_exporter_endpoint: str = "http://localhost:4317"

    # Issue #446: Magic-link signing key. Signs the single-use identity-linking
    # tokens issued by src/auth/vault_routes.py and src/internal/routes.py.
    #
    # Issue #5656 (A05): this NO LONGER falls back to token_secret_key. The
    # fallback meant one key served two unrelated purposes, so neither could be
    # replaced without the other: containing a leaked magic-link token required
    # rotating the session-signing key, which signs out every user on the
    # platform. It also let an environment look configured while silently running
    # on the session key, giving operators no signal that the separation they
    # believed in did not exist. An "iss" check does not make two purposes safe on
    # one key — it constrains what a *verifier* accepts, not what rotating the key
    # breaks, and a symmetric key that signs both is one blast radius either way.
    #
    # Unset now means the magic-link endpoints answer 503 not_configured rather
    # than signing with the session key. Set BG_MAGIC_LINK_SECRET to its own
    # high-entropy secret; it is supplied via secretKeyRef in
    # modules/gateway/k8s/deployment.yaml (key magic-link-secret) and generated by
    # .github/workflows/gateway-deploy.yml. Rotation procedure and the cutover
    # required for environments still on the old fallback:
    # docs/runbooks/gateway-secret-rotation.md
    magic_link_secret: str = ""

    # Issue #446: Internal API shared secret for Lambda → gateway calls.
    # Set BG_INTERNAL_API_KEY to a high-entropy secret in production.
    # The gateway validates X-Internal-Api-Key on all /internal/* endpoints.
    internal_api_key: str = ""

    # Issue #446: Base URL for magic-link landing page, e.g. "https://gateway.example.com"
    # Defaults to empty; tests inject directly.
    gateway_base_url: str = ""

    # Issue #137: Vault Phase 4 — enable credential MCP tools + adp-cred CLI.
    # When False, vault tools are not registered in the chat-agent and
    # adp-cred CLI returns 503 on every invocation.
    enable_user_credentials: bool = False

    # Issue #136: Vault Phase 3 — internal credential delivery paths.
    # When False (default), POST /internal/v1/credential-raw-read returns 403.
    # Enable per-org in production only after security review.
    vault_raw_read_enabled: bool = False

    # S3 bucket used by the credential-materialize path to stage short-lived
    # credential files for agent tmpfs writes.  Must be set in production.
    vault_materialization_bucket: str = ""

    # Issue #1158: Host allowlist for /internal/v1/proxy-request (SSRF mitigation).
    # Comma-separated list of allowed target hosts. Supports exact match and
    # wildcard prefix (e.g. "*.atlassian.net"). Empty = deny-all (fail-closed).
    vault_proxy_host_allowlist: str = ""
    # When True, only https:// URLs are accepted by the proxy-request endpoint.
    vault_proxy_require_https: bool = True

    # Issue #4076: Credential->host egress binding. When True, a credential whose
    # service appears in SERVICE_HOST_BINDINGS (see internal/credential_egress.py)
    # may only be injected into requests to that service's own hosts; anything
    # else is 403 + an audit row. Enforced by default. Explicit False selects
    # shadow mode: violations are logged (WARN) but allowed. Use only for a
    # temporary compatibility review or rollback.
    # Services with no map entry are never bound (the service column is
    # deliberately free-form); the host allowlist above remains their control.
    vault_enforce_credential_host_binding: bool = True

    # Issue #466: Well-known UUID for the adp-default free-tier tenant.
    # Every environment uses the same UUID so seed scripts and code agree.
    adp_default_org_id: str = "00000000-0000-4000-a000-000000000001"

    # Issue #465: GitHub App identity — the single App this deployment installs +
    # authenticates as for the "Link GitHub" / install flow and agent webhooks.
    # MUST be configured per deployment (set BG_GITHUB_APP_SLUG / BG_GITHUB_APP_ID
    # / BG_GITHUB_APP_PRIVATE_KEY via the gateway configmap + secret). There is no
    # hardcoded default on purpose: a wrong/empty value silently pointing the UI
    # at some other App is how the install flow breaks (the UI offers App X while
    # the gateway holds App Y's key → installs never attach). Empty = unconfigured;
    # the connections endpoints fail loudly rather than guess.
    github_app_slug: str = ""  # e.g. "adp-agent-platform" (the github.com/apps/<slug>)
    github_app_id: str = ""  # numeric GitHub App ID
    github_app_private_key: str = ""  # PEM-encoded RSA private key

    # Issue #2709: bedrock-mantle passthrough for OpenAI Responses-API traffic.
    # Lets Codex (and future OpenAI-model clients) route through the gateway so
    # OpenAI tokens get the same per-tenant metering + model-allowlist governance
    # that Claude traffic gets today. Route: POST /openai/v1/responses.
    mantle_enabled: bool = False  # Master switch; route returns 503 until enabled.
    # Base URL of the mantle endpoint WITHOUT the trailing path. The route appends
    # the GPT-5.5 quirk path itself ("/openai/v1/responses"). {region} is substituted
    # from mantle_region if the literal "{region}" appears in the value.
    #
    # This is AWS Bedrock's OpenAI-compatible endpoint, which lives on the same
    # host family as the native Bedrock runtime (bedrock-runtime.<region>.amazonaws.com).
    # It replaces the earlier preview host bedrock-mantle.<region>.api.aws, which
    # only served a curated model subset (e.g. gpt-5.6-sol) and never picked up
    # newer models like gpt-6-astra (returned 404 "model does not exist"). Unlike
    # that preview host, bedrock-runtime serves OpenAI models ONLY via inference
    # profiles, so bare on-demand ids are rejected — see
    # mantle_inference_profile_prefix below, which restores the bare-id UX.
    mantle_base_url: str = "https://bedrock-runtime.{region}.amazonaws.com"
    mantle_region: str = "us-east-1"
    # Request-sized reservations include a conservative margin. Disable to
    # reserve the entire published model context on every Responses call.
    responses_request_estimates_enabled: bool = True
    # A thinking model can leave the upstream response body quiet for minutes.
    # Downstream SSE keep-alives do not extend HTTPX's upstream read deadline.
    mantle_stream_read_timeout_seconds: float = Field(default=600.0, gt=0, le=3600, allow_inf_nan=False)
    mantle_operation_timeout_seconds: float | None = Field(default=None, gt=0, le=1440, allow_inf_nan=False)
    mantle_stream_finalization_timeout_seconds: float = Field(default=3.0, gt=0, le=3.0, allow_inf_nan=False)
    bedrock_stream_operation_timeout_seconds: float | None = Field(default=None, gt=0, le=1440, allow_inf_nan=False)
    # Geo prefix for the cross-region inference profile the mantle route forwards
    # under. bedrock-runtime rejects bare foundation-model ids for the flagship
    # OpenAI families on this path ("Invocation ... with on-demand throughput isn't
    # supported. Retry ... with an inference profile") — gpt-5.6-*/gpt-6-* are
    # invocable ONLY via their inference profile (us.openai.*, global.openai.*, ...).
    # To keep the caller's id stable (Codex/config keep using bare openai.gpt-6-astra)
    # the route rewrites the FORWARDED body's model to "<prefix>.<model>" before
    # signing, while metering/pricing stay keyed on the bare id. Set to "" to
    # disable the rewrite (e.g. to point back at a host that maps bare ids itself).
    # Values: the Bedrock geo prefix for mantle_region — "us", "eu", "apac", or
    # "global". On-demand models are exempted via mantle_on_demand_models below.
    mantle_inference_profile_prefix: str = "us"
    # Comma-separated globs of OpenAI models invoked ON-DEMAND with the bare id (no
    # inference profile exists for them, so the geo-prefix rewrite above must skip
    # them — prefixing would yield an invalid id). The gpt-oss family is on-demand;
    # the gpt-5.6/gpt-6 flagship families are inference-profile-only and SHOULD be
    # prefixed, so they are deliberately NOT listed here. New flagship models thus
    # get the profile prefix automatically; only add a pattern here if a future
    # model is genuinely on-demand on the Responses API.
    mantle_on_demand_models: str = "openai.gpt-oss*"
    # Upstream auth is SigV4 ONLY (operator decision 2026-07-03; spike #2703 §4-5
    # verified mantle accepts SigV4 with signing name "bedrock"). The gateway pod
    # signs with its ambient IRSA credential chain — no API keys, no Secrets
    # Manager entry. There is no selectable auth mode.
    # Comma-separated glob patterns of OpenAI model IDs the route will serve
    # (e.g. "openai.gpt-5.5,openai.*"). Used to validate the requested model
    # before proxying; per-tenant access is still enforced via the model allowlist.
    mantle_allowed_models: str = "openai.*,global.moonshotai.kimi-k3,us.moonshotai.kimi-k3"

    # PMM-03 / D3: production organization and team model-access policy.
    # JSON object keyed by ``org_id`` or ``org_id:team_id`` with canonical
    # model glob lists as values.  The gateway deployment renders this from
    # SSM; an absent key inherits the versioned platform baseline, while a
    # present empty list denies all models for that scope.
    model_allowed_models_config: dict[str, list[str]] = Field(default_factory=dict)
    product_onboarding_model_id: str = ""

    # DynamoDB table name for webhook-events (used by credential binding to
    # resolve authorized_user_id). Set via SSM in prod.
    webhook_events_table: str = "adp-dev-webhook-events"

    # Issue #5663 (A09): per-route enforcement of server-derived identity on the
    # internal plane. Each value selects log-only (False) or enforce (True) for ONE
    # route, so the rollout can watch that route's deny counter before flipping it
    # and roll back by configuration without a redeploy.
    #
    # Defaults are deliberately split by whether enforcing can strand a live caller:
    #
    #   * Repository binding on the token mint has NO flag at all. Both of its
    #     outcomes — requested repository differs from the run's, and the run has no
    #     server-recorded repository — are refused unconditionally. Neither shape has
    #     a legitimate caller (see _assert_token_repo_binding for the per-producer
    #     evidence), so there is no compatibility window to stage, and a switch able
    #     to disable the check would only reintroduce the escalation it closes. The
    #     two flags that used to gate it were removed after review: an absent
    #     server-side fact must not resolve to "allowed" because a counter recorded
    #     it.
    #
    #   * The status callback defaults to log-only for ONE case: a request that
    #     presents no signed callback grant at all. The grant is minted by
    #     dispatch_ingestion() and travels in the SQS envelope, so messages already
    #     queued and the ingestion image currently in service (it ships on its own
    #     build pipeline) carry none; refusing them on this commit would stall
    #     indexing status for every asset in flight. Consumer order is gateway ->
    #     ingestion image -> this flag.
    #
    #     This flag does NOT gate the binding itself. On the default configuration a
    #     presented grant is always verified, a grant that fails verification is
    #     always refused, a grant for another asset is always refused, and the tenant
    #     bound into the UPDATE is always the GRANT's tenant — body.tenant_id is only
    #     ever a checked assertion and can no longer select a row. What the flag
    #     selects is whether the absence of server-owned authority is refused or
    #     counted as unresolved.
    #
    #   * Provenance chain attribution has NO flag either, for the same reason as the
    #     token mint. It used to have one, defaulting to log-only, on the theory that
    #     a chain aged out of the webhook-events TTL might otherwise lose audit rows.
    #     But the caller chooses `correlation_id`, so "the chain did not resolve" was
    #     a state the caller could always produce — and the log-only default meant
    #     even a RESOLVED contradiction was merely counted. Both halves are now
    #     unconditional, and the unresolvable case binds to a narrower server-owned
    #     fact (the actor's own org record) instead of being waved through. A switch
    #     able to disable that would restore the escalation; see
    #     _assert_chain_attribution for the per-producer compatibility evidence.
    enforce_status_callback_tenant: bool = False

    # Issue #3989: IAM role-name prefixes reserved for platform-owned roles.
    # An agent-registry row resolves ANY registered role_arn to an authenticated
    # `service` identity in that row's org (src/auth/agent_registry.py), and
    # role_arn is unique. Registering a platform-owned role (e.g.
    # "adp-dev-agent-runner-role") would therefore bind the platform's own CI
    # role into an attacker-chosen org AND squat the ARN so the legitimate row can
    # never be created. Role names starting with any of these prefixes are
    # rejected on every registry write regardless of caller privilege.
    # Comma-separated; matched case-insensitively against the role NAME (the ARN
    # segment after "role/", path stripped).
    reserved_role_name_prefixes: str = "adp-,bedrockgw-"

    # Issue #2918: Gate Base.metadata.create_all behind this flag.
    # Default False in deployed envs (migrations are the single source of truth).
    # Set True only for docker-compose / local dev where alembic isn't run on startup.
    db_auto_create: bool = False

    # Issue #4144: gate inference on approval (org assignment). When True, a human
    # caller with no org assignment (resolved from Postgres, not just the JWT
    # claim) is rejected with a 409 on the enforced spend paths. Platform admins
    # and agents/service accounts are exempt. Set BG_ENFORCE_ORG_ASSIGNMENT=false
    # to roll back (checked per-request, so a pod recycle is enough; no rebuild).
    #
    # #5666 (A11): default flipped False -> True. "Enable per-env after smoke" left
    # the only server-side proof of approval on the paid paths switched OFF by
    # default, so the documented protection was not the shipped behaviour and a
    # fresh environment billed un-approved callers. A security control whose
    # default is off is a control nobody has. The SPA's "request access" screen is
    # not a substitute: it is client-side and a direct curl/SDK caller never sees
    # it.
    enforce_org_assignment: bool = True

    # #5666 (A11): break-glass for the approval check's fail-CLOSED behaviour.
    # When the approval lookup itself raises, the request is denied with a
    # retryable 503 (approval_check_unavailable) rather than admitted. Set
    # BG_APPROVAL_FAIL_OPEN=true only as a conscious incident decision to trade the
    # gate for availability; it is logged and metered separately
    # (ApprovalCheckFailedFailOpen) so it cannot be left on unnoticed.
    #
    # Default False. Note the exemption order in the middleware means platform
    # admins, agents and humans with a populated org claim never reach the DB read
    # at all, so a database outage cannot lock them out regardless of this flag.
    approval_fail_open: bool = False

    # Issue #4743 (#4692 · R2): per-principal Bedrock account routing, SHADOW MODE.
    # When True the resolution ladder (user > team > org > platform) runs on the
    # settlement path and its answer is recorded in usage_logs.bedrock_account_id.
    # It does NOT change where any request goes — the call is already signed and
    # sent by the time this runs, with the platform account's ambient IRSA
    # credentials, exactly as on main. Enforcement is #4744 (R3).
    #
    # Default True: with zero mappings configured the existence gate makes this
    # cost zero queries per model call, and the captured column is what #4744 is
    # gated on — an operator has to be able to see what routing *would* do before
    # being asked to let it happen. Set BG_BEDROCK_ROUTING_SHADOW_MODE=false to
    # stop observing (read per-request, so a pod recycle is enough; no rebuild).
    bedrock_routing_shadow_mode: bool = True

    # Issue #4743: the account the gateway's own IRSA credentials belong to — the
    # answer for the platform rung, i.e. every call today. Configured rather than
    # discovered because a live sts:get_caller_identity on the settlement path
    # would add a network hop to every request that resolves to platform (which,
    # before any mapping exists, is all of them).
    #
    # Empty means "not captured": the platform rung still resolves, but the column
    # is left NULL rather than filled with a guess. NULL is a truthful "we did not
    # capture this"; a fabricated account id reads as evidence and would mislead
    # exactly the audit this column exists to support.
    platform_bedrock_account_id: str = ""

    # Exact IAM role ARNs inside the platform's own AWS accounts that the platform
    # administrator has arranged for engine operations (deploy/verify targets that
    # live in the platform account, e.g. the dev AgentCore tools gateway). A role
    # listed here may be registered as a personal AWS connection even though its
    # account is a platform account; every other platform-account role is still
    # refused (`platform_account_not_allowed`). The connection is only usable once
    # the role's trust policy names the connection's ExternalId and the owner's
    # `adp:user_id` tag, exactly like a customer-account connection, so listing an
    # ARN here grants nothing by itself. Comma-separated; empty means none.
    platform_operator_role_arns: str = ""

    # Issue #4744: how long an assumed destination session is requested for, and
    # how early to refresh it. Same values and same reasoning as the pool's
    # PoolSettings (src/pool/config.py:42-46), which the design note (§2.3) says to
    # reuse verbatim: refresh BEFORE expiry rather than expiring into a failed
    # call, because under fail-closed an expired credential is an outage rather
    # than a retry.
    bedrock_routing_session_duration_seconds: int = 3600
    bedrock_routing_credential_refresh_margin_seconds: int = 300

    # Issue #4744: LRU bound on the destination credential cache. The key is the
    # full identity tuple (§2.3), so the key space grows with the number of
    # DISTINCT (org, role, region, rung) destinations — not with the number of
    # users, since principals mapped to the same destination share an entry
    # legitimately. The dead pool cache it replaces was an unbounded dict, which
    # was fine for a static 2-account pool and is a memory-growth problem the
    # moment the key space is principal-dependent.
    bedrock_routing_credential_cache_size: int = 256

    # PMM-03: paid harness probes are admitted only when all four controls are
    # explicitly non-zero/configured.  These defaults make a fresh deployment
    # incapable of reserving a slot or releasing destination credentials.
    model_probe_enabled: bool = False
    # Optional operator scope for a bounded qualification run. Catalogue and
    # destination admission still apply; unknown IDs never become candidates.
    model_probe_model_allowlist: list[str] = Field(default_factory=list)
    # Keep this aligned with the worker's independent 100-claim hard stop.
    model_probe_max_slots_per_cycle: int = Field(default=0, ge=0, le=100)
    model_probe_budget_usd_per_cycle: Decimal = Field(default=Decimal("0"), ge=0)
    model_probe_max_budget_usd_per_attempt: Decimal = Field(default=Decimal("0"), ge=0)
    model_probe_slot_ttl_seconds: int = Field(default=120, ge=10, le=900)
    model_probe_cycle_ttl_hours: int = Field(default=24, ge=1, le=168)
    model_probe_evidence_ttl_hours: int = Field(default=48, ge=1, le=720)
    model_probe_timeout_seconds: int = Field(default=30, ge=1, le=300)

    # Model policy posture for chat (#7997): how the delegated chat decision route
    # (/v1/chat/model/decision) treats the live model-policy decision.
    #   enforced  - a verified, enforcing decision backed by fresh invocability
    #               evidence is required; otherwise the turn is refused (503).
    #   advisory  - the decision is produced, signed and journaled as today, but a
    #               rejected or unverified evidence check (probing_disabled,
    #               evidence_stale, ...) no longer refuses the turn: the persona's
    #               resolved model is returned with posture "advisory",
    #               posture_verified false and the rejection reason in the body.
    #   off       - no invocability evidence is consulted; posture "off".
    # Tenant/persona allowlist refusals (not_permitted) refuse in every posture.
    # Rendered from SSM /adp/<env>/gateway/chat-model-policy-posture.
    chat_model_policy_posture: Literal["off", "advisory", "enforced"] = "advisory"

    @model_validator(mode="before")
    @classmethod
    def ignore_retired_routing_switch(cls, values: Any) -> Any:
        """Accept legacy .env files without restoring a routing bypass.

        Dotenv includes unknown keys even after their setting is removed. Ignore
        this retired key only; keep validation of other unknown settings strict.
        """
        if isinstance(values, dict):
            retired = {"bedrock_routing_enforce", "bg_bedrock_routing_enforce"}
            return {key: value for key, value in values.items() if key not in retired}
        return values

    model_config = {"env_prefix": "BG_", "env_file": ".env"}


def get_settings() -> Settings:
    return Settings()
