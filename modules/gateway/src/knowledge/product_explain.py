"""Evidence-backed, scoped Product question read model."""

import hashlib
import json
import math
import re
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from copy import deepcopy
from datetime import UTC, datetime
from itertools import product
from types import SimpleNamespace
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.knowledge import capability_configuration, indexed_passages, repository_passages, understanding_corrections
from src.knowledge.guide_routes import read_guides
from src.knowledge.product_access import require_product_access
from src.knowledge.product_sources import current_grant
from src.knowledge.search import KnowledgeSearchRequest, KnowledgeSearchResponse, search_knowledge
from src.knowledge.search_billing import SearchBudgetUnavailable
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/agent-context/products/{product_id}", tags=["product-context"])


class ExplainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=4096)
    view: Literal["answer", "architecture"] = "answer"
    source_filters: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(default_factory=list, max_length=50)
    max_items: int = Field(default=20, ge=1, le=50)
    max_tokens: int = Field(default=4000, ge=1, le=16000)
    freshness_policy: Literal["current", "include_stale"] = "current"


def _claim(content, *, source_id, kind, native_revision, analyzed_revision, evidence, coverage):
    if not isinstance(content, str) or not content.strip() or not evidence:
        return None
    return {
        "text": content.strip(),
        "source_id": source_id,
        "kind": kind,
        "native_revision": native_revision,
        "analyzed_revision": analyzed_revision,
        "evidence": evidence,
        "coverage": coverage,
    }


def format_claims(admitted):
    """The extractive formatter keeps the evidence immutable across answer assembly."""
    return [{"text": claim["text"], "citation_ids": [claim["citation_id"]]} for claim in admitted]


def validate_claims(formatted, admitted):
    indexed = {(claim["citation_id"], claim["text"]): claim for claim in admitted}
    output = []
    if not isinstance(formatted, list):
        raise HTTPException(503, "Unsupported answer citation")
    for item in formatted:
        if not isinstance(item, dict) or not isinstance(item.get("citation_ids"), list) or len(item["citation_ids"]) != 1:
            raise HTTPException(503, "Unsupported answer citation")
        citation_id = item["citation_ids"][0]
        if not isinstance(citation_id, str) or not isinstance(item.get("text"), str) or (citation_id, item["text"]) not in indexed:
            raise HTTPException(503, "Unsupported answer citation")
        output.append(indexed[citation_id, item["text"]])
    return output


def _cite(claims):
    for claim in claims:
        citation = {field: claim[field] for field in ("source_id", "kind", "native_revision", "analyzed_revision", "evidence")}
        claim["citation_id"] = hashlib.sha256(json.dumps(citation, sort_keys=True).encode()).hexdigest()
    return claims


async def _source_records(context_db, gateway_db, actor, product_id, asset_ids, *, lock=False):
    if not asset_ids:
        return []
    rows = await context_db.execute(
        text(
            """SELECT p.asset_id::text AS asset_id, p.source_revision,
            r.record_id, r.kind, r.native_ref, r.payload, r.evidence_refs, r.coverage,
            asset.product_source, p.binding_generation
            FROM understanding_publications p
            JOIN understanding_records r ON r.publication_id=p.id AND r.kind IN ('item','entity')
            JOIN knowledge_assets asset ON asset.id=p.asset_id AND asset.tenant_id=p.tenant_id
                AND asset.product_id=p.product_id AND asset.ingestion_attempt_id=p.attempt_id
                AND asset.status IN ('complete','partial')
                AND asset.metadata->'context_plan'->>'source_revision'=p.source_revision
            WHERE p.tenant_id=:tenant AND p.product_id=:product AND p.state='current'
                AND p.producer!='documentation' AND p.asset_id=ANY(CAST(:assets AS uuid[]))
            ORDER BY p.asset_id, r.record_id LIMIT 1001"""
            + (" FOR SHARE OF p, asset" if lock else "")
        ),
        {"tenant": actor.org_id, "product": product_id, "assets": asset_ids},
    )
    claims = []
    checked_bindings = {}
    for row in rows.mappings():
        binding = row["product_source"]
        if binding:
            asset_id = row["asset_id"]
            if asset_id not in checked_bindings:
                try:
                    grant = await current_grant(gateway_db, actor.org_id, product_id, binding, lock=True)
                    checked_bindings[asset_id] = grant.binding.generation
                except HTTPException:
                    checked_bindings[asset_id] = None
            if checked_bindings[asset_id] != row["binding_generation"]:
                continue
        payload = row["payload"]
        if not isinstance(payload, dict):
            continue
        source_id = binding["binding_id"] if binding else row["asset_id"]
        content = payload.get("summary") or payload.get("body") or payload.get("description")
        if row["kind"] == "entity" and payload.get("type") == "symbol":
            content = f"{payload['kind']} {payload['name']} is defined in {payload['file']}"
        elif row["kind"] == "entity" and payload.get("type") == "file":
            content = f"Source file {payload['file']}"
        claim = _claim(
            content,
            source_id=source_id,
            kind="repository",
            native_revision=row["native_ref"].get("native_revision"),
            analyzed_revision=row["source_revision"],
            evidence=row["evidence_refs"],
            coverage=row["coverage"],
        )
        if claim:
            claims.append(claim)
    return claims


