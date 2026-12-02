"""Bounded, extractive reads of already published repository evidence.

This is saved-source browsing, not semantic search. It invokes no model. Only
current Product file records select versioned artifacts; bytes are authenticated
before excerpts are signed, and retained excerpts recheck publication authority.
"""

import asyncio
import base64
import hashlib
import json
import math
import re
from collections import Counter, deque

from botocore.exceptions import BotoCoreError, ClientError
from cryptography.exceptions import InvalidSignature
from fastapi import HTTPException
from sqlalchemy import text

from src.agentauth.envelope import EnvelopeError, _signing_key
from src.knowledge import product_storage
from src.knowledge.product_sources import current_grant

KIND = "repository_passage"
MAX_FILES = 12
MAX_OBJECTS = 8
MAX_BYTES = 4 * 1024 * 1024
MAX_INVENTORY = 20000
FIELDS = ("bucket", "object_key", "version_id", "sha256")
STOP = set(
    (
        "a an the how what where which who why is are do does can should i we to of in on for and or with "
        "from this that it new user project repository product please me about"
    ).split()
)


def _words(value):
    return set(re.findall(r"[a-z0-9]{2,}", re.sub(r"([a-z])([A-Z])", r"\1 \2", value).lower())) - STOP


def _terms(question):
    words = _words(question)
    for group in (
        "deploy deployment deployed",
        "configure configuration config settings",
        "authenticate authentication auth login",
        "test tests testing",
        "run running start startup",
        "ingest ingestion indexing indexed",
        "permission permissions access authorization",
    ):
        related = set(group.split())
        if words & related:
            words |= related
    return words


async def _rows(context_db, gateway_db, actor, product_id, asset_ids, record_ids=None, *, lock_grant=True):
    if not asset_ids:
        return []
    result = await context_db.execute(
        text(
            """SELECT p.id::text AS publication_id,
        p.asset_id::text AS asset_id, p.attempt_id::text AS attempt_id,
        p.source_revision, p.source_hash, p.configuration_revision,
        p.binding_generation, p.artifact_manifest, asset.product_source, asset.source_ref
        FROM understanding_publications p
        JOIN knowledge_assets asset ON asset.id=p.asset_id AND asset.tenant_id=p.tenant_id
            AND asset.product_id=p.product_id AND asset.ingestion_attempt_id=p.attempt_id
            AND asset.owner_sub IS NULL AND asset.status IN ('complete','partial')
            AND asset.product_source IS NOT NULL
            AND (asset.product_source->>'binding_generation')::bigint=p.binding_generation
            AND asset.metadata->'context_plan'->>'source_revision'=p.source_revision
            AND (asset.metadata->'context_plan'->>'configuration_revision')::bigint=p.configuration_revision
        WHERE p.tenant_id=:tenant AND p.product_id=:product AND p.state='current'
            AND p.producer='structure' AND p.asset_id=ANY(CAST(:assets AS uuid[]))
        """
            + " ORDER BY p.asset_id, p.id LIMIT 51 FOR SHARE OF p, asset"
        ),
        {"tenant": actor.org_id, "product": product_id, "assets": sorted(asset_ids), "records": sorted(record_ids or []), "limit": MAX_INVENTORY + 1},
    )
    rows = list(result.mappings())
    if len(rows) > 50:
        return []
    checked = {}
    admitted = []
    for row in rows:
        asset_id = row["asset_id"]
        if asset_id not in checked:
            try:
                grant = await current_grant(gateway_db, actor.org_id, product_id, row["product_source"], lock=lock_grant)
                checked[asset_id] = grant.binding.generation
            except HTTPException as error:
                if error.status_code not in (403, 404, 409):
                    raise
                checked[asset_id] = None
        if checked[asset_id] == row["binding_generation"]:
            admitted.append(dict(row))
    # More than one current structural publication for one asset is ambiguous.
    publications = {}
    for row in admitted:
        publications.setdefault(row["asset_id"], set()).add(row["publication_id"])
    by_publication = {row["publication_id"]: row for row in admitted if len(publications[row["asset_id"]]) == 1}
    if not by_publication:
        return []
    # Fetch the manifest once per publication, rather than repeating large
    # manifests for every file in a repository inventory.
    result = await context_db.execute(
        text(
            """SELECT publication_id::text AS publication_id,
        record_id, native_ref, payload, evidence_refs FROM understanding_records
        WHERE publication_id=ANY(CAST(:publications AS uuid[]))
        AND kind='entity' AND payload->>'type'='file'
        """
            + (" AND record_id=ANY(CAST(:records AS text[]))" if record_ids is not None else "")
            + " ORDER BY publication_id, record_id LIMIT :limit FOR SHARE"
        ),
        {"publications": sorted(by_publication), "records": sorted(record_ids or []), "limit": MAX_INVENTORY + 1},
    )
    files = list(result.mappings())
    if len(files) > MAX_INVENTORY:
        return []
    return [{**by_publication[row["publication_id"]], **row} for row in files]


