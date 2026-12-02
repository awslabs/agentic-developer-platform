// adp-ci is a static helper mounted by the runner into any Linux job image.
// It uses only the job's GitLab ID token, never a human login or host identity.
package main

import (
	"bytes"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

type Context struct {
	Product string `json:"product_id"`
	Project string `json:"project_id"`
	Run     string `json:"run_id"`
	Region  string `json:"aws_region"`
}

func exchange(path string, aws bool) ([]byte, error) {
	base, err := url.Parse(os.Getenv("ADP_GATEWAY_URL"))
	if err != nil || base.Scheme != "https" || base.Hostname() == "" || base.User != nil || base.RawQuery != "" || base.Fragment != "" {
		return nil, errors.New("ADP_GATEWAY_URL must be the deployment's HTTPS gateway URL")
	}
	token := os.Getenv("ADP_CI_ID_TOKEN")
	if token == "" {
		return nil, errors.New("configure ADP_CI_ID_TOKEN with audience adp-gitlab-ci in .gitlab-ci.yml")
	}
	base.Path = strings.TrimRight(base.Path, "/") + "/gitlab/ci/" + path
	body := []byte(`{}`)
	if aws {
		body = []byte(`{"aws":true}`)
	}
	req, err := http.NewRequest("POST", base.String(), bytes.NewReader(body))
	if err != nil {
		return nil, errors.New("invalid gateway request")
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Content-Type", "application/json")
	roots, err := x509.SystemCertPool()
	if err != nil {
		roots = x509.NewCertPool()
	}
	if certificates, err := os.ReadFile("/opt/adp-ci/ca-certificates.crt"); err == nil {
		roots.AppendCertsFromPEM(certificates)
	}
	client := &http.Client{Timeout: 60 * time.Second, Transport: &http.Transport{TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS12, RootCAs: roots}},
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error { return errors.New("gateway redirects are refused") }}
	response, err := client.Do(req)
	if err != nil {
		return nil, errors.New("ADP CI gateway is unavailable")
	}
	defer response.Body.Close()
	data, err := io.ReadAll(io.LimitReader(response.Body, 65537))
	if err != nil || len(data) > 65536 {
		return nil, errors.New("invalid ADP CI response")
	}
	if response.StatusCode != 200 {
		return nil, fmt.Errorf("ADP refused CI access (HTTP %d); check the Product environment, protected ref and connection", response.StatusCode)
	}
	return data, nil
}

func run(args []string) error {
	if len(args) == 0 {
		return errors.New("usage: adp-ci context | run -- command... | aws -- command...")
	}
	if args[0] == "aws-credentials" {
		// AWS credential_process consumes this JSON; never call it in a CI script.
		data, err := exchange("aws", false)
		if err != nil {
			return err
		}
		var credential struct {
			Version                                                int
			AccessKeyId, SecretAccessKey, SessionToken, Expiration string
		}
		if json.Unmarshal(data, &credential) != nil || credential.Version != 1 || credential.AccessKeyId == "" || credential.SecretAccessKey == "" || credential.SessionToken == "" {
			return errors.New("invalid AWS credential response")
		}
		_, err = os.Stdout.Write(data)
		return err
	}
	aws := args[0] == "aws"
	if args[0] != "context" && args[0] != "run" && !aws {
		return errors.New("unknown adp-ci command")
	}
	data, err := exchange("context", aws)
	if err != nil {
		return err
	}
	var context Context
	if json.Unmarshal(data, &context) != nil || context.Product == "" || context.Project == "" || context.Run == "" {
		return errors.New("invalid Product context")
	}
	if args[0] == "context" {
		_, err = os.Stdout.Write(data)
		return err
	}
	if len(args) < 3 || args[1] != "--" {
		return errors.New("specify a command after --")
	}
	env := append(os.Environ(), "ADP_PRODUCT_ID="+context.Product, "ADP_PROJECT_ID="+context.Project, "ADP_CI_RUN_ID="+context.Run)
	if aws {
		if context.Region == "" || strings.ContainsAny(context.Region, "\r\n\t ") {
			return errors.New("AWS environment has no valid region")
		}
		dir, err := os.MkdirTemp("", "adp-ci-")
		if err != nil {
			return err
		}
		defer os.RemoveAll(dir)
		binary, err := os.Executable()
		if err != nil {
			return err
		}
		if strings.ContainsAny(binary, "\"\r\n") {
			return errors.New("invalid helper location")
		}
		config := "[profile adp-ci]\nregion = " + context.Region + "\ncredential_process = \"" + binary + "\" aws-credentials\n"
		configPath := filepath.Join(dir, "config")
		if err := os.WriteFile(configPath, []byte(config), 0600); err != nil {
			return err
		}
		// Do not allow ambient AWS variables to bypass this Product's exchange.
		filtered := []string{}
		for _, item := range env {
			if !strings.HasPrefix(item, "AWS_") {
				filtered = append(filtered, item)
			}
		}
		env = append(filtered, "AWS_CONFIG_FILE="+configPath, "AWS_SHARED_CREDENTIALS_FILE="+filepath.Join(dir, "no-credentials"),
			"AWS_PROFILE=adp-ci", "AWS_SDK_LOAD_CONFIG=1", "AWS_REGION="+context.Region, "AWS_DEFAULT_REGION="+context.Region, "AWS_EC2_METADATA_DISABLED=true")
	}
	command := exec.Command(args[2], args[3:]...)
	command.Env, command.Stdin, command.Stdout, command.Stderr = env, os.Stdin, os.Stdout, os.Stderr
	return command.Run()
}

func main() {
	if err := run(os.Args[1:]); err != nil {
		if failure, ok := err.(*exec.ExitError); ok {
			os.Exit(failure.ExitCode())
		}
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