class _AuthorityReadFence:
    """Lock the existing authority reader's dependencies in the request transaction."""

    def __init__(self, db):
        self.db = db
        self.expiries = set()

    def __getattr__(self, name):
        return getattr(self.db, name)

    def remember_expiry(self, row):
        expiry = getattr(row, "expires_at", None)
        if isinstance(expiry, datetime):
            expiry = expiry.replace(tzinfo=expiry.tzinfo or UTC)
            if expiry > datetime.now(UTC):
                self.expiries.add(expiry)

    async def get(self, entity, identifier, **kwargs):
        row = await self.db.get(entity, identifier, **{**kwargs, "populate_existing": True, "with_for_update": {"read": True}})
        self.remember_expiry(row)
        return row

    async def execute(self, statement, *args, **kwargs):
        result = await self.db.execute(statement.with_for_update(read=True).execution_options(populate_existing=True), *args, **kwargs)
        frozen = result.freeze()
        for row in frozen():
            for value in row:
                self.remember_expiry(value)
        return frozen()

    async def scalar(self, statement, *args, **kwargs):
        return (await self.execute(statement, *args, **kwargs)).scalar()

    async def scalars(self, statement, *args, **kwargs):
        return (await self.execute(statement, *args, **kwargs)).scalars()


async def _fence_service_authority(gateway_db, actor, product_id, claims):
    from src.l5_consumer_authority import current

    fence = _AuthorityReadFence(gateway_db)
    for contribution_id in sorted({claim["source_id"] for claim in claims}):
        run, _ = await current(fence, actor, tenant_id=actor.org_id, contribution_id=contribution_id, destination="product-context", action="read")
        if run.product_id != product_id:
            raise HTTPException(404, "Product evidence is no longer available")
    if any(expiry <= datetime.now(UTC) for expiry in fence.expiries):
        raise HTTPException(404, "Product evidence is no longer available")


def _service_summaries(kind, summary):
    """Keep individual Security findings selectable under the package byte cap.

    Every excerpt retains the full publication citation and validation metadata.
    Index/count make it explicit that a selected finding is part of a larger
    result; neither the source envelope nor the package limit is changed.
    """
    if kind != "security_result" or not isinstance(summary, dict) or not isinstance(summary.get("findings"), list) or not summary["findings"]:
        return [summary]
    return [
        {**summary, "findings": [finding], "finding_index": index, "finding_count": len(summary["findings"])}
        for index, finding in enumerate(summary["findings"], start=1)
    ]


async def _service_claims(gateway_db, actor, product_id, *, lock=False, optional_missing=None):
    from src.internal.l5_consumer_routes import human_consumer_request
    from src.knowledge.understanding_l5_reads import read_comparison

    rows = await gateway_db.execute(
        text(
            """SELECT publication_id FROM l5_service_publications
            WHERE tenant_id=:tenant AND destination='product-context' AND state='published'
                AND payload->'scope'->>'product_id'=:product
            ORDER BY publication_id LIMIT 51"""
            + (" FOR SHARE" if lock else "")
        ),
        {"tenant": actor.org_id, "product": product_id},
    )
    claims = []
    for row in rows:
        try:
            result = await read_comparison(gateway_db, actor, product_id, row.publication_id, publication_reader=human_consumer_request)
        except HTTPException as error:
            if error.status_code in (404, 503):
                if error.status_code == 503 and optional_missing is not None:
                    optional_missing.append("findings")
                continue
            raise
        for entry in result["entries"]:
            publication = entry.get("publication")
            if not publication:
                continue
            for summary in _service_summaries(result.get("service_kind"), publication["summary"]):
                claim = _claim(
                    summary if isinstance(summary, str) else json.dumps(summary, sort_keys=True),
                    source_id=result["contribution_id"],
                    kind="service",
                    native_revision=entry["native_revision"],
                    analyzed_revision=entry["native_revision"],
                    evidence=publication["evidence_refs"],
                    coverage=publication["coverage"],
                )
                if claim:
                    if publication.get("native_citation"):
                        claim["native_citation"] = publication["native_citation"]
                    if result.get("detail_status") == "unavailable":
                        claim["service_status"] = "unavailable"
                    other_revisions = [
                        other["native_revision"] for other in result["entries"] if other["native_revision"] != entry["native_revision"]
                    ]
                    if other_revisions:
                        claim["conflicting_revisions"] = other_revisions
                    claims.append(claim)
    if lock:
        await _fence_service_authority(gateway_db, actor, product_id, claims)
    return claims


