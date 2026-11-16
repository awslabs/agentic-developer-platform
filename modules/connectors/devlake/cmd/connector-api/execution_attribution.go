package main

import (
	"crypto/sha256"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"io"
	"os"
	"sync"
)

// The production staging path copies the same manifest into the binary and OCI
// layer. Image attribution is established by independently inspecting that OCI
// layer, never by a caller-supplied image digest or environment variable.
//
//go:embed source-manifest.json
var sourceManifest []byte

type executionAttribution struct {
	Request              profileJob `json:"request"`
	CustomizationCommit  string     `json:"customization_commit"`
	SourceManifestSHA256 string     `json:"source_manifest_sha256"`
	ExecutableSHA256     string     `json:"executable_sha256"`
	ProviderFunction     string     `json:"provider_function"`
}

var executableOnce sync.Once
var executableDigest string

func attribution(input profileJob) *executionAttribution {
	var manifest struct {
		Component           string `json:"component"`
		CustomizationCommit string `json:"customization_commit"`
	}
	if json.Unmarshal(sourceManifest, &manifest) != nil || manifest.Component != "api" || len(manifest.CustomizationCommit) != 40 {
		return nil
	}
	executableOnce.Do(func() {
		path, err := os.Executable()
		if err != nil {
			return
		}
		file, err := os.Open(path)
		if err != nil {
			return
		}
		defer file.Close()
		digest := sha256.New()
		if size, err := io.Copy(digest, io.LimitReader(file, 256*1024*1024+1)); err == nil && size <= 256*1024*1024 {
			executableDigest = hex.EncodeToString(digest.Sum(nil))
		}
	})
	if executableDigest == "" {
		return nil
	}
	function := "profileBroker.read/native-projection"
	if input.Provider == "jenkins" {
		function = "github.com/apache/devlake/plugins/jenkins/api.ADPListRemoteScopes"
	} else if input.Provider == "argocd" {
		function = "github.com/apache/devlake/plugins/argocd/api.ADPListRemoteScopes"
	} else if input.Provider == "sonarqube" {
		function = "github.com/apache/devlake/plugins/sonarqube/api.ADPListRemoteScopes"
	}
	digest := sha256.Sum256(sourceManifest)
	return &executionAttribution{Request: input, CustomizationCommit: manifest.CustomizationCommit,
		SourceManifestSHA256: hex.EncodeToString(digest[:]), ExecutableSHA256: executableDigest, ProviderFunction: function}
}
