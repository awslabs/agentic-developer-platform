import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest


INFRA = pathlib.Path(__file__).resolve().parents[1]


class CrewDashboardRoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.crew = (INFRA / "crew-dashboard.tf").read_text()
        cls.variables = (INFRA / "variables.tf").read_text()

    def test_host_route_targets_gateway_and_publishes_origin(self):
        self.assertRegex(self.crew, r'resource "kubernetes_ingress_v1" "crew_dashboard" \{')
        self.assertIn('host = var.crew_dashboard_hostname', self.crew)
        self.assertIn('name = "bedrockgateway"', self.crew)
        self.assertIn('path      = "/"', self.crew)
        self.assertIn('name  = "/adp/${var.environment}/gateway/crew-dashboard-origin"', self.crew)
        self.assertIn('value = "https://${var.crew_dashboard_hostname}"', self.crew)
        self.assertIn('depends_on = [aws_route53_record.crew_dashboard]', self.crew)

    def test_crew_requires_same_site_frontend_custom_domain(self):
        self.assertIn('var.frontend_domain_name != ""', self.crew)
        self.assertIn('lower(var.frontend_domain_name) == trimsuffix(lower(data.aws_route53_zone.crew_dashboard[0].name), ".")', self.crew)
        self.assertIn('endswith(lower(var.frontend_domain_name), ".${trimsuffix(lower(data.aws_route53_zone.crew_dashboard[0].name), ".")}")', self.crew)
        self.assertIn('SameSite=Lax dashboard cookies work', self.crew)

    def test_crew_host_cannot_fall_through_to_frontend(self):
        self.assertNotIn('module.cloudfront', self.crew)
        self.assertNotIn('module.s3_frontend', self.crew)
        self.assertNotIn('index.html', self.crew)
        self.assertRegex(self.crew, r'count\s+= var.crew_dashboard_enabled \? 1 : 0')
        self.assertRegex(
            self.variables,
            r'variable "crew_dashboard_enabled" \{[^}]*default\s+= false',
        )
        self.assertEqual(
            len(re.findall(r'\bhost\s+= var.crew_dashboard_hostname', self.crew)), 1
        )


class CrewDashboardHttpsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.crew = (INFRA / "crew-dashboard.tf").read_text()

    def test_dns_validated_certificate_is_bound_to_https_listener(self):
        self.assertIn('validation_method = "DNS"', self.crew)
        self.assertIn('zone_id = var.crew_dashboard_zone_id', self.crew)
        self.assertIn('validation_record_fqdns = [aws_route53_record.crew_dashboard_validation[0].fqdn]', self.crew)
        self.assertIn('aws_acm_certificate_validation.crew_dashboard[0].certificate_arn', self.crew)
        self.assertIn('!data.aws_route53_zone.crew_dashboard[0].private_zone', self.crew)
        self.assertIn('endswith(lower(var.crew_dashboard_hostname)', self.crew)

    def test_crew_dns_alias_points_at_its_alb(self):
        self.assertIn('wait_for_load_balancer = true', self.crew)
        self.assertIn('kubernetes_ingress_v1.crew_dashboard[0].status[0].load_balancer[0].ingress[0].hostname', self.crew)
        self.assertIn('name                   = data.aws_lb.crew_dashboard[0].dns_name', self.crew)
        self.assertIn('zone_id                = data.aws_lb.crew_dashboard[0].zone_id', self.crew)

    @unittest.skipUnless(shutil.which("terraform"), "Terraform is required to evaluate the ALB lookup")
    def test_alb_lookup_removes_only_the_dns_suffix(self):
        lookup = re.search(
            r'data "aws_lb" "crew_dashboard" \{.*?^\s+name\s+= ([^\n]+)',
            self.crew,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(lookup)
        hostname_reference = (
            'kubernetes_ingress_v1.crew_dashboard[0].status[0].'
            'load_balancer[0].ingress[0].hostname'
        )
        for name in ('k8s-adpgatew-crewdash-abc123def0', 'crew-alb-42'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                hostname = f'{name}-1234567890.us-east-1.elb.amazonaws.com'
                expression = lookup.group(1).replace(hostname_reference, json.dumps(hostname))
                result = subprocess.run(
                    ['terraform', 'console', '-no-color'],
                    input=expression + '\n',
                    text=True,
                    capture_output=True,
                    cwd=directory,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), name)

    def test_http_listener_cannot_serve_crew_without_tls(self):
        self.assertIn('jsonencode([{ HTTP = 80 }, { HTTPS = 443 }])', self.crew)
        self.assertIn('"alb.ingress.kubernetes.io/ssl-redirect"', self.crew)
        self.assertRegex(self.crew, r'"alb\.ingress\.kubernetes\.io/ssl-redirect"\s+= "443"')
        self.assertRegex(
            self.crew,
            r'"alb\.ingress\.kubernetes\.io/certificate-arn"\s+= aws_acm_certificate_validation\.crew_dashboard\[0\]\.certificate_arn',
        )


class CrewDashboardStreamingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.crew = (INFRA / "crew-dashboard.tf").read_text()

    def test_streaming_uses_a_dedicated_alb_class(self):
        self.assertIn('kind       = "IngressClassParams"', self.crew)
        self.assertIn('scheme = "internet-facing"', self.crew)
        self.assertIn('controller = "eks.amazonaws.com/alb"', self.crew)
        self.assertIn('depends_on = [kubernetes_manifest.crew_dashboard_params]', self.crew)
        self.assertIn('ingress_class_name = kubernetes_ingress_class_v1.crew_dashboard[0].metadata[0].name', self.crew)
        self.assertNotIn('module.cloudfront', self.crew)

    def test_streaming_does_not_revert_to_sixty_second_idle_timeout(self):
        self.assertRegex(self.crew, r'"idle_timeout\.timeout_seconds"\s+= "300"')
        self.assertNotIn('"idle_timeout.timeout_seconds" = "60"', self.crew)
        self.assertNotIn('alb.ingress.kubernetes.io/load-balancer-attributes', self.crew)

    def test_gateway_forwards_host_cookies_and_websocket_upgrade_without_cache(self):
        self.assertIn('"routing.http.preserve_host_header.enabled" = "true"', self.crew)
        self.assertIn('"alb.ingress.kubernetes.io/target-type"', self.crew)
        self.assertIn('name = "bedrockgateway"', self.crew)
        self.assertNotIn('cache_policy_id', self.crew)
        self.assertNotIn('origin_request_policy_id', self.crew)
        self.assertNotIn('Connection = "close"', self.crew)


class CrewDashboardCompatibilityTests(unittest.TestCase):
    def test_disabled_by_default_disables_all_crew_resources(self):
        variables = (INFRA / "variables.tf").read_text()
        self.assertRegex(
            variables,
            r'variable "crew_dashboard_enabled" \{[^}]*default\s+= false',
        )
        crew = (INFRA / "crew-dashboard.tf").read_text()
        blocks = re.findall(
            r'^(?:resource|data) "[^"]+" "crew_dashboard[^"]*" \{'
            r'(.*?)(?=^(?:resource|data) |\Z)',
            crew,
            re.MULTILINE | re.DOTALL,
        )
        self.assertEqual(len(blocks), 10)
        for block in blocks:
            self.assertRegex(block, r'(?m)^\s+count\s+= var.crew_dashboard_enabled \? 1 : 0$')

    def test_existing_frontend_and_api_configuration_is_unchanged(self):
        gateway = (INFRA / "main.tf").read_text()
        cloudfront = (INFRA / "modules/cloudfront/main.tf").read_text()
        self.assertIn('module "cloudfront" {', gateway)
        self.assertNotIn('crew_dashboard', gateway)
        self.assertNotIn('crew_dashboard', cloudfront)
        self.assertIn('path_pattern     = "/api/*"', cloudfront)
        self.assertIn('target_origin_id = local.use_vpc_origin ? local.vpc_origin_id : local.alb_origin_id', cloudfront)
        self.assertIn('target_origin_id = local.s3_origin_id', cloudfront)


if __name__ == "__main__":
    unittest.main()