async def _repository_claims(body, context_db, gateway_db, actor, product_id):
    if not getattr(body, "question", ""):
        return []  # Retained answers verify their exact signed excerpts separately.
    rows = await context_db.execute(
        text("""SELECT id FROM knowledge_assets WHERE tenant_id=:tenant AND product_id=:product
            AND owner_sub IS NULL AND product_source IS NOT NULL AND status IN ('complete','partial')
            AND (cardinality(CAST(:sources AS text[]))=0 OR id::text=ANY(CAST(:sources AS text[]))
                OR product_source->>'binding_id'=ANY(CAST(:sources AS text[])))
            ORDER BY id LIMIT 1001 FOR SHARE"""),
        {"tenant": actor.org_id, "product": product_id, "sources": body.source_filters},
    )
    asset_ids = [str(asset_id) for asset_id in rows.scalars().all()]
    if len(asset_ids) > 1000:
        raise HTTPException(503, "Product source fence exceeds bound")
    claims = await repository_passages.collect(context_db, gateway_db, actor, product_id, asset_ids, body.question)
    for claim in claims:
        path = claim["evidence"][0]["file"]
        claim["_retrieval_title"] = path
        defined = set().union(*repository_passages._declarations(claim["text"]))
        claim["_retrieval_definition_terms"] = sorted(defined.intersection(repository_passages._terms(body.question)))
        claim["_retrieval_definition"] = bool(claim["_retrieval_definition_terms"])
        claim["_retrieval_is_test"] = bool(re.search(r"(?:^|/)(?:tests?|__tests__)(?:/|$)", path))
    return claims


async def _collect_claims(body, context_db, gateway_db, actor, product_id, result, *, lock=False, optional_missing=None, repository_snapshot=None):
    source_coverage = []
    saved = []
    if repository_snapshot is None:
        # Finish external source I/O before indexed/source readers acquire
        # caller-owned Project grant locks. Preserve the original claim order.
        try:
            saved = await _repository_claims(body, context_db, gateway_db, actor, product_id)
        except HTTPException as error:
            if error.status_code != 503:
                raise
            source_coverage.append(
                {"source_id": product_id, "kind": "repository", "coverage": {"status": "unavailable", "basis": "saved_repository_excerpt"}}
            )
    else:
        saved = deepcopy(repository_snapshot["claims"])
        source_coverage.extend(deepcopy(repository_snapshot["coverage"]))
        # Request-local immutable excerpts need authority revalidation, not a
        # second S3/KMS pass under the first pass's caller-owned grant locks.
        await repository_passages.verify(context_db, gateway_db, actor, product_id, _cite([_public_claim(claim) for claim in saved]))
    claims = await indexed_passages.collect(context_db, gateway_db, actor, product_id, result.items)
    claims.extend(saved)
    claims.extend(await _source_records(context_db, gateway_db, actor, product_id, [item.asset.id for item in result.items], lock=lock))
    if body.source_filters:
        claims = [claim for claim in claims if claim["source_id"] in body.source_filters]
    try:
        guides = await read_guides(context_db, gateway_db, actor, product_id, lock=lock)
    except HTTPException as error:
        if optional_missing is None or error.status_code != 503:
            raise
        optional_missing.append("guides")
        guides = []
    guide_count = 0
    for guide in guides:
        if body.source_filters and guide["source_id"] not in body.source_filters:
            continue
        source_coverage.append({"source_id": guide["source_id"], "kind": "guide", "coverage": guide.get("coverage", {})})
        # Keep document-level applicability with extracted sections. A target
        # architecture must not become a claim about installed behavior merely
        # because its qualification was published in a separate section.
        contexts = [
            section
            for section in guide["sections"]
            if re.search(
                r"\b(?:current|today|implemented)\b.*\btarget\b|\btarget\b.*\b(?:current|today|implemented)\b",
                section.get("title", ""),
                re.I,
            )
        ]
        for section in guide["sections"]:
            content = section.get("body")
            if isinstance(content, str):
                content = content.split("\n\nCurrent cited source (", 1)[0]
            claim = _claim(
                content,
                source_id=guide["source_id"],
                kind="guide",
                native_revision=guide["analyzed_revision"],
                analyzed_revision=guide["analyzed_revision"],
                evidence=section["citations"],
                coverage=section["coverage"],
            )
            if claim:
                # Section titles carry intent absent from terse section prose.
                # Use them for selection only; preserve the cited answer text.
                claim["_retrieval_title"] = section.get("title", "")
                paths = section.get("source_paths", [])
                claim["_retrieval_is_test"] = bool(paths) and all("/tests/" in "/" + path for path in paths)
                for context in contexts:
                    if context is not section and set(paths).intersection(context.get("source_paths", [])):
                        claim["_retrieval_context"] = context["body"].split("\n\nCurrent cited source (", 1)[0].strip()
                        break
                if guide_count < 50 and section.get("record_id"):
                    annotation = await understanding_corrections.read(context_db, actor.org_id, product_id, section["record_id"])
                    if annotation["corrections"]:
                        claim["corrections"] = [
                            {
                                "revision": annotation["revision"],
                                "effective": annotation["effective"],
                                "conflicting_inference": annotation["conflicting_inference"],
                            }
                        ]
                claims.append(claim)
                guide_count += 1
    try:
        service_options = {"lock": lock}
        if optional_missing is not None:
            service_options["optional_missing"] = optional_missing
        services = await _service_claims(gateway_db, actor, product_id, **service_options)
    except HTTPException as error:
        if optional_missing is None or error.status_code != 503:
            raise
        optional_missing.append("findings")
        services = []
    claims.extend(claim for claim in services if not body.source_filters or claim["source_id"] in body.source_filters)
    source_coverage.extend({"source_id": claim["source_id"], "kind": claim["kind"], "coverage": claim["coverage"]} for claim in claims)
    return claims, source_coverage


