package tracker

import (
	"testing"

	"sigs.k8s.io/yaml"
)

func TestSuperplaneTrackerSerialization(t *testing.T) {
	for _, source := range []ContainerdSourceName{ContainerdSourceNone, ContainerdSourceDistro, ContainerdSourceDocker} {
		for _, iptables := range []bool{false, true} {
			value := &Tracker{Artifacts: &InstalledArtifacts{
				Containerd: source, CniPlugins: true, IamAuthenticator: true,
				ImageCredentialProvider: true, Iptables: iptables,
				Kubectl: true, Kubelet: true, Ssm: true,
			}}
			actual, err := yaml.Marshal(value)
			if err != nil {
				t.Fatal(err)
			}
			iptablesValue := "false"
			if iptables {
				iptablesValue = "true"
			}
			expected := "Artifacts:\n" +
				"  CniPlugins: true\n" +
				"  Containerd: " + string(source) + "\n" +
				"  IamAuthenticator: true\n" +
				"  IamRolesAnywhere: false\n" +
				"  ImageCredentialProvider: true\n" +
				"  Iptables: " + iptablesValue + "\n" +
				"  Kubectl: true\n" +
				"  Kubelet: true\n" +
				"  Ssm: true\n"
			if string(actual) != expected {
				t.Fatalf("upstream tracker format differs: %q", actual)
			}
		}
	}
}
