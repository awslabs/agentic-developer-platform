# L5 Services module

The installable `l5_services` package provides `ProductClient` for Product
Profile, revision, change, binding and source reads and for pinned source content.
The caller supplies an authenticated `httpx.AsyncClient`; the library neither
acquires ambient credentials nor uses Profile SQL. Current/historical metadata
reads use the internal IAM gateway path rather than public human/JWT routes,
where the edge deliberately strips IAM identity headers. The server validates
the stored delegation on each read; work attempts are checked separately on
pinned source and broker requests. Source capture and broker routes are
separate gateway work and are not supplied by this package alone.

From `modules/L5-services/`, install dependencies and run its transport tests:

```sh
uv run python -m unittest discover -s tests -p test_product_client.py
```

All architecture, contracts, backlog and verification documentation is maintained
in [docs/l5-services](../../docs/l5-services/README.md).
