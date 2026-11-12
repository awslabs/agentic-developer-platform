# Provider metadata rules

This stdlib-only source package contains two explicit rules:

- Pod topology additions must be the exact region/zone labels copied from an independently pinned node. The Pod and its ownership labels remain caller-owned.
- The EKS service-linked access entry must match the selected cluster, exact service role, username, groups, policy set and scopes. Its caller must obtain fresh IAM role identity and trust proof on every census.

Unknown labels and identities gain no provider exemption. Classification grants no mutation, adoption or deletion authority. Transform retains node admission, Pod/spec checks and UID-fenced cleanup. Superplane retains tenant authorization and the exact read-only IAM dispatch.

The implementation lives only in `adp_provider_metadata/`. Source-tree links expose it under `l5_services._provider_metadata` and `superplane_bootstrap._provider_metadata`. These private namespaces prevent overlapping wheel ownership. There is no new runtime distribution dependency or separately published artifact.

The existing L5 package and Superplane API staging scripts verify the exact canonical link, then use `stage.py` to copy only regular Python files and record their SHA-256 digests in `_source.json`. Wheels and Lambda archives contain real files. Linux Git checkouts and extracted repository archives must preserve the source links; staged source distributions are self-contained and rebuild outside the repository. No runtime source validator follows additional links.

The consumer adversarial suites exercise the actual callers. L5's `test_provider_metadata_package.py` verifies canonical bytes in both wheels and the worker archive, rebuilds the staged bootstrap source distribution, tests ordinary installed imports in an empty environment, and rejects altered staging inputs.
