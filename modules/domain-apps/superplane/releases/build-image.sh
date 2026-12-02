#!/usr/bin/env bash
# Builds only the selected Superplane component from maintained ADP source.
#
# U22 (#5326) transferred the three components into this repository, so the build context is
# an in-repository directory instead of source staged from a repository ADP cannot read.
# The former `releases/source/` staging area and its `.superplane-revision` marker are gone:
# there is nothing to stage when the source is already in the checkout, and a marker file
# asserting a revision was only ever a stand-in for source we could not obtain.
#
# What replaces that marker is a stronger check, because it verifies the thing rather than a
# note about it: the build context must be the maintained directory the LOCK names, it must
# contain that component's Dockerfile, and it must not be the read-only reference snapshot.
#
# ORIGIN_REVISION is provenance, not a fetch target — it labels the image with the upstream
# revision the source was transferred from. IMAGE_TAG is passed separately by the lane,
# because after the transfer the ADP commit is what identifies a rebuild: two ADP commits
# can now produce two different images from the same origin revision, so tagging by origin
# would make the second build silently overwrite the first.
set -euo pipefail
component="${1:?component required}"
case "$component" in
  superplane-api|superplane-controller|superplane-platform-monitor|superplane-executor|superplane-paid-worker|skypilot-api|superplane-serving) ;;
  *) echo "Unknown Superplane component" >&2; exit 1 ;;
esac
[[ "${ORIGIN_REVISION:-}" =~ ^[0-9a-f]{40}$ ]] || { echo "Invalid origin revision" >&2; exit 1; }
expected_source="src/$component"
case "$component" in
  superplane-executor|superplane-paid-worker) expected_source="executor" ;;
  skypilot-api) expected_source="images/skypilot" ;;
  superplane-serving) expected_source="images/serving" ;;
esac
[[ "${SOURCE_PATH:-}" == "$expected_source" ]] || { echo "Invalid source scope" >&2; exit 1; }
expected_repository="adp-$component"
[[ "$component" != skypilot-api ]] || expected_repository=adp-superplane-skypilot
# Workload execution images share the existing app-owned executor repository.
[[ "$component" != superplane-serving ]] || expected_repository=adp-superplane-executor
[[ "${ECR_REPO:-}" == "$expected_repository" ]] || { echo "Invalid ECR scope" >&2; exit 1; }
[[ "${ACCOUNT_ID:-}" =~ ^[0-9]{12}$ ]] || { echo "Invalid target account" >&2; exit 1; }
[[ "${AWS_REGION:-}" =~ ^[a-z]{2}(-[a-z]+)+-[0-9]+$ ]] || { echo "Invalid region" >&2; exit 1; }
[[ "${IMAGE_TAG:-}" =~ ^[0-9a-f]{40}$ ]] || { echo "Invalid image tag" >&2; exit 1; }
expected_registry="$ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com"
[[ "${REGISTRY:-}" == "$expected_registry" ]] || { echo "Registry/account mismatch" >&2; exit 1; }

# The maintained build context. Recomputed here from the module root rather than taken from
# the environment, so a caller cannot redirect this script at an arbitrary directory by
# exporting a different SUPERPLANE_SOURCE_DIR; if the lane passes one, it must agree.
maintained_root="modules/domain-apps/superplane"
context="$maintained_root/$SOURCE_PATH"
[[ "${SUPERPLANE_SOURCE_DIR:-$context}" == "$context" ]] || { echo "Build context does not match the maintained source path" >&2; exit 1; }
[[ -d "$context" && ! -L "$context" ]] || { echo "Maintained source directory missing" >&2; exit 1; }
[[ -f "$context/Dockerfile" && ! -L "$context/Dockerfile" ]] || { echo "Component Dockerfile missing" >&2; exit 1; }
# The reference snapshot is read-only evidence and must never become a build context.
[[ "$context" != *"ai-super-plane"* ]] || { echo "Refusing to build from the reference snapshot" >&2; exit 1; }

build_context="$context"
build_options=()
registry_tag="$IMAGE_TAG"
if [[ "$component" == superplane-serving ]]; then
  serving_runtime="${SERVING_RUNTIME:-vllm}"
  case "$serving_runtime" in
    vllm) serving_base="${VLLM_BASE_IMAGE:-}" ;;
    strands-decider)
      serving_base="${STRANDS_BASE_IMAGE:-}"
      build_options+=(--file "$context/Dockerfile.strands") ;;
    *) echo "Unsupported serving runtime" >&2; exit 1 ;;
  esac
  [[ "$serving_base" =~ ^[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}$ ]] || { echo "Serving requires a digest-pinned runtime base" >&2; exit 1; }
  build_options+=(--build-arg "BASE_IMAGE=$serving_base" --label "org.opencontainers.image.base.name=$serving_base")
  registry_tag="serving-$IMAGE_TAG-${serving_base##*@sha256:}"
  [[ "$serving_runtime" == vllm ]] || registry_tag="serving-strands-$IMAGE_TAG-${serving_base##*@sha256:}"