def _partial_coverage(coverage):
    if isinstance(coverage, str):
        return coverage in {"partial", "unknown", "unavailable", "incomplete"}
    if not isinstance(coverage, dict):
        return False
    omissions = coverage.get("omitted_at_least", 0)
    if isinstance(omissions, dict):
        omissions = any(omissions.values())
    return bool(
        coverage.get("status", "complete") != "complete"
        or coverage.get("truncated")
        or coverage.get("omitted_items")
        or omissions
        or any(_partial_coverage(value) for value in coverage.values() if isinstance(value, dict | str))
    )


def _retrieval_terms(value):
    # Small inflection normalization keeps the fallback dependency-free. These
    # are retrieval terms only: returned claims and evidence remain unchanged.
    forms = {
        "locally": "local",
        "verification": "verify",
        "diagnostic": "diagnose",
        "diagnostics": "diagnose",
        "troubleshooting": "diagnose",
        "stuck": "diagnose",
        "checking": "verify",
        "check": "verify",
        "parts": "component",
        "configuration": "configure",
        "configured": "configure",
        "failure": "fail",
        "failed": "fail",
        "repo": "repository",
        "repositories": "repository",
        "retrieval": "retrieve",
        "retrieving": "retrieve",
        "searchable": "search",
        "ingestion": "ingest",
        "enforcement": "enforce",
        "generation": "generate",
        "generating": "generate",
        "calculation": "calculate",
        "calculating": "calculate",
        "saved": "save",
        "saving": "save",
    }
    terms = []
    value = re.sub(r"([a-z])([A-Z])", r"\1 \2", value)
    for term in re.findall(r"[a-z0-9]+", value.lower()):
        term = forms.get(term, term)
        if len(term) > 4 and term.endswith("s") and not term.endswith("ss"):
            term = term[:-1]
        terms.append(term)
    return terms


def _rank_claims(claims, question="", *, covered=(), relevant_only=False):
    words = set(_retrieval_terms(question)) - {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "the",
        "this",
        "to",
        "what",
        "where",
        "which",
        "with",
        "would",
        "become",
        "my",
        "its",
        "should",
        "want",
        "tell",
        "whether",
        "need",
        "please",
        "get",
        "see",
        "seems",
        "don",
        "t",
        "m",
        "s",
        "ve",
        "just",
        "using",
    }
    if re.search(r"what does .*?\bdo\b|main (?:parts|components)|start reading", question, re.I):
        words.update({"purpose", "architecture", "overview"})
    # These words describe the requested activity, rather than its subject.
    # "Guide generation tests" must not rank every unrelated test above guides.
    intent = {"change", "test", "cover", "behavior", "work", "run", "verify"}
    topics = words - intent

    # Distinctive terms beat ubiquitous Product vocabulary; length normalization
    # prevents a long overview winning simply by mentioning more query words.
    documents = [_retrieval_terms(re.sub(r"\[[^\]]*\]\([^)]*\)", "", claim["text"])) for claim in claims]
    titles = [set(_retrieval_terms(claim.get("_retrieval_title", "").rsplit(" / ", 1)[-1])) for claim in claims]
    ancestors = [
        set(_retrieval_terms(claim.get("_retrieval_title", "").rsplit(" / ", 1)[0])) - title if " / " in claim.get("_retrieval_title", "") else set()
        for claim, title in zip(claims, titles)
    ]
    # Thousands of terse symbol/file records must not change which guide
    # passages answer the question. Normalize within each evidence kind.
    corpora = {}
    for claim, terms, title, ancestor in zip(claims, documents, titles, ancestors):
        corpus = corpora.setdefault(claim["kind"], {"count": 0, "length": 0, "frequencies": Counter()})
        corpus["count"] += 1
        corpus["length"] += len(terms)
        corpus["frequencies"].update(set(terms) | title | ancestor)
    for corpus in corpora.values():
        corpus["weights"] = {term: math.log(1 + (corpus["count"] - count + 0.5) / (count + 0.5)) for term, count in corpus["frequencies"].items()}
    scores = {}
    for claim, terms, title, ancestor in zip(claims, documents, titles, ancestors):
        corpus = corpora[claim["kind"]]
        weights = corpus["weights"]
        average_length = corpus["length"] / corpus["count"] or 1
        counts = Counter(terms)
        length_penalty = 1.2 * (0.25 + 0.75 * len(terms) / average_length)
        score = sum(
            weights.get(term, 0)
            * (2.2 * counts[term] / (counts[term] + length_penalty) + 2 * (term in title) + 0.25 * (term in ancestor))
            * (0.1 if topics and term in intent else 1)
            * (0.3 if term in covered else 1)
            for term in words
        )
        if words and not words.intersection(counts.keys() | title):
            score = 0
        leaf_title = set(_retrieval_terms(claim.get("_retrieval_title", "").rsplit(" / ", 1)[-1]))
        if ("test" in leaf_title or claim.get("_retrieval_is_test")) and not {"test", "verify"}.intersection(words):
            score *= 0.25
        if "legacy" in title and "legacy" not in words and "product" in words:
            score *= 0.1
        scores[id(claim)] = score

    # A matching topic can contextualize a command block whose own words are
    # only "uv run pytest". Preserve the parent's relevance multiplicatively:
    # unlike the old additive topic score, an unrelated child still scores zero
    # and siblings retain their own relative relevance. Only selected passage
    # words count as covered, so another requested subject can still compete.
    for claim in claims:
        title = claim.get("_retrieval_title", "")
        if claim["kind"] == "guide" and " / " in title:
            context_terms = set(_retrieval_terms(title.split(" / ", 1)[0]))
            context_overlap = sum((0.1 if term in intent else 1) for term in words.intersection(context_terms) if term not in covered)
            scores[id(claim)] *= 1 + 10 * context_overlap

    def relevance(claim):
        return scores[id(claim)]

    claims = sorted((claim for claim in claims if not relevant_only or relevance(claim) > 0), key=relevance, reverse=True)
    groups = {}
    for claim in claims:
        groups.setdefault(claim["source_id"], deque()).append(claim)
    ranked = []
    while groups:
        for source_id in sorted(groups, key=lambda source: (-relevance(groups[source][0]), source)):
            ranked.append(groups[source_id].popleft())
            if not groups[source_id]:
                del groups[source_id]
    return ranked


