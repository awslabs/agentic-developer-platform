package worker

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/aws/aws-sdk-go/aws/credentials"
	"github.com/aws/aws-sdk-go/aws/credentials/stscreds"
)

type rotatingGatewayIdentity struct {
	value  credentials.Value
	failed bool
}

func (identity *rotatingGatewayIdentity) Retrieve() (credentials.Value, error) {
	if identity.failed {
		return credentials.Value{}, errors.New("private credential failure")
	}
	return identity.value, nil
}

func (*rotatingGatewayIdentity) IsExpired() bool { return false }

func TestCallbackSignsEveryRequestWithRenewedWorkloadIdentity(test *testing.T) {
	test.Setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
	test.Setenv("DEVLAKE_COLLECTION_ENABLED", "true")
	identity := &rotatingGatewayIdentity{value: credentials.Value{
		AccessKeyID: "initial", SecretAccessKey: "synthetic-secret", SessionToken: "first-session",
		ProviderName: stscreds.WebIdentityProviderName,
	}}
	credential := credentials.NewCredentials(identity)
	requests := 0
	server := httptest.NewTLSServer(http.HandlerFunc(func(response http.ResponseWriter, request *http.Request) {
		requests++
		if request.Method != http.MethodPost || request.URL.Path != "/internal/v1/collection-jobs/pickup" ||
			request.Header.Get("X-Amz-Security-Token") != identity.value.SessionToken ||
			request.Header.Get("Authorization") == "" {
			test.Error("callback lacked fresh signed workload identity")
		}
		_, _ = response.Write([]byte(`{"job":null}`))
	}))
	defer server.Close()
	gateway := &Gateway{URL: server.URL, Client: server.Client(), Sign: workloadSigner(credential, "us-east-1")}
	for _, session := range []string{"first-session", "renewed-session"} {
		identity.value.SessionToken = session
		credential.Expire()
		if _, err := gateway.Pickup(context.Background(), "fixture-cell"); err != nil {
			test.Fatal(err)
		}
	}
	identity.value.ProviderName = "StaticProvider"
	credential.Expire()
	if _, err := gateway.Pickup(context.Background(), "fixture-cell"); err != ErrWork {
		test.Fatal("static identity reached callback")
	}
	identity.failed = true
	credential.Expire()
	if _, err := gateway.Pickup(context.Background(), "fixture-cell"); err != ErrWork {
		test.Fatal("credential renewal failure reached callback")
	}
	if requests != 2 {
		test.Fatalf("unexpected callback count: %d", requests)
	}
}