fi
if [[ "$component" == skypilot-api ]]; then
  [[ -z "${PYTHON_IMAGE:-}" ]] || { echo "SkyPilot uses its maintained base pins" >&2; exit 1; }
  if [[ -n "${SKYPILOT_EXISTING_BASE:-}" ]]; then
    [[ "$SKYPILOT_EXISTING_BASE" =~ ^${expected_registry//./\.}/adp-superplane-skypilot@sha256:[a-f0-9]{64}$ ]] || { echo "Existing SkyPilot base must be an exact digest in the selected repository" >&2; exit 1; }
    build_options+=(--file "$context/Dockerfile.nebius-existing" --build-arg "SKYPILOT_EXISTING_BASE=$SKYPILOT_EXISTING_BASE"
      --label "org.opencontainers.image.base.name=$SKYPILOT_EXISTING_BASE"
      --label "com.adp.superplane.skypilot-contract=skypilot-0.12.3-nebius-existing-v1")
    registry_tag="$IMAGE_TAG-existing-${SKYPILOT_EXISTING_BASE##*@sha256:}"
  else
    build_options+=(--label "com.adp.superplane.skypilot-contract=skypilot-0.14.3-retained-v1")
  fi
elif [[ -n "${SKYPILOT_EXISTING_BASE:-}" ]]; then
  echo "Existing SkyPilot base is only valid for skypilot-api" >&2; exit 1
fi
if [[ "$component" == "superplane-executor" || "$component" == "superplane-paid-worker" ]]; then
  [[ "${PYTHON_IMAGE:-}" =~ ^[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}$ ]] || { echo "Executor requires an explicitly reviewed digest-pinned Python 3.12 image" >&2; exit 1; }
  # The trusted service consumes two maintained shared packages. Its Dockerfile
  # copies only these three directories from the repository-root context.
  build_context="."
  target="controller-service"
  [[ "$component" != "superplane-paid-worker" ]] || target="paid-worker"
  build_options=(--file "$context/Dockerfile" --target "$target" --build-arg "PYTHON_IMAGE=$PYTHON_IMAGE")
fi

# A reviewed maintenance base can be selected for the API without layering over
# an older application image. Both Dockerfile stages consume the same base.
if [[ "$component" == "superplane-api" && -n "${PYTHON_IMAGE:-}" ]]; then
  [[ "$PYTHON_IMAGE" =~ ^[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}$ ]] || { echo "API Python base must be digest-pinned" >&2; exit 1; }
  build_options+=(--build-arg "PYTHON_IMAGE=$PYTHON_IMAGE" --label "org.opencontainers.image.base.name=$PYTHON_IMAGE")
  # Default and reviewed-base builds of one source must coexist in immutable ECR.
  registry_tag="$IMAGE_TAG-py-${PYTHON_IMAGE##*@sha256:}"
fi

# Sibling packages are generated build inputs and absent from a clean checkout.
# Stage before touching AWS or Docker so missing maintained source fails locally.
if [[ "$component" == "superplane-api" ]]; then
  bash "$context/scripts/stage-domain-auth.sh"
fi

aws ecr describe-repositories --repository-names "$ECR_REPO" --region "$AWS_REGION" >/dev/null
aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "$REGISTRY"
tag="$REGISTRY/$ECR_REPO:$registry_tag"
# Two labels, kept distinct on purpose: `image.revision` is the ADP commit that produced
# this image (what a rebuild changes), and `source.origin.revision` is the upstream revision
# the source was transferred from (what never changes unless someone re-transfers). Collapse
# them and a reader can no longer tell an ADP change from a re-tag of the same code.
docker build \
  "${build_options[@]}" \
  --label "org.opencontainers.image.revision=$IMAGE_TAG" \
  --label "org.opencontainers.image.source=$maintained_root/$SOURCE_PATH" \
  --label "com.adp.superplane.origin.repository=${ORIGIN_REPOSITORY:-unset}" \
  --label "com.adp.superplane.origin.revision=$ORIGIN_REVISION" \
  -t "$tag" "$build_context"
if [[ "$component" == skypilot-api ]]; then
  verify_options=()
  [[ -z "${SKYPILOT_EXISTING_BASE:-}" ]] || verify_options+=(--expected-version 0.12.3)
  python3 "$context/verify_container.py" "$tag" "${verify_options[@]}"
fi
if [[ "$component" == superplane-serving ]]; then
  python3 "$context/verify_container.py" "$tag" --runtime "$serving_runtime"
fi
docker push "$tag"
aws ecr describe-images --repository-name "$ECR_REPO" --image-ids "imageTag=$registry_tag" --region "$AWS_REGION" --query 'imageDetails[0].imageDigest' --output text