def _public_claim(claim):
    return {key: value for key, value in claim.items() if not key.startswith("_retrieval_")}


def _claim_bytes(claim):
    return len(json.dumps(_public_claim(claim), ensure_ascii=False, sort_keys=True).encode("utf-8"))


def _with_context(picked, claims):
    result = []
    for claim in picked:
        context = claim.get("_retrieval_context")
        if context:
            match = next(
                (
                    item
                    for item in claims
                    if item["source_id"] == claim["source_id"] and item["analyzed_revision"] == claim["analyzed_revision"] and item["text"] == context
                ),
                None,
            )
            if match is None:
                continue  # Never release a section after losing its qualifier.
            if match not in result:
                result.append(match)
        if claim not in result:
            result.append(claim)
    return result


def _compound_claims(claims, body, maximum):
    """Fit complete cited passages for independently requested question parts.

    Keep the leading subject's best passage, then consider bounded alternatives
    for the remaining subjects together. A greedy first choice can otherwise
    spend the entire envelope on one subject's citation metadata. Other source
    mixes retain the ordinary fair rounds; no citation or prose is shortened.
    """
    if len({claim["source_id"] for claim in claims}) != 1:
        return []
    # Preserve explicit requested parts in ordinary multi-question prompts too.
    # Split only at question boundaries or a new interrogative clause; commas
    # inside a procedure or condition are not independent evidence requests.
    clauses = [
        clause.strip(" ?")
        for clause in re.split(
            r"\?\s*|,\s*(?:and\s+)?(?=(?:what|where|how|which|why)\b)|\s+and\s+(?=(?:what|where|how|which|why)\b)", body.question, flags=re.I
        )
        if clause.strip(" ?")
    ]
    if len(clauses) == 1:
        clauses = [clause for clause in re.split(r",\s*|\s+and\s+", body.question, flags=re.I) if clause.strip()]
        if any(len(clause.split()) > 8 or "?" in clause for clause in clauses):
            return []
    if not 2 <= len(clauses) <= min(4, body.max_items):
        return []
    if any(re.search(r"\b(?:it|its|this|that|these|those|their)\b", clause, re.I) for clause in clauses[1:]):
        # Dependent clauses need the original subject ("which tests cover it").
        # Keep joint relevance instead of selecting unrelated tests or checks.
        return []
    guides = [claim for claim in claims if claim["kind"] == "guide"]
    choices = [_rank_claims(guides, clause, relevant_only=True)[:8] for clause in clauses]
    if not all(choices) or len({id(options[0]) for options in choices}) == 1:
        return []
    # At most 8**3 combinations; cache envelope costs before enumeration.
    costs = {id(claim): _claim_bytes(claim) for options in choices for claim in options}
    best, best_order = [], None
    for ranks in product(*(range(len(options)) for options in choices[1:])):
        picked = [choices[0][0], *(options[rank] for options, rank in zip(choices[1:], ranks))]
        picked = _with_context(list({id(claim): claim for claim in picked}.values()), claims)
        size = sum(costs.get(id(claim), _claim_bytes(claim)) for claim in picked)
        order = (sum(ranks), max(ranks), -size)
        if len(picked) <= body.max_items and size <= maximum and (best_order is None or order < best_order):
            best, best_order = picked, order
    return best


def _requested_parts(question):
    """Split explicit question clauses; keep noun lists inside a clause intact."""
    parts = [
        part.strip(" ?")
        for part in re.split(
            r"\?\s*|,\s*(?:and\s+)?(?=(?:what|where|how|which|why)\b)|\s+and\s+(?=(?:what|where|how|which|why)\b)",
            question,
            flags=re.I,
        )
        if part.strip(" ?")
    ]
    if len(parts) == 1:
        parts = [part.strip(" ?") for part in re.split(r"\s+and\s+", question, flags=re.I) if part.strip(" ?")]
    return parts if 2 <= len(parts) <= 4 else []


