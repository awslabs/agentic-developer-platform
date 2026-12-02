# Product pipeline-history release check

This is a product-stage **offline comparison**, not live acceptance. It consumes
privately captured provider, dataset, API and browser observations; it does not
log in, refresh, restart a worker, revoke grants, or clean up resources. The
later live delivery node owns those actions and the independent source oracle.
Passing fixture tests or an operator-supplied report does not establish live
AC-01–AC-05 acceptance.

For an authorized run, capture the same fixed window and Product/Project scope
from the selected GitLab and Jenkins sources independently of the conversion
and read APIs. Supply the expected normalized rows and source revisions in
`provider_oracle`, the sealed dataset rows, every paginated API response, and
browser observations (including refresh, published job, visible rows and
“Unavailable” values). Record the before/replay/restart request key, job and
batch receipts, dataset version, snapshot pointer and rows. Record real denied
source/dataset/API responses and the browser's hidden-row state for a second
Project, revoked scope and feature disable. Record the initial retained/native
and run-owned resource inventory, final readback, restored override, feature
state and reasons for any intentionally retained run-owned resources. Keep the
Product/source/image/schema/requirements revisions and artifact digests private.
`modules/insights/tests/test_pipeline_release.py` contains a **fictional fixture
shape**, not a valid substitute for those independent observations.

With the private observations JSON and a private output directory **outside
the repository**, run:

```bash
python3 modules/insights/scripts/verify_pipeline_release.py \
  --stage product --config /private/path/observations.json --output /private/path/report
```

The private `pipeline-product-report.json` maps AC-01–AC-05 and SCN-01–SCN-03
to assertions and labels missing inputs `not-run`. Nonzero exit means checks
failed or remain incomplete. A fixture-only input produces `fixture-pass`;
operator-supplied capture produces `supplied-evidence-pass`, never a claim of
verified live acceptance. Review the private evidence, actual login/denials,
snapshot receipts and cleanup readback before any release decision. Keep
native connections and accepted runtime; remove only run-owned temporary work
or document its explicit retention. Restore temporary overrides and use the
last-known-good snapshot and image revisions recorded privately for recovery.
