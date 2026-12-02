package main

import (
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestRefuseUntrustedGatewayAndMissingJobIdentity(t *testing.T) {
	for _, base := range []string{"", "http://gateway.test", "https://user:password@gateway.test", "https://gateway.test?query=1"} {
		t.Setenv("ADP_GATEWAY_URL", base)
		t.Setenv("ADP_CI_ID_TOKEN", "fixture")
		if _, err := exchange("context", false); err == nil {
			t.Fatal("accepted untrusted endpoint")
		}
	}
	t.Setenv("ADP_GATEWAY_URL", "https://gateway.test")
	t.Setenv("ADP_CI_ID_TOKEN", "")
	if _, err := exchange("context", false); err == nil {
		t.Fatal("accepted missing job identity")
	}
}

func TestTLSExchangeProductContextAndTemporaryAWSConfiguration(t *testing.T) {
	requests := 0
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests++
		if r.Method != "POST" || r.Header.Get("Authorization") != "Bearer test-job" || r.URL.Path != "/gitlab/ci/context" {
			t.Error("request lost its job identity or route")
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"product_id":"product","project_id":"project","run_id":"job","aws_region":"us-east-1"}`))
	}))
	defer server.Close()
	dir := t.TempDir()
	certificate := filepath.Join(dir, "ca.pem")
	if err := os.WriteFile(certificate, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("SSL_CERT_FILE", certificate)
	t.Setenv("ADP_GATEWAY_URL", server.URL)
	t.Setenv("ADP_CI_ID_TOKEN", "test-job")
	t.Setenv("AWS_ACCESS_KEY_ID", "ambient-credential-must-not-be-used")
	t.Setenv("AWS_CONTAINER_CREDENTIALS_FULL_URI", "http://untrusted.example.test")
	t.Setenv("ADP_PRODUCT_ID", "untrusted-product")
	record := filepath.Join(dir, "config-path")
	t.Setenv("TEST_RECORD", record)
	err := run([]string{"aws", "--", "/bin/sh", "-ec", `
test "$ADP_PRODUCT_ID" = product
test "$ADP_PROJECT_ID" = project
test "$ADP_CI_RUN_ID" = job
test "$AWS_PROFILE" = adp-ci
test "$AWS_REGION" = us-east-1
test "$AWS_EC2_METADATA_DISABLED" = true
test -z "$AWS_ACCESS_KEY_ID"
test -z "$AWS_CONTAINER_CREDENTIALS_FULL_URI"
test ! -f "$AWS_SHARED_CREDENTIALS_FILE"
grep -q '^credential_process = ' "$AWS_CONFIG_FILE"
printf '%s' "$AWS_CONFIG_FILE" > "$TEST_RECORD"
`})
	if err != nil {
		t.Fatal(err)
	}
	config, err := os.ReadFile(record)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(string(config)); !os.IsNotExist(err) {
		t.Fatal("temporary AWS configuration was not removed")
	}
	if requests != 1 {
		t.Fatal("unexpected request count")
	}
	server.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { http.Redirect(w, r, "https://foreign.test", 302) })
	if _, err := exchange("context", false); err == nil || !strings.Contains(err.Error(), "unavailable") {
		t.Fatal("followed a redirect")
	}
}