def _complementary_pair(definition, guides, claims, body, maximum):
    """Pack the other requested parts before repeating the source definition."""
    parts = _requested_parts(body.question)
    subjects = set(definition.get("_retrieval_definition_terms", []))
    terms = [set(_retrieval_terms(part)) - repository_passages.STOP for part in parts]
    covered = [len(subjects.intersection(part)) for part in terms]
    if not covered or not max(covered):
        return []
    implemented = max(range(len(parts)), key=lambda index: covered[index])
    choices = []
    for index, part in enumerate(parts):
        if index == implemented:
            continue
        ranked = _rank_claims(guides, part, relevant_only=True)
        # A mixed paragraph mentioning one requested object must not crowd out
        # a complete answer to that part. Existing relevance breaks coverage ties.
        ranked.sort(key=lambda claim: -len(terms[index].intersection(_retrieval_terms(claim["text"] + " " + claim.get("_retrieval_title", "")))))
        choices.append(ranked[:8])
    if not all(choices):
        return []
    best, best_order = [], None
    for ranks in product(*(range(len(options)) for options in choices)):
        explanations = list({id(options[rank]): options[rank] for options, rank in zip(choices, ranks)}.values())
        picked = _with_context([*explanations, definition], claims)
        if definition not in picked or any(guide not in picked for guide in explanations):
            continue
        size = sum(_claim_bytes(claim) for claim in picked)
        order = (sum(ranks), max(ranks), size)
        if len(picked) <= body.max_items and size <= maximum and (best_order is None or order < best_order):
            best, best_order = picked, order
    return best


def _implementation_pair(claims, body, maximum):
    """Keep a matching implementation definition beside its source's explanation.

    Both inputs are already admitted evidence. Reserve their complete citation
    envelopes together before additional prose fills the response. This is
    bounded selection, not synthesis or a waiver of applicability qualifiers.
    """
    if body.max_items < 2:
        return []
    definitions = [claim for claim in claims if claim["kind"] == repository_passages.KIND and claim.get("_retrieval_definition")]
    ranked = _rank_claims(definitions, body.question, relevant_only=True)
    # Retain the source reader's declaration specificity through final packing.
    # Repetitive display prose must not displace definitions of more requested subjects.
    ranked.sort(key=lambda claim: -len(claim.get("_retrieval_definition_terms", [])))
    for definition in ranked[:8]:
        guides = [
            claim
            for claim in claims
            if claim["kind"] == "guide"
            and claim["source_id"] == definition["source_id"]
            and claim["analyzed_revision"] == definition["analyzed_revision"]
        ]
        complementary = _complementary_pair(definition, guides, claims, body, maximum)
        if complementary:
            return complementary
        for guide in _rank_claims(guides, body.question, relevant_only=True)[:8]:
            pair = _with_context([guide, definition], claims)
            if definition not in pair or guide not in pair:
                continue
            if len(pair) <= body.max_items and sum(_claim_bytes(claim) for claim in pair) <= maximum:
                return pair
    return []


def _bound_claims(claims, body, model_token_limit):
    maximum = min(body.max_tokens, model_token_limit)
    selected = []
    used_bytes = 0
    omissions = {"items": 0, "tokens": 0}
    remaining = list(claims)
    contexts = {(claim["source_id"], claim["analyzed_revision"], claim.get("_retrieval_context")) for claim in claims}
    source_order = {
        id(claim): -1 if (claim["source_id"], claim["analyzed_revision"], claim["text"]) in contexts else index for index, claim in enumerate(claims)
    }
    selected_order = {}
    covered = set()
    source_counts = Counter()
    topic_order = {}
    for candidate in _rank_claims(claims, body.question):
        title = candidate.get("_retrieval_title", "")
        if candidate["kind"] == "guide" and " / " in title:
            key = (candidate["source_id"], title.split(" / ", 1)[0])
            topic_order.setdefault(key, len(topic_order))

    def display_order(candidate):
        native_order = source_order[id(candidate)]
        key = (candidate["source_id"], candidate.get("_retrieval_title", "").split(" / ", 1)[0])
        return (-1 if native_order == -1 else topic_order.get(key, 0), native_order)

    initial = _implementation_pair(claims, body, maximum) or _compound_claims(claims, body, maximum)
    for candidate in initial:
        claim = _public_claim(candidate)
        selected.append(claim)
        selected_order[id(claim)] = display_order(candidate)
        used_bytes += _claim_bytes(candidate)
        remaining.remove(candidate)
        source_counts[claim["source_id"]] += 1
        covered.update(_retrieval_terms(candidate["text"] + " " + candidate.get("_retrieval_title", "").rsplit(" / ", 1)[-1]))
    while remaining:
        if len(selected) >= body.max_items:
            omissions["items"] += len(remaining)
            break
        ranked = _rank_claims(remaining, body.question, covered=covered)
        # Retain fair source rounds while giving uncovered parts of a compound
        # question room. Only selected claims affect coverage, never a claim
        # that was skipped because its immutable citation envelope did not fit.
        ranked.sort(key=lambda claim: source_counts[claim["source_id"]])
        for candidate in ranked:
            remaining.remove(candidate)
            additions = [item for item in _with_context([candidate], claims) if _public_claim(item) not in selected]
            size = sum(_claim_bytes(item) for item in additions)
            if not additions:
                continue
            if len(selected) + len(additions) > body.max_items:
                omissions["items"] += len(additions)
                continue
            if used_bytes + size > maximum:
                omissions["tokens"] += 1
                continue
            for item in additions:
                claim = _public_claim(item)
                selected.append(claim)
                selected_order[id(claim)] = display_order(item)
                if item in remaining:
                    remaining.remove(item)
                source_counts[claim["source_id"]] += 1
                covered.update(_retrieval_terms(item["text"] + " " + item.get("_retrieval_title", "").rsplit(" / ", 1)[-1]))
            used_bytes += size
            break
    # Read the chosen guide passages in their documented workflow order while
    # retaining the selection's slots for other sources and evidence kinds.
    guides = {}
    for claim in sorted(selected, key=lambda item: selected_order[id(item)]):
        if claim["kind"] == "guide":
            guides.setdefault(claim["source_id"], deque()).append(claim)
    selected = [guides[claim["source_id"]].popleft() if claim["kind"] == "guide" else claim for claim in selected]
    return selected, {
        "truncated": bool(sum(omissions.values())),
        "omitted_at_least": omissions,
        "effective_max_tokens": maximum,
        "accounting": "claim_json_utf8_bytes_upper_bound",
    }


