# Crew dashboard edge (issues #7205, #7902)

Crew uses a dedicated HTTPS origin rather than a path below the ADP frontend.
The gateway infrastructure offers two shapes for that origin, selected with
`crew_dashboard_edge` once `crew_dashboard_enabled = true`; both write
`/adp/<env>/gateway/crew-dashboard-origin`, which the deployment renders into the
gateway's `CREW_DASHBOARD_ORIGIN`, and both reach the same gateway service, whose
Crew proxy selects the dashboard by the request's `Host` header.

| Mode | `crew_dashboard_edge` | Needs | Edge resources | Idle streams |
|---|---|---|---|---|
| ALB (#7205) | `"alb"` (default) | public Route 53 zone, hostname, frontend custom domain in the same zone | public ALB (own ingress class), DNS-validated ACM certificate, Route 53 alias | 300 s ALB idle timeout |
| CloudFront (#7902) | `"cloudfront"` | nothing public: reuses the frontend's VPC origin to the internal gateway ALB | one distribution on its own `*.cloudfront.net` name | 60 s origin read timeout, kept alive by the proxy's 25 s keepalive |

The existing CloudFront frontend and `/api` routes remain separate in both modes.

## ALB mode

The gateway infrastructure creates one public, host-scoped ALB ingress to the
existing gateway service, a DNS-validated ACM certificate and a Route 53 alias.
The ingress class preserves the viewer's `Host` header and sets a 300-second ALB
idle timeout; the ALB does not cache responses and supports WebSocket upgrades.
This mode remains the choice for accounts that own a public zone and want no
CloudFront hop in the Crew path.

## CloudFront mode

`crew_dashboard_edge = "cloudfront"` creates a dedicated distribution
(`modules/gateway/infra/crew-dashboard-cloudfront.tf`) and none of the ALB-mode
resources: no certificate, no DNS record, no public load balancer, no ingress
class. The distribution uses the frontend's existing VPC origin to the internal
gateway ALB with `Managed-CachingDisabled` and `Managed-AllViewer` (the viewer's
`Host`, cookies, query string and `Upgrade` headers are forwarded, exactly as the
frontend's `/api/*` behaviour already does on the same origin), all HTTP
methods, `https-only` viewers, HTTP/2, no compression, the frontend's price
class, and the frontend's WAF web ACL when one is configured. The SSM origin
becomes `https://<distribution-id>.cloudfront.net`.

Routing assumption: the gateway Ingress (`modules/gateway/k8s/ingress.yaml`)
has path-only rules, so the shared internal ALB forwards every `Host` to
`bedrockgateway:80` on `/`; `/tools*`, `/agent/tools*`, `/api/tools*` and
`/api/agent/tools*` go to `tools-facade` for every Host and are not dashboard
paths. No new ingress is needed.

Preconditions enforced at plan time:

- `crew_dashboard_hostname` and `crew_dashboard_zone_id` must be empty (use
  ALB mode for a hostname).
- `enable_vpc_origin`, `internal_alb_arn` and `internal_alb_dns` must be set,
  which is the ALB second pass (`platform/scripts/wire-gateway-alb.sh` or
  `gateway-infra-apply.yml`). Flip the mode on only on an account where that
  pass has already run.

### Trade-off: 60-second origin read timeout

CloudFront caps a VPC origin's read timeout at 60 seconds. A Crew SSE or
WebSocket stream that stays silent longer than that is closed by the edge and
the dashboard reconnects. The Crew proxy therefore keeps bytes moving while a
stream is idle (`modules/gateway/src/crew/keepalive.py`):

- SSE and other `text/event-stream` bodies receive the comment line
  `: keepalive\n\n` after each idle interval; EventSource clients ignore
  comments, and data chunks are never reordered or split.
- The WebSocket hop to the Crew pod pings at the same interval; the browser hop
  is pinged by the ASGI server itself (uvicorn `ws_ping_interval`, default
  20 s, settable with `UVICORN_WS_PING_INTERVAL`), because ASGI has no ping
  event. Pings are control frames, so message order is untouched.

`CREW_PROXY_KEEPALIVE_SECONDS` sets the interval (default 25, `0` disables).
Keep it below 60 in CloudFront mode; ALB mode also benefits from it against
intermediaries with shorter idle limits. The infrastructure publishes the value
as `/adp/<env>/gateway/crew-proxy-keepalive-seconds` (`crew_proxy_keepalive_seconds`).

### Caveat: cross-site handoff on default domains

The frontend opens Crew by a CORS `fetch` to `https://<crew-origin>/crew/handoff`
(`modules/gateway/frontend/src/services/crewDashboard.ts`), and the response sets
the `adp_crew` cookie with `SameSite=Lax`. Browsers accept a `Lax` cookie from a
cross-origin response only when the request is same-site; ALB mode guarantees
that through its "frontend custom domain in the same zone" precondition.
`cloudfront.net` is a public suffix, so a Crew distribution is cross-site to
every frontend, including another `*.cloudfront.net` name: the cookie is
dropped and the top-level navigation to `/?token=…` answers 409
`crew_handoff_required`. Enabling CloudFront mode for users therefore needs the
handoff to set the cookie during a top-level navigation to the Crew origin
(for example a short-lived signed handoff ticket exchanged on that request).
That change is tracked from #7902's prerequisites and is not part of the edge
itself; do not flip the mode on for users before it lands.

## Activation and recovery

`crew_dashboard_enabled` defaults to `false`: no Crew certificate, DNS record,
public ALB, ingress class, distribution or origin parameter is created while it
is off. In ALB mode the operator supplies `crew_dashboard_hostname` (for
example, `crew.team.example.com`) and `crew_dashboard_zone_id` for its public
Route 53 zone through private deployment configuration; the gateway and ACM
certificate must be in us-east-1. Do not put a real hostname or zone ID in this
repository. In CloudFront mode the operator sets `crew_dashboard_edge =
"cloudfront"` and leaves both empty; `environments/dev/modules/gateway.tfvars`
carries the two lines commented out.

**Do not turn the flag on until the gateway's Crew proxy (#7206) authenticates
and authorizes every path on this origin.** Both edges target the shared gateway
service; enabling either without a host-level authorization gate could expose
existing gateway routes. ALB mode adds a public ALB beyond the issue's one-rule
cost assumption; CloudFront mode adds one distribution. The operator must review
that cost and the public ingress before activating either.

Use the existing `gateway-infra-apply.yml` deployment path after those gates
are met. For recovery, set `crew_dashboard_enabled=false` through the same
private configuration and apply; confirm the ALB, certificate, DNS alias or
distribution, and the parameter have been removed. Do not change the frontend
domain or its CloudFront distribution.

## Post-deployment checks (operator)

Replace `<crew-origin>` with the privately confirmed origin after both this
infrastructure and the authenticated proxy are deployed. Record results in
private issue evidence, not public documentation.

```bash
curl -i 'https://<crew-origin>/api/health'
curl -i 'http://<crew-origin>/'
```

The first response must be Crew-proxy JSON (401 without a session or 200 with
a session), never the frontend HTML. The second must redirect to HTTPS (301 or
308) in ALB mode or be refused (403) in CloudFront mode, which serves HTTPS
viewers only.

Idle-session acceptance (both modes, required in CloudFront mode): open a Crew
dashboard through the edge, start a live view that holds an SSE or WebSocket
connection, and leave the browser idle for 15 minutes. In the browser's network
panel the same connection must remain open for the whole period with zero
reconnects, and a message sent afterwards must arrive on that connection. Run
the existing frontend and `/api` smoke checks from `deploy-frontend.sh` as a
separate compatibility check. Static Terraform checks alone do not establish
any of these live results.

Per-user wildcard hosts are **not** provisioned. If that option is selected
later, it needs a separate DNS/certificate and identity-routing design;
changing the shared origin to a wildcard is not part of this rollout.

## Crew pod handoff contract

The chat-agent rollout may set `ADP_CREW_DASHBOARD_ORIGIN` to a validated HTTPS
origin such as `https://crew.example.test`. When absent, Kiro Crew stays
loopback-only and its custody listener does not start. With the origin set, the
pod binds Kiro Crew to all pod interfaces, renders that origin into the dashboard
configuration and CORS settings, and listens for `POST /mint` on port 5477.
The bind is `0.0.0.0` rather than the proposed pod IP because the pinned Kiro
Crew mint CLI must connect to `127.0.0.1:5476`, and Kiro Crew supports only one
bind address. Kubernetes NetworkPolicy supplies the network boundary; the
custody listener itself still binds only the pod IP.
The `crew-pod-dashboard-ingress` policy allows only `bedrockgateway` pods in
`adp-gateway` to reach ports 5476 and 5477; the existing crew deny-all remains.

The gateway must send a JSON body with `run_id`, `lease_generation`, `user_id`
and a unique UUID `request_id`, plus `X-Adp-Crew-Signature`: a gateway control
envelope with audience `adp-crew-dashboard-mint`, action `dashboard.mint`,
command ID equal to `request_id`, target run/generation equal to the body's
lease identity, principal equal to `user_id`, and body digest of the *exact*
JSON bytes transmitted. The envelope expires within 30 seconds. The pod loads
verification-only keys over its projected-workload-token-authenticated gateway
connection, checks the current signed model decision's owner and generation,
and returns only the link token, its expiry and lease generation. Requests are
single-use; no Kiro Crew login credentials leave the pod. Gateway proxy work
must add `Secure` to forwarded `Set-Cookie` because Kiro Crew only honors
`X-Forwarded-Proto` from loopback. Kiro Crew treats proxied sessions as remote,
so secret reveal stays read-only.
