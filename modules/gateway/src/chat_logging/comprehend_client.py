"""Amazon Comprehend PII detection client.

Issue #143: Provides async PII detection using Amazon Comprehend.

Uses asyncio.to_thread for non-blocking Comprehend API calls.
"""

import asyncio
import hashlib
import logging
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import boto3
from botocore.exceptions import ClientError

from src.chat_logging.scrubber import redact_numeric_value

logger = logging.getLogger(__name__)

PII_DETECTION_FAILED_PLACEHOLDER = "[PII:DETECTION_FAILED]"

# PII entity types that Comprehend can detect
# https://docs.aws.amazon.com/comprehend/latest/dg/how-pii.html
PII_ENTITY_TYPES = {
    "NAME": "NAME",  # Full names
    "EMAIL": "EMAIL",  # Email addresses
    "PHONE": "PHONE",  # Phone numbers
    "SSN": "SSN",  # Social Security Numbers
    "CREDIT_DEBIT_NUMBER": "CREDIT_CARD",  # Credit/debit card numbers
    "ADDRESS": "ADDRESS",  # Physical addresses
    "DATE_TIME": "DATE_TIME",  # Dates and times (not always PII)
    "BANK_ACCOUNT_NUMBER": "BANK_ACCOUNT",  # Bank account numbers
    "BANK_ROUTING": "BANK_ROUTING",  # Bank routing numbers
    "PASSPORT_NUMBER": "PASSPORT",  # Passport numbers
    "DRIVER_ID": "DRIVER_LICENSE",  # Driver's license numbers
    "IP_ADDRESS": "IP_ADDRESS",  # IP addresses
    "MAC_ADDRESS": "MAC_ADDRESS",  # MAC addresses
    "URL": "URL",  # URLs (not always PII)
    "AGE": "AGE",  # Age information
    "USERNAME": "USERNAME",  # Usernames
    "PASSWORD": "PASSWORD",  # Passwords
    "AWS_ACCESS_KEY": "AWS_ACCESS_KEY",  # AWS access keys
    "AWS_SECRET_KEY": "AWS_SECRET_KEY",  # AWS secret keys
}

# Default PII types to redact (exclude non-sensitive types)
DEFAULT_PII_TYPES_TO_REDACT = {
    "NAME",
    "EMAIL",
    "PHONE",
    "SSN",
    "CREDIT_DEBIT_NUMBER",
    "ADDRESS",
    "BANK_ACCOUNT_NUMBER",
    "BANK_ROUTING",
    "PASSPORT_NUMBER",
    "DRIVER_ID",
    "IP_ADDRESS",
    "USERNAME",
    "PASSWORD",
    "AWS_ACCESS_KEY",
    "AWS_SECRET_KEY",
}


# Dict keys whose string values are API structure (enums and model ids), not
# user content. Sending them to Comprehend costs a call each, billed at the
# 300 character minimum, and they cannot carry PII.
STRUCTURAL_KEYS = frozenset({"role", "type", "model", "stop_reason", "stop_sequence", "finish_reason", "object"})

# Comprehend bills per 100 characters with a 3 unit (300 character) minimum
# per synchronous request.
COMPREHEND_MIN_BILLED_CHARS = 300

# Org that the current chat-log task is scanning for. Set by ChatLoggingService
# so the daily budget can be enforced without threading org_id through the
# recursive dict/list walkers.
scan_org_id: ContextVar[str | None] = ContextVar("comprehend_scan_org_id", default=None)

# Upper bound on characters held by the result cache (inputs are hashed, values
# are the redacted text), about 16 MB per process.
DEFAULT_CACHE_MAX_CHARS = 16_000_000

BUDGET_EXCEEDED_ERROR = "Comprehend daily budget exceeded"


@dataclass
class PiiDetectionResult:
    """Result of PII detection and redaction."""

    content: str
    redactions_count: int = 0
    pii_types_found: list[str] = field(default_factory=list)
    entities: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    # Characters billed by Comprehend for this result (0 for cache hits and skips).
    billed_chars: int = 0


