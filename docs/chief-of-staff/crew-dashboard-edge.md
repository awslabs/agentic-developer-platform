# Crew dashboard edge (issue #7205)

Crew uses a dedicated HTTPS hostname rather than a path below the ADP frontend.
The gateway infrastructure can create one public, host-scoped ALB ingress to the
existing gateway service, a DNS-validated ACM certificate, a Route 53 alias and
`/adp/<env>/gateway/crew-dashboard-origin` for the Crew proxy. The ingress
class preserves the viewer's `Host` header and sets a 300-second ALB idle
timeout; the ALB does not cache responses and supports WebSocket upgrades.
The existing CloudFront frontend and `/api` routes remain separate.

## Activation and recovery

`crew_dashboard_enabled` defaults to `false`: no Crew certificate, DNS record,
public ALB, ingress class or origin parameter is created while it is off.
The operator supplies `crew_dashboard_hostname` (for example,
`crew.team.example.com`) and `crew_dashboard_zone_id` for its public Route 53
zone through private deployment configuration. The gateway and ACM certificate
must be in us-east-1. Do not put a real hostname or zone ID in this repository.
The certificate's DNS validation, HTTPS listener and HTTP-to-HTTPS redirect
are created only when enabled.

**Do not turn the flag on until the gateway's Crew proxy (#7206) authenticates
and authorizes every path on this host.** This ALB targets the shared gateway
service; enabling it without a host-level authorization gate could expose
existing gateway routes. The existing ALB is private, and CloudFront's VPC
origin cannot provide the requested 300-second idle timeout. This design thus
adds a public ALB, exceeding the issue's one-rule cost assumption. The operator
must explicitly review that extra ALB cost and the public ingress before
activating it. The dev hosted zone has not been verified here.

Use the existing `gateway-infra-apply.yml` deployment path after those gates
are met. For recovery, set `crew_dashboard_enabled=false` through the same
private configuration and apply; confirm the new ALB, certificate, DNS alias
and parameter have been removed. Do not change the frontend domain or its
CloudFront distribution.

## Post-deployment checks (operator)

Replace `<crew-host>` with the privately confirmed hostname after both this
infrastructure and the authenticated proxy are deployed. Record results in
private issue evidence, not public documentation.

```bash
curl -i 'https://<crew-host>/api/health'
curl -i 'http://<crew-host>/'
```

The first response must be Crew-proxy JSON (401 without a session or 200 with
a session), never the frontend HTML. The second must redirect to HTTPS (301 or
308). Probe a real Crew SSE or WebSocket endpoint through the host for at least
240 seconds and record whether the connection remains open; the endpoint and
session prerequisites depend on #7206. Run the existing frontend and `/api`
smoke checks from `deploy-frontend.sh` as a separate compatibility check.
Static Terraform checks alone do not establish any of these live results.

Per-user wildcard hosts are **not** provisioned. If that option is selected
later, it needs a separate DNS/certificate and identity-routing design;
changing the shared hostname to a wildcard is not part of this rollout.
