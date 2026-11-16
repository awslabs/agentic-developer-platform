#!/bin/sh
# Copy into your repository. Invoke with: /opt/adp-ci/adp-ci aws -- sh ci/build-ecr.sh
# Requires AWS CLI, base64, and the runner's buildctl. Never enable shell tracing.
set +x
set -eu
: "${ECR_REPOSITORY:?Set the repository name provisioned by your application infrastructure}"
: "${CI_COMMIT_SHA:?Run this script in GitLab CI}"
: "${CI_JOB_ID:?Run this script in GitLab CI}"
: "${BUILDKIT_HOST:?This runner needs the rootless container-build release}"

# Repository lookup and login use the Product environment's renewable AWS role.
repository_uri=$(aws ecr describe-repositories --repository-names "$ECR_REPOSITORY" \
  --query 'repositories[0].repositoryUri' --output text)
registry=${repository_uri%%/*}
image="$repository_uri:$CI_COMMIT_SHA-$CI_JOB_ID"
umask 077
DOCKER_CONFIG=$(mktemp -d)
export DOCKER_CONFIG
trap 'rm -rf -- "$DOCKER_CONFIG"' EXIT
trap 'exit 1' HUP INT TERM
password=$(aws ecr get-login-password)
auth=$(printf 'AWS:%s' "$password" | base64 | tr -d '\n')
unset password
printf '{"auths":{"%s":{"auth":"%s"}}}\n' "$registry" "$auth" > "$DOCKER_CONFIG/config.json"
unset auth

/opt/adp-ci/buildctl build --frontend dockerfile.v0 \
  --local "context=${BUILD_CONTEXT:-.}" --local "dockerfile=${DOCKERFILE_DIR:-.}" \
  --output "type=image,name=$image,push=true" \
  --metadata-file build-metadata.json "$@"
# Contains no credentials. Deploy the containerimage.digest in this artifact.
printf 'Built and pushed %s; digest recorded in build-metadata.json\n' "$image"