async def verify_answer_current(answer, context_db, gateway_db, actor, product_id, *, allow_optional_unavailable=False):
    """Fence the exact cited claims, without a second search or a second budget admission."""
    await require_product_access(gateway_db, actor, product_id, lock=True)
    view = getattr(answer, "architecture_view", None)
    if view is not None and view.product_id != product_id:
        raise HTTPException(404, "Product architecture scope changed")
    if view is not None and not any(section.claims for section in answer.sections):
        # This is a view reference, not cached source content. The UI reads the map
        # through its own current Product/source authorization on every opening.
        return
    passages = [
        cited if isinstance(cited, dict) else cited.model_dump(exclude_unset=True)
        for section in answer.sections
        for cited in section.claims
        if (cited.get("kind") if isinstance(cited, dict) else cited.kind) == indexed_passages.KIND
    ]
    await indexed_passages.verify(context_db, gateway_db, actor, product_id, passages)
    saved_passages = [
        cited if isinstance(cited, dict) else cited.model_dump(exclude_unset=True)
        for section in answer.sections
        for cited in section.claims
        if (cited.get("kind") if isinstance(cited, dict) else cited.kind) == repository_passages.KIND
    ]
    await repository_passages.verify(context_db, gateway_db, actor, product_id, saved_passages)
    rows = await context_db.execute(
        text("""SELECT id FROM knowledge_assets WHERE tenant_id=:tenant_id AND product_id=:product_id
            AND status IN ('complete','partial') ORDER BY id LIMIT 1001 FOR SHARE"""),
        {"tenant_id": actor.org_id, "product_id": product_id},
    )
    asset_ids = rows.scalars().all()
    if len(asset_ids) > 1000:
        raise HTTPException(503, "Product source fence exceeds bound")
    claims, _ = await _collect_claims(
        SimpleNamespace(source_filters=[]),
        context_db,
        gateway_db,
        actor,
        product_id,
        SimpleNamespace(items=[SimpleNamespace(asset=SimpleNamespace(id=asset_id)) for asset_id in asset_ids]),
        lock=True,
        optional_missing=[] if allow_optional_unavailable else None,
    )
    current = _cite(claims)
    for section in answer.sections:
        for cited in section.claims:
            expected = cited if isinstance(cited, dict) else cited.model_dump(exclude_unset=True)
            if expected.get("kind") in (indexed_passages.KIND, repository_passages.KIND):
                continue
            if not any(
                all(claim.get(field, [] if field == "corrections" else None) == value for field, value in expected.items()) for claim in current
            ):
                raise HTTPException(404, "Product evidence is no longer available")


