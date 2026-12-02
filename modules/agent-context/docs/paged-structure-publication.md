# Large Product structural publications

The Product ingestion callback supports `understanding.begin`, `understanding.page`
and `understanding.commit` for repositories that exceed inline admission. Existing
inline callers retain their 2,048-record bound. All three operations require the
current Product source grant, ingestion attempt and native capability plan.

The begin manifest freezes source/configuration identity, immutable evidence
versions and each page's digest, byte count and record count. Pages contain at most
2,048 records, 4 MiB of canonical JSON and references to four evidence objects.
A publication is bounded to 512 pages, 1,000,000 records, 2 GiB of JSON and 128
evidence objects of at most 4 MiB each. The producer splits evidence between whole
files, preserving exact source-byte offsets. A single oversized source file or
record is refused explicitly.

Pages enter an invisible `staging` publication. Repeated pages must match their
original digest; duplicates across pages, other Product references and invalid
evidence versions/spans are refused. Commit requires every declared page and both
endpoints of every call. It switches the current publication in the same database
transaction. Incomplete staging data remains retained; it never becomes a current
architecture merely because a worker exits or retries. A new ingestion attempt
cannot continue an old attempt's staging publication.

Migration `021_understanding_pages` must precede every paged publication command.
The new readers remain compatible with existing inline publications and schema
`020_product_context_config`. The ingestion image must be promoted only after
the migration and Gateway page protocol are installed. Existing release, engine qualification, indexing and accounting gates
still apply. Nothing in this protocol grants a parser credentials or network
access, or activates a Product capability.

Architecture overviews stay bounded to 200 displayed components and report
truncation. Large publications show a connected sample of recorded calls and
their admitted endpoints; a file inventory cannot crowd every relationship out. Large `understand`, trace and diff-impact reads select bounded SQL
neighborhoods instead of loading all records. Evidence is rechecked against exact
object versions and hashes; membership is checked again before returning data.
Cache checkpoints can associate a publication with a later attempt while its
immutable evidence retains its original, Product-and-asset-scoped object path.


Source-only parser transfers omit SCIP's rendered symbol documentation and
occurrence documentation overrides. Those repeated strings are not inputs to
Product structural records; paths, symbol identities, positions, roles,
relationships and unknown fields are preserved. Source evidence and the separate
Markdown documentation producer remain unchanged. Projection and transfer still
have explicit 512 MiB bounds; omitting documentation never permits partial
language coverage or an oversized transfer.


The mixed-language capacity fixture produced 830,771 records (186,538 calls),
410 pages and 1,330,762,867 bytes of qualified record JSON. Streaming one SCIP
document and one syntax tree at a time kept conversion peak RSS below 2.5 GiB
within a 6 GiB worker. These are offline capacity measurements, not live indexing
acceptance. Page/request and evidence-object bounds remain unchanged.

Source and result archives use gzip compression for the API transfer, avoiding
one network round trip per MiB of repetitive uncompressed symbols. Extraction
still checks every path, file type, count and total decompressed bytes against
the original limits. An exact source chunk or read may retry once on a transient
transport failure, with the original Job UID and isolation rechecked. A changed
Job, denied operation or finalization is never replayed.
