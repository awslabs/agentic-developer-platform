# Superplane release inputs and build lanes

The lock records one verified SkyPilot image digest and three pending Superplane
images. Pending images are not deployable. Buildspecs and `build-image.sh` are
owned by this domain app; they build/push only the selected `adp-superplane-*`
repository and never invoke Terraform, Kubernetes rollout or platform deployment.
ECR repositories and the existing build role must already be provisioned through
separately approved infrastructure work. These lanes do not create platform roles.

## Dev promotion fence

`installation/release_fence.py` records the selected source, image digests and
stage receipts in the existing protected installation-state bucket. It checks
bucket ownership and enabled version history before claiming a promotion;
neither property is assumed from an offline fixture.
Its conditional writes require the installer's retained exclusive lock; the
lock and fence are reread before release mutations. A second run at the same
revision must recover the original receipt, not repeat a global rollout. An
older or unrelated revision cannot replace a verified newer one. Partial or
failed promotions stop subsequent releases until the original receipt is
reconciled. App rollback is never a database downgrade.

The `domain-checked` status only attests scoped domain checks. It is **not**
full target readiness or permission to promote another source; that requires
the separately verified target and helper checks before marking a release
`verified`. Enabling automatic releases requires the protected installer role
to have conditional read/write access to this existing app-owned key, read
access to bucket versioning, and access to the existing lock and backup
sources. Source code and offline fixtures do not confirm those live permissions
or a deployed target.

## Where the source comes from

The source-access grant is **resolved** — by removing the need for it. Issue #5326
(U22) transferred the three components into this repository under
`modules/domain-apps/superplane/src/`, so a build context is a directory in the
checkout: `actions/checkout` of *this* repository is the whole of source
acquisition, and no upstream read access, PAT or reference tree is involved. Each
lane's `Verify maintained source is present` step confirms the directory the lock
names is really here, so a lock entry renamed without moving files fails with a
message about the lock rather than a missing-file error inside `docker build`.

Two facts are recorded separately in the lock, and must stay separate:
`maintained_source` / `source_path` is **where the code lives now** (what a build
reads), while `upstream` is the **historical origin** of the transferred files
(provenance for the image label, never a fetch target). Collapsing them into one
"revision" would remove the ability to tell whether the maintained files have
changed since the transfer. `src/TRANSFER-MANIFEST.md` records the path map.

The fail-closed path (`resolve_lock.py` exit 78) is retained, not deleted: it
remains correct for any component whose `source_access` is unresolved, and keeping
it means such a component stops with a named cause instead of a checkout error
that reads like a transient CI fault.

Never use the read-only reference snapshot as source. It is evidence at upstream
`5d543c95`; building from it would ship evidence as a product, and it must not
become a second writable runtime tree alongside the maintained one.

## Image tags

Images are tagged with the **ADP commit**, and the origin revision is preserved as
an image label. This inverted with the transfer: while the source lived upstream,
the upstream revision identified the artifact; now it is frozen at the transfer
point, so tagging by it would make every later fix overwrite the previous image
under an unchanged tag.

The buildspecs are tested offline with stub AWS/Docker tools; no real image has
been built here. Source identity and digest references are pinned, but Docker base
tags and dependency downloads are not hermetic — and for the API specifically, its
`pyproject.toml` carries an unbounded `fastapi>=0.115.0` floor that currently
resolves to a version where no router registers (see `transfer-constraints.txt`).
An unchanged source lock alone does not promise byte-identical newly built images;
releases consume the produced registry digest, after a reviewed update to the lock.

When a first build is verified, promote its entry in a reviewed lock update:
move its source path, ECR repository and workflow metadata from `pending_images`
to `image_sources`, remove `blocked_by`, add registry provenance, and record the
produced digest under `images`. The resolver retains those source inputs for
subsequent builds. An image cannot be both pending and resolved; removing its
source metadata makes rebuilding fail closed.

The separately released native paid worker uses the app-owned project-manifest and exact-commit dispatcher described in [PAID-WORKER-RELEASE.md](PAID-WORKER-RELEASE.md). Its pending lock entry is source enrollment, not evidence of a provisioned project or completed build.

The API build workflow accepts an optional `python_image` input for an independently
reviewed, digest-pinned Python 3.12 base. The maintained application is rebuilt from
the selected ADP source with that base in both stages; the image records the exact
base reference in `org.opencontainers.image.base.name`. Selection is not a security
approval: qualify the final image, its migration head and its dependencies before
installation. An empty input retains the Dockerfile default. Local release-script
callers use the equivalent `PYTHON_IMAGE` environment variable.

An explicitly selected API base uses registry tag
`<ADP commit>-py-<full base sha256>` so it can coexist with the automatic default
build in an immutable ECR repository. The source revision label stays the exact
40-character ADP commit. The workflow reports and looks up the derived tag; it
does not overwrite or relabel a prior image. Rebuilding identical source/base
inputs still uses the same tag and follows the repository's immutability policy.

For an explicitly selected API base, record its full digest-pinned reference as
`image_sources.superplane-api.python_image` in the reviewed release lock. This
optional field is API-only; omit it for the default build. Null, empty, malformed,
placeholder and oversized values are refused. Both installer image-verification
paths require the exact derived registry tag, the original source revision OCI
label and a base-name OCI label equal to this full reference. A plain source tag
cannot satisfy a selected-base release, and a matching tag cannot override a
missing or different base label. Default builds continue to accept the full or
12-character source tag. These identity checks complement completed build and
exact-image qualification evidence; image labels alone do not establish that a
base was independently reviewed or that the resulting image is safe to deploy.