def _reference(row, actor, product_id, bucket):
    native, path = row["native_ref"], row["payload"].get("file")
    if (
        not isinstance(native, dict)
        or any(
            native.get(key) != value
            for key, value in {
                "tenant_id": actor.org_id,
                "product_id": product_id,
                "source_id": row["asset_id"],
                "native_revision": row["source_revision"],
                "native_id": row["record_id"],
            }.items()
        )
        or not isinstance(path, str)
        or not path
        or len(path) > 1024
        or path.startswith("/")
        or "\\" in path
        or any(ord(char) < 32 for char in path)
        or any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise ValueError("Unqualified repository file")
    manifest = row["artifact_manifest"]
    if not isinstance(manifest, list) or not 0 < len(manifest) <= 128:
        raise ValueError("Invalid repository manifest")
    prefix = f"tenants/{actor.org_id}/products/{product_id}/content/assets/{row['asset_id']}/attempts/"
    pattern = re.escape(prefix) + r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}/structure/"
    artifacts, origin = set(), None
    for artifact in manifest:
        if not isinstance(artifact, dict):
            raise ValueError("Invalid artifact")
        key = tuple(artifact.get(field) for field in FIELDS)
        if not all(isinstance(value, str) and value for value in key):
            raise ValueError("Invalid artifact identity")
        match = re.match(pattern, key[1])
        if match is None:
            raise ValueError("Foreign artifact")
        origin = origin or match.group(0)
        expected = re.escape(origin + row["source_hash"]) + r"(?:\.bin|/[0-9]{4}\.bin)"
        if key[0] != bucket or not re.fullmatch(expected, key[1]) or not re.fullmatch(r"[a-f0-9]{64}", key[3]) or key in artifacts:
            raise ValueError("Invalid artifact manifest")
        artifacts.add(key)
    refs = row["evidence_refs"]
    if not isinstance(refs, list) or len(refs) != 1 or not isinstance(refs[0], dict):
        raise ValueError("Ambiguous file span")
    ref = refs[0]
    key = tuple(ref.get(field) for field in FIELDS)
    if (
        key not in artifacts
        or type(ref.get("start")) is not int
        or type(ref.get("end")) is not int
        or not 0 <= ref["start"] < ref["end"] <= MAX_BYTES
    ):
        raise ValueError("Invalid repository span")
    return key, ref


def _read(storage, key):
    client, head = product_storage.read_session(storage, key[1], version=key[2])
    if head.get("VersionId") != key[2] or not 0 < head.get("ContentLength", 0) <= MAX_BYTES:
        raise ValueError("Artifact head differs")
    response = client.get_object(Bucket=key[0], Key=key[1], VersionId=key[2])
    try:
        content = response["Body"].read(MAX_BYTES + 1)
    finally:
        response["Body"].close()
    if (
        len(content) != head["ContentLength"]
        or len(content) > MAX_BYTES
        or response.get("VersionId") != key[2]
        or hashlib.sha256(content).hexdigest() != key[3]
    ):
        raise ValueError("Repository artifact differs")
    return content


def _path_score(path, terms, frequencies=None, file_count=1):
    matches = _words(path) & terms
    score = 5 * sum(math.log1p(file_count / (1 + frequencies[word])) for word in matches) if frequencies is not None else 5 * len(matches)
    lower = path.lower()
    if lower.endswith((".md", ".rst", ".txt")):
        score += 2
    if lower in ("readme.md", "readme.rst"):
        score += 2
    if any(part in lower.split("/") for part in ("tests", "test", "archive", "archived")) or "session-handover" in lower:
        score -= 5
    return score


def _declarations(content):
    # Mask literals and comments before recognizing anchored declarations. Their
    # words are source text, but are not definitions of the queried behavior.
    literals = re.compile(
        r'''(?s)(?:""".*?"""|\'\'\'.*?\'\'\'|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\\n])*\'|'''
        r"`(?:\\.|[^`\\])*`|/\*.*?\*/|//[^\n]*|\#[^\n]*)"
    )
    code = literals.sub(lambda match: re.sub(r"[^\n]", " ", match.group()), content)
    declaration = re.compile(
        r"^\s*(?:(?:async\s+)?def|(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?"
        r"|func(?:\s+\([^\n)]*\))?|(?:pub(?:\([^\n)]*\))?\s+)?(?:async\s+)?fn)\s+([A-Za-z_]\w*)\s*[<(]"
    )
    return [_words(match[1]) if (match := declaration.match(line)) else set() for line in code.splitlines()]


