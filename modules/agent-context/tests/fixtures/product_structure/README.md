# Product structure parser fixtures

These sources exercise function values versus invocations, nested callable
boundaries, Python and TS/JS imports, TypeScript overloads, and UTF-16 columns
after non-BMP characters. The `.scip.json` files retain every document occurrence's
range, symbol, and role from scip-python 0.6.6 and scip-typescript 0.4.0. They omit
external symbol documentation and machine-specific project roots. Source hashes
bind each capture to its input bytes; the test asserts independently enumerated
calls, imports and evidence slices, then uses the production admission validator.

With those exact indexer versions installed, reproduce the indexes from the
repository root (output files stay outside the checkout):

```bash
scip-python index --cwd "$PWD/modules/agent-context/tests/fixtures/product_structure/python" --project-name structure-fixture --project-version 1.0.0 --output /tmp/product-structure-python.scip --quiet
scip-typescript index --cwd "$PWD/modules/agent-context/tests/fixtures/product_structure/typescript" --output /tmp/product-structure-typescript.scip --no-progress-bar
```

Decode with `scip_ingester.decode_scip_file` to compare occurrences with the
captures. Do not synthesize import role bits or alter parser ranges. Offline
regressions require the Agent Context test dependencies and `adp-common`:

```bash
python -m pytest modules/agent-context/tests/integration/test_product_structure_parser.py -q
```

The source-syntax adapter parses bytes only; it does not import or execute fixture
code. Unresolved or anonymous call targets remain unknown rather than inferred.
This fixture replay does not exercise a Docker parser container or live storage.