async def assemble_answer(body, context_db, gateway_db, actor, product_id, request, *, before_release: Callable[[], Awaitable[None]] | None = None):
    await require_product_access(gateway_db, actor, product_id, lock=True)
    if body.view == "architecture":
        if before_release is not None:
            await before_release()
        await require_product_access(gateway_db, actor, product_id, lock=True)
        return {
            "sections": [{"title": "Architecture view", "claims": []}],
            "architecture_view": {"product_id": product_id, "source_ids": body.source_filters},
            "message": (
                "Display the Product architecture view. It loads current authorized structural evidence and reports indexing gaps. "
                "Do not claim a diagram was saved; the user can save it from the view."
            ),
            "coverage": {"status": "partial", "missing_sources": ["architecture_pending_read"], "unavailable_services": []},
            "mixed_revisions": [],
            "truncation": {"truncated": False},
        }
    _, configuration = await capability_configuration.load(context_db, actor.org_id, product_id)
    if not configuration.capabilities.search:
        raise HTTPException(503, "Product search is unavailable")
    search_failure = None
    try:
        result = await search_knowledge(
            KnowledgeSearchRequest(query=body.question, scope="product", product_id=product_id, limit=20),
            context_db,
            gateway_db,
            actor,
            request,
        )
    except SearchBudgetUnavailable as error:
        # No new search is authorized. Stored guide/service reads have their
        # own current-access fences and remain useful without paid inference.
        search_failure = error
        result = KnowledgeSearchResponse(items=[], query=body.question)
    all_claims, source_coverage = await _collect_claims(body, context_db, gateway_db, actor, product_id, result)
    repository_snapshot = {
        "claims": [claim for claim in all_claims if claim["kind"] == repository_passages.KIND],
        "coverage": [
            item
            for item in source_coverage
            if item["kind"] == "repository" and item["coverage"] == {"status": "unavailable", "basis": "saved_repository_excerpt"}
        ],
    }
    current_claims = [
        claim
        for claim in all_claims
        if body.freshness_policy == "include_stale"
        or (claim["native_revision"] == claim["analyzed_revision"] and not claim.get("conflicting_revisions"))
    ]
    claims, truncation = _bound_claims(_cite(deepcopy(current_claims)), body, configuration.limits.model_tokens)
    if search_failure is not None and not claims:
        raise search_failure
    formatted = format_claims(deepcopy(claims))
    if before_release is not None:
        await before_release()
    await require_product_access(gateway_db, actor, product_id, lock=True)
    if (all_claims, source_coverage) != await _collect_claims(
        body, context_db, gateway_db, actor, product_id, result, lock=True, repository_snapshot=repository_snapshot
    ):
        raise HTTPException(404, "Product evidence is no longer available")
    mixed = []
    revisions = {}
    for claim in all_claims:
        # Passage revisions identify an indexed attempt, not an upstream commit.
        # Comparing the two namespaces would falsely report mixed revisions.
        if claim["kind"] == indexed_passages.KIND:
            continue
        versions = revisions.setdefault(claim["source_id"], set())
        versions.add(str(claim["native_revision"]))
        versions.update(str(revision) for revision in claim.get("conflicting_revisions", []))
        if claim["native_revision"] != claim["analyzed_revision"]:
            versions.add(str(claim["analyzed_revision"]))
    for source_id, versions in revisions.items():
        if len(versions) > 1:
            mixed.append({"source_id": source_id, "revisions": sorted(versions)})
    unavailable = sorted({claim["source_id"] for claim in all_claims if claim.get("service_status") == "unavailable"})
    claims = validate_claims(formatted, claims)
    present = {"repository" if claim["kind"] == repository_passages.KIND else claim["kind"] for claim in claims}
    missing = [kind for kind in ("repository", "guide", "service") if kind not in present]
    if search_failure is not None:
        missing.append("indexed_search")
    partial_sources = []
    for source in source_coverage:
        if _partial_coverage(source["coverage"]) and source not in partial_sources:
            partial_sources.append(source)
    return {
        "sections": [{"title": "Evidence", "claims": claims}],
        "retrieval": {
            "status": "saved_evidence_only" if search_failure is not None else "searched",
            "reason": "context_search_budget_unavailable" if search_failure is not None else None,
            "message": (
                "Semantic repository search is unavailable. These saved guide and source excerpts may not answer all parts of your question."
                if search_failure is not None
                else "Retrieved evidence is bounded to the indexed source revisions."
            ),
        },
        "freshness": {
            "basis": "indexed_revision_not_branch_head",
            "message": (
                "Compare analyzed_revision with the commit you want to check. Current evidence is current for the indexed snapshot, "
                "not proof that the latest repository branch was analyzed. If revisions differ, refresh the source and verify its completed revision."
            ),
            "sources": [
                {"source_id": source_id, "analyzed_revision": revision}
                for source_id, revision in sorted({(claim["source_id"], claim["analyzed_revision"]) for claim in claims if claim["kind"] == "guide"})
            ],
        },
        "mixed_revisions": mixed,
        "corrections": [{"source_id": claim["source_id"], "entries": claim["corrections"]} for claim in claims if claim.get("corrections")],
        "coverage": {
            "status": "partial" if missing or mixed or unavailable or truncation["truncated"] or partial_sources else "complete",
            "missing_sources": missing,
            "unavailable_services": unavailable,
            **({"partial_sources": partial_sources} if partial_sources else {}),
        },
        "truncation": truncation,
    }


@router.post("/explain")
async def explain_product(
    product_id: str,
    body: ExplainRequest,
    request: Request,
    response: Response,
    context_db: AsyncSession = Depends(get_agent_context_db),
    gateway_db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    try:
        if str(UUID(product_id)) != product_id:
            raise ValueError
    except ValueError:
        raise HTTPException(404, "Product not found") from None
    if actor.account_type != "human":
        raise HTTPException(404, "Product not found")
    response.headers["Cache-Control"] = "no-store"
    return await assemble_answer(body, context_db, gateway_db, actor, product_id, request)