def _excerpts(data, terms):
    """Choose intact nearby source lines, including details late in large files."""
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        return []
    if "\x00" in content:
        return []
    lines = content.splitlines(keepends=True)
    declarations = _declarations(content)
    offsets, offset = [], 0
    for line in lines:
        offsets.append(offset)
        offset += len(line.encode("utf-8"))
    candidates = []
    # Overlapping bounded windows preserve commands and neighboring explanation.
    for first in range(0, len(lines), 5):
        text_lines, size = [], 0
        for line in lines[first : first + 48]:
            if size + len(line) > 1600:
                break
            text_lines.append(line)
            size += len(line)
        excerpt = "".join(text_lines)
        matched = _words(excerpt) & terms
        score = 5 * len(matched) + sum(len(_words(line) & terms) for line in text_lines)
        defined = set().union(*declarations[first : first + len(text_lines)]) & terms
        if score and excerpt.strip():
            candidates.append(((len(defined), score), first, first + len(text_lines), excerpt))
    picked = []
    for score, first, end, excerpt in sorted(candidates, key=lambda item: (-item[0][0], -item[0][1], item[1])):
        if any(first < item[2] and item[1] < end for item in picked):
            continue
        picked.append((score, first, end, excerpt))
        if len(picked) == 2:
            break
    return [(excerpt.strip(), offsets[first], offsets[end] if end < len(offsets) else len(data), first + 1, end) for _, first, end, excerpt in picked]


def _signed_bytes(claim, tenant, product):
    content = {key: value for key, value in claim.items() if key not in ("citation_id", "passage_signature")}
    if content.get("corrections") == []:
        content.pop("corrections")
    return (
        b"adp-repository-passage/v1\x00"
        + json.dumps({"tenant": tenant, "product": product, "claim": content}, sort_keys=True, separators=(",", ":")).encode()
    )


def _source_hash(row):
    return hashlib.sha256(
        json.dumps(
            {key: row[key] for key in ("source_ref", "product_source", "source_hash", "configuration_revision", "binding_generation")}, sort_keys=True
        ).encode()
    ).hexdigest()


