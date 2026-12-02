mock_provider "aws" {}

variables {
  account_id        = "123456789012"
  aws_region        = "us-east-1"
  environment       = "dev"
  private_zone_name = "dev.example.internal"
  gitlab_domain     = "gitlab.dev.example.internal"
}

# Use the real TLS provider to generate a CA and signed leaf locally. Only the
# AWS provider is mocked; no certificate is uploaded during this test.
run "generate_private_chain" {
  command = apply
  assert {
    condition     = tls_cert_request.endpoint.dns_names == tolist([var.gitlab_domain]) && !tls_locally_signed_cert.endpoint.is_ca_certificate
    error_message = "The endpoint must be an exact-host server certificate, never a CA or wildcard."
  }
  assert {
    condition     = tls_self_signed_cert.ca.is_ca_certificate && tls_locally_signed_cert.endpoint.ca_cert_pem == output.root_certificate_pem && output.root_certificate_sha256 == sha256(output.root_certificate_pem)
    error_message = "Exporter trust must bind the separate CA that signed the leaf."
  }
  assert {
    condition     = aws_acm_certificate.endpoint.certificate_body == tls_locally_signed_cert.endpoint.cert_pem && aws_acm_certificate.endpoint.certificate_chain == output.root_certificate_pem
    error_message = "ACM must receive the endpoint and its full CA chain."
  }
}

run "reject_foreign_zone" {
  command = plan
  variables { gitlab_domain = "gitlab.other.internal" }
  expect_failures = [var.gitlab_domain]
}

run "reject_wildcard" {
  command = plan
  variables { gitlab_domain = "*.dev.example.internal" }
  expect_failures = [var.gitlab_domain]
}
