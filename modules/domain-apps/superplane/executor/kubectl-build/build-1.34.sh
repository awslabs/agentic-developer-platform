#!/bin/sh
set -eu
version=v1.34.13+adp.security.1
commit=5bafe0f04b114c29e7bda3bd2d08919a8457b8d7
flags='-s -w'
for package in k8s.io/client-go/pkg/version k8s.io/component-base/version; do
    flags="$flags -X $package.gitVersion=$version -X $package.gitMajor=1 -X $package.gitMinor=34"
    flags="$flags -X $package.gitCommit=$commit -X $package.gitTreeState=dirty"
done
CGO_ENABLED=0 GOWORK=off go build -p 2 -mod=readonly -buildvcs=false -trimpath \
    -ldflags "$flags" -o /out/kubectl ./cmd/kubectl