async def collect(context_db, gateway_db, actor, product_id, asset_ids, question):
    # The grant joins Project. Do not retain its SHARE lock during external
    # object reads: concurrent paid admission needs that row FOR UPDATE.
    # Immutable publication/file locks stay in place; release verifies the
    # signed excerpts through the short, locked verify() path below.
    rows = await _rows(context_db, gateway_db, actor, product_id, asset_ids, lock_grant=False)
    if not rows:
        return []
    storage = await product_storage.load_storage(context_db, actor.org_id, product_id)
    terms = _terms(question)
    frequencies = Counter(word for row in rows for word in _words(row["payload"].get("file", "")))
    rows.sort(
        key=lambda row: (
            -_path_score(row["payload"].get("file", ""), terms, frequencies, len(rows)),
            row["asset_id"],
            row["payload"].get("file", ""),
            row["record_id"],
        )
    )
    # Every admitted asset gets a turn before one repository consumes the
    # bounded file-read budget. Preserve relevance order within each asset.
    by_asset = {}
    for row in rows:
        by_asset.setdefault(row["asset_id"], deque()).append(row)
    fair_rows = []
    while by_asset and len(fair_rows) < MAX_FILES:
        for asset in list(by_asset):
            fair_rows.append(by_asset[asset].popleft())
            if not by_asset[asset]:
                del by_asset[asset]
            if len(fair_rows) == MAX_FILES:
                break
    rows = fair_rows
    bodies, claims, files = {}, [], 0
    used_rows = {}
    attempted = set()
    for row in rows:
        if files >= MAX_FILES:
            break
        files += 1
        try:
            key, ref = _reference(row, actor, product_id, storage.bucket)
            if key not in bodies:
                if key in attempted or len(attempted) >= MAX_OBJECTS:
                    continue
                attempted.add(key)
                try:
                    bodies[key] = await asyncio.to_thread(_read, storage, key)
                except (BotoCoreError, ClientError, HTTPException) as error:
                    raise HTTPException(503, "Saved repository evidence is unavailable") from error
            content = bodies[key]
            if ref["end"] > len(content):
                raise ValueError("Span exceeds repository object")
        except (ValueError, TypeError, KeyError):
            continue
        for excerpt, start, end, first_line, last_line in _excerpts(content[ref["start"] : ref["end"]], terms):
            evidence = {
                **ref,
                "start": ref["start"] + start,
                "end": ref["start"] + end,
                "asset_id": row["asset_id"],
                "ingestion_attempt_id": row["attempt_id"],
                "publication_id": row["publication_id"],
                "record_id": row["record_id"],
                "source_sha256": _source_hash(row),
                "file": row["payload"]["file"],
                "ref": row["payload"]["file"],
                "first_line": first_line,
                "last_line": last_line,
            }
            claim = {
                "text": excerpt,
                "source_id": row["product_source"]["binding_id"],
                "kind": KIND,
                "native_revision": row["source_revision"],
                "analyzed_revision": row["source_revision"],
                "evidence": [evidence],
                "coverage": {
                    "status": "partial",
                    "basis": "saved_repository_excerpt",
                    "bounded": True,
                    "max_files": MAX_FILES,
                    "max_artifacts": MAX_OBJECTS,
                },
            }
            claims.append(claim)
            used_rows[(row["publication_id"], row["record_id"])] = row
    if claims:
        # Reattest source authority after I/O and before signing. This is still
        # an intermediate collection; final response release locks authority.
        current = await _rows(
            context_db,
            gateway_db,
            actor,
            product_id,
            {row["asset_id"] for row in used_rows.values()},
            {row["record_id"] for row in used_rows.values()},
            lock_grant=False,
        )
        current = {(row["publication_id"], row["record_id"]): row for row in current}
        if any(current.get(key) != row for key, row in used_rows.items()):
            raise HTTPException(404, "Product evidence is no longer available")
        try:
            for claim in claims:
                claim["passage_signature"] = base64.b64encode(_signing_key().sign(_signed_bytes(claim, actor.org_id, product_id))).decode()
        except EnvelopeError as error:
            raise HTTPException(503, "Product evidence verification is unavailable") from error
    return claims


async def verify(context_db, gateway_db, actor, product_id, claims):
    if not claims:
        return
    try:
        public_key = _signing_key().public_key()
        for claim in claims:
            public_key.verify(base64.b64decode(claim["passage_signature"], validate=True), _signed_bytes(claim, actor.org_id, product_id))
            citation = {field: claim[field] for field in ("source_id", "kind", "native_revision", "analyzed_revision", "evidence")}
            if claim.get("citation_id") != hashlib.sha256(json.dumps(citation, sort_keys=True).encode()).hexdigest():
                raise ValueError("Repository citation changed")
        rows = await _rows(
            context_db,
            gateway_db,
            actor,
            product_id,
            {claim["evidence"][0]["asset_id"] for claim in claims},
            {claim["evidence"][0]["record_id"] for claim in claims},
        )
        current = {(row["publication_id"], row["record_id"]): row for row in rows}
        storage = await product_storage.load_storage(context_db, actor.org_id, product_id)
        for claim in claims:
            evidence = claim["evidence"][0]
            row = current.get((evidence["publication_id"], evidence["record_id"]))
            if row is None:
                raise ValueError("Publication is no longer current")
            key, ref = _reference(row, actor, product_id, storage.bucket)
            if (
                tuple(evidence.get(field) for field in FIELDS) != key
                or not ref["start"] <= evidence["start"] < evidence["end"] <= ref["end"]
                or evidence["asset_id"] != row["asset_id"]
                or evidence["ingestion_attempt_id"] != row["attempt_id"]
                or evidence["source_sha256"] != _source_hash(row)
                or evidence["file"] != row["payload"]["file"]
                or claim["source_id"] != row["product_source"]["binding_id"]
                or claim["native_revision"] != row["source_revision"]
                or claim["analyzed_revision"] != row["source_revision"]
                or claim["kind"] != KIND
                or claim.get("corrections")
            ):
                raise ValueError("Repository source changed")
            citation = {field: claim[field] for field in ("source_id", "kind", "native_revision", "analyzed_revision", "evidence")}
            if claim.get("citation_id") != hashlib.sha256(json.dumps(citation, sort_keys=True).encode()).hexdigest():
                raise ValueError("Repository citation changed")
    except (InvalidSignature, ValueError, TypeError, KeyError, IndexError) as error:
        raise HTTPException(404, "Product evidence is no longer available") from error
    except EnvelopeError as error:
        raise HTTPException(503, "Product evidence verification is unavailable") from error