class ComprehendPiiDetector:
    """Async wrapper for Amazon Comprehend PII detection.

    Uses asyncio.to_thread to make blocking boto3 calls non-blocking.
    """

    # Maximum text size for Comprehend (100KB)
    MAX_TEXT_SIZE = 100_000
    # Confidence threshold for PII detection
    DEFAULT_CONFIDENCE_THRESHOLD = 0.7

    def __init__(
        self,
        region_name: str = "us-east-1",
        pii_types_to_redact: set[str] | None = None,
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        daily_char_budget_per_org: int = 0,
        cache_max_chars: int = DEFAULT_CACHE_MAX_CHARS,
    ) -> None:
        """Initialize the Comprehend PII detector.

        Args:
            region_name: AWS region for Comprehend
            pii_types_to_redact: Set of PII types to redact.
                               Defaults to DEFAULT_PII_TYPES_TO_REDACT.
            confidence_threshold: Minimum confidence score to redact (0.0-1.0)
            daily_char_budget_per_org: Billed characters per org per UTC day,
                per process. 0 means unlimited. Over budget, scans fail closed.
            cache_max_chars: Bound on characters held by the result cache.
        """
        self._region_name = region_name
        self._pii_types_to_redact = pii_types_to_redact or DEFAULT_PII_TYPES_TO_REDACT
        self._confidence_threshold = confidence_threshold
        self._client: Any = None
        self._daily_char_budget_per_org = daily_char_budget_per_org
        self._budget_day = ""
        self._budget_used: dict[str, int] = {}
        self._cache_max_chars = cache_max_chars
        self._cache: OrderedDict[str, PiiDetectionResult] = OrderedDict()
        self._cache_chars = 0

    @staticmethod
    def _today() -> str:
        return datetime.now(UTC).date().isoformat()

    def _try_charge(self, org_id: str, billed_chars: int) -> bool:
        """Reserve billed characters against the org's daily budget."""
        if self._daily_char_budget_per_org <= 0:
            return True
        today = self._today()
        if today != self._budget_day:
            self._budget_day = today
            self._budget_used = {}
        used = self._budget_used.get(org_id, 0)
        if used + billed_chars > self._daily_char_budget_per_org:
            if used <= self._daily_char_budget_per_org:
                logger.warning(
                    "Comprehend daily budget reached; failing closed for this org until UTC midnight",
                    extra={"org_id": org_id, "budget_chars": self._daily_char_budget_per_org},
                )
                # Mark exhausted so the warning is logged once per org per day.
                self._budget_used[org_id] = self._daily_char_budget_per_org + 1
            return False
        self._budget_used[org_id] = used + billed_chars
        return True

    def _cache_get(self, key: str) -> PiiDetectionResult | None:
        hit = self._cache.get(key)
        if hit is not None:
            self._cache.move_to_end(key)
        return hit

    def _cache_put(self, key: str, result: PiiDetectionResult) -> None:
        size = len(result.content)
        if size > self._cache_max_chars:
            return
        self._cache[key] = result
        self._cache_chars += size
        while self._cache_chars > self._cache_max_chars:
            _, evicted = self._cache.popitem(last=False)
            self._cache_chars -= len(evicted.content)

    def _get_client(self) -> Any:
        """Get or create the Comprehend client.

        Returns:
            boto3 Comprehend client
        """
        if self._client is None:
            self._client = boto3.client("comprehend", region_name=self._region_name)
        return self._client

    async def detect_and_redact(self, text: str, language_code: str = "en") -> PiiDetectionResult:
        """Detect and redact PII from text asynchronously.

        Args:
            text: Text to analyze for PII
            language_code: Language code (default: "en")

        Returns:
            PiiDetectionResult with redacted text and metadata
        """
        if not text:
            return PiiDetectionResult(content="")

        # Truncate if too long
        if len(text) > self.MAX_TEXT_SIZE:
            logger.warning(f"Text truncated from {len(text)} to {self.MAX_TEXT_SIZE} bytes for Comprehend")
            text = text[: self.MAX_TEXT_SIZE]

        # Conversation history is re-sent on every turn, so identical text recurs.
        cache_key = hashlib.sha256(f"{language_code}\0{text}".encode()).hexdigest()
        cached = self._cache_get(cache_key)
        if cached is not None:
            return PiiDetectionResult(
                content=cached.content,
                redactions_count=cached.redactions_count,
                pii_types_found=list(cached.pii_types_found),
                entities=list(cached.entities),
            )

        billed_chars = max(len(text), COMPREHEND_MIN_BILLED_CHARS)
        if not self._try_charge(scan_org_id.get() or "unknown", billed_chars):
            return PiiDetectionResult(
                content=PII_DETECTION_FAILED_PLACEHOLDER,
                redactions_count=1,
                error=BUDGET_EXCEEDED_ERROR,
            )

        try:
            # Run synchronous Comprehend call in thread pool
            result = await asyncio.to_thread(self._detect_pii_sync, text, language_code)
            result.billed_chars = billed_chars
            self._cache_put(cache_key, result)
            return result
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "Unknown")
            error_msg = f"Comprehend API error: {error_code}"
            logger.error(error_msg)
            return PiiDetectionResult(
                content=PII_DETECTION_FAILED_PLACEHOLDER,
                redactions_count=1,
                error=error_msg,
            )
        except Exception as e:
            error_msg = f"PII detection error: {type(e).__name__}"
            logger.error(error_msg)
            return PiiDetectionResult(
                content=PII_DETECTION_FAILED_PLACEHOLDER,
                redactions_count=1,
                error=error_msg,
            )

    def _detect_pii_sync(self, text: str, language_code: str) -> PiiDetectionResult:
        """Synchronous PII detection (runs in thread pool).

        Args:
            text: Text to analyze
            language_code: Language code

        Returns:
            PiiDetectionResult with redacted text
        """
        client = self._get_client()

        # Call Comprehend DetectPiiEntities
        response = client.detect_pii_entities(
            Text=text,
            LanguageCode=language_code,
        )

        entities = response.get("Entities", [])

        # Filter entities by type and confidence
        filtered_entities = [
            entity for entity in entities if entity.get("Type") in self._pii_types_to_redact and entity.get("Score", 0) >= self._confidence_threshold
        ]

        if not filtered_entities:
            return PiiDetectionResult(content=text, entities=entities)

        # Sort by start offset (descending) to replace from end to start
        filtered_entities.sort(key=lambda x: x.get("BeginOffset", 0), reverse=True)

        # Redact PII entities
        redacted_text = text
        pii_types_found: set[str] = set()

        for entity in filtered_entities:
            entity_type = entity.get("Type", "UNKNOWN")
            begin = entity.get("BeginOffset", 0)
            end = entity.get("EndOffset", 0)

            # Map Comprehend type to display name
            display_type = PII_ENTITY_TYPES.get(entity_type, entity_type)
            replacement = f"[PII:{display_type}]"

            redacted_text = redacted_text[:begin] + replacement + redacted_text[end:]
            pii_types_found.add(display_type)

        return PiiDetectionResult(
            content=redacted_text,
            redactions_count=len(filtered_entities),
            pii_types_found=list(pii_types_found),
            entities=[
                {
                    "type": e.get("Type"),
                    "score": e.get("Score"),
                    "begin": e.get("BeginOffset"),
                    "end": e.get("EndOffset"),
                }
                for e in filtered_entities
            ],
        )

    async def detect_and_redact_dict(
        self,
        data: dict[str, Any],
        language_code: str = "en",
        depth: int = 0,
        max_depth: int = 10,
        path: tuple[str, ...] = (),
    ) -> tuple[dict[str, Any], PiiDetectionResult]:
        """Recursively detect and redact PII from a dictionary.

        Args:
            data: Dictionary to process
            language_code: Language code
            depth: Current recursion depth
            max_depth: Maximum recursion depth

        Returns:
            Tuple of (redacted_dict, combined_result)
        """
        if depth > max_depth:
            return data, PiiDetectionResult(content="", error="Maximum PII detection depth exceeded")

        redacted = {}
        total_redactions = 0
        total_billed = 0
        all_pii_types: set[str] = set()
        errors: list[str] = []

        for key, value in data.items():
            value_path = (*path, str(key))
            if isinstance(value, str) and key in STRUCTURAL_KEYS:
                redacted[key] = value
            elif isinstance(value, str) and value:
                result = await self.detect_and_redact(value, language_code)
                redacted[key] = result.content
                total_redactions += result.redactions_count
                total_billed += result.billed_chars
                all_pii_types.update(result.pii_types_found)
                if result.error:
                    errors.append(result.error)
            elif isinstance(value, dict):
                nested_data, result = await self.detect_and_redact_dict(value, language_code, depth + 1, max_depth, value_path)
                redacted[key] = nested_data
                total_redactions += result.redactions_count
                total_billed += result.billed_chars
                all_pii_types.update(result.pii_types_found)
                if result.error:
                    errors.append(result.error)
            elif isinstance(value, list):
                nested_list, result = await self._process_list(value, language_code, depth + 1, max_depth, value_path)
                redacted[key] = nested_list
                total_redactions += result.redactions_count
                total_billed += result.billed_chars
                all_pii_types.update(result.pii_types_found)
                if result.error:
                    errors.append(result.error)
            elif redaction := redact_numeric_value(value, value_path):
                redacted[key] = redaction[0]
                total_redactions += 1
                all_pii_types.add(redaction[2])
            else:
                redacted[key] = value

        combined_result = PiiDetectionResult(
            content="",
            redactions_count=total_redactions,
            pii_types_found=list(all_pii_types),
            billed_chars=total_billed,
            error="; ".join(dict.fromkeys(errors)) or None,
        )

        return redacted, combined_result

    async def _process_list(
        self,
        data: list[Any],
        language_code: str,
        depth: int,
        max_depth: int,
        path: tuple[str, ...] = (),
    ) -> tuple[list[Any], PiiDetectionResult]:
        """Process a list for PII detection.

        Args:
            data: List to process
            language_code: Language code
            depth: Current recursion depth
            max_depth: Maximum recursion depth

        Returns:
            Tuple of (redacted_list, combined_result)
        """
        if depth > max_depth:
            return data, PiiDetectionResult(content="", error="Maximum PII detection depth exceeded")

        redacted = []
        total_redactions = 0
        total_billed = 0
        all_pii_types: set[str] = set()
        errors: list[str] = []

        for item in data:
            if isinstance(item, str) and item:
                result = await self.detect_and_redact(item, language_code)
                redacted.append(result.content)
                total_redactions += result.redactions_count
                total_billed += result.billed_chars
                all_pii_types.update(result.pii_types_found)
                if result.error:
                    errors.append(result.error)
            elif isinstance(item, dict):
                nested_data, result = await self.detect_and_redact_dict(item, language_code, depth + 1, max_depth, path)
                redacted.append(nested_data)
                total_redactions += result.redactions_count
                total_billed += result.billed_chars
                all_pii_types.update(result.pii_types_found)
                if result.error:
                    errors.append(result.error)
            elif isinstance(item, list):
                nested_list, result = await self._process_list(item, language_code, depth + 1, max_depth, path)
                redacted.append(nested_list)
                total_redactions += result.redactions_count
                total_billed += result.billed_chars
                all_pii_types.update(result.pii_types_found)
                if result.error:
                    errors.append(result.error)
            elif redaction := redact_numeric_value(item, path):
                redacted.append(redaction[0])
                total_redactions += 1
                all_pii_types.add(redaction[2])
            else:
                redacted.append(item)

        combined_result = PiiDetectionResult(
            content="",
            redactions_count=total_redactions,
            pii_types_found=list(all_pii_types),
            billed_chars=total_billed,
            error="; ".join(dict.fromkeys(errors)) or None,
        )

        return redacted, combined_result
