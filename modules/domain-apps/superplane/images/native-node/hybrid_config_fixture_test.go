package configprovider

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestSuperplaneHybridConfig(t *testing.T) {
	path := filepath.Join(t.TempDir(), "nodeconfig.json")
	config := `{"apiVersion":"node.eks.aws/v1alpha1","kind":"NodeConfig","spec":{"cluster":{"name":"example","region":"us-west-2","apiServerEndpoint":"https://example.invalid","certificateAuthority":"Zml4dHVyZQ==","cidr":"10.0.0.0/16"},"kubelet":{"flags":["--node-labels=superplane.ai/capacity=example,superplane.ai/workspace=fixture","--register-with-taints=superplane.ai/capacity=example:NoSchedule"]},"hybrid":{"ssm":{"activationId":"11111111-1111-4111-8111-111111111111","activationCode":"FixtureActivationCode0123456789"}}}}`
	if err := os.WriteFile(path, []byte(config), 0600); err != nil {
		t.Fatal(err)
	}
	provider, err := BuildConfigProvider("file://" + path)
	if err != nil {
		t.Fatal(err)
	}
	value, err := provider.Provide()
	if err != nil {
		t.Fatal(err)
	}
	if value.Spec.Cluster.Region != "us-west-2" || value.Spec.Hybrid.SSM.ActivationCode != "FixtureActivationCode0123456789" {
		t.Fatal("pinned parser lost region or SSM activation")
	}
	if err := os.WriteFile(path, []byte(config[:len(config)-2]+`,"unreviewed":true}}`), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := provider.Provide(); err == nil {
		t.Fatal("pinned parser accepted an unreviewed field")
	}
	if err := os.WriteFile(path, []byte("unknown: true\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := provider.Provide(); err == nil || !strings.Contains(err.Error(), `unknown field "unknown"`) {
		t.Fatalf("pinned parser did not reject the isolated-init fixture: %v", err)
	}
}
