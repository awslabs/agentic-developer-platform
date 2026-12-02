"""Unit tests for Comprehend PII detection (Issue #143)."""

from unittest.mock import MagicMock, patch

import pytest

from src.chat_logging.comprehend_client import (
    PII_DETECTION_FAILED_PLACEHOLDER,
    ComprehendPiiDetector,
    PiiDetectionResult,
    scan_org_id,
)


class TestComprehendPiiDetector:
    """Tests for Amazon Comprehend PII detection client."""

    @pytest.fixture
    def detector(self):
        """Create a PII detector with mocked client."""
        return ComprehendPiiDetector(region_name="us-east-1")

    @pytest.fixture
    def mock_comprehend_response_with_pii(self):
        """Mock Comprehend response with PII entities."""
        return {
            "Entities": [
                {
                    "Type": "EMAIL",
                    "Score": 0.99,
                    "BeginOffset": 20,
                    "EndOffset": 35,
                },
                {
                    "Type": "NAME",
                    "Score": 0.95,
                    "BeginOffset": 0,
                    "EndOffset": 8,
                },
            ]
        }

    @pytest.fixture
    def mock_comprehend_response_empty(self):
        """Mock Comprehend response with no PII."""
        return {"Entities": []}

    @pytest.mark.asyncio
    async def test_detect_and_redact_email(self, detector):
        """Test email PII detection and redaction."""
        text = "John Doe john.doe@example.com"

        with patch.object(detector, "_get_client") as mock_client_getter:
            mock_client = MagicMock()
            mock_client.detect_pii_entities.return_value = {
                "Entities": [
                    {
                        "Type": "EMAIL",
                        "Score": 0.99,
                        "BeginOffset": 9,
                        "EndOffset": 29,
                    },
                ]
            }
            mock_client_getter.return_value = mock_client

            result = await detector.detect_and_redact(text)

            assert "john.doe@example.com" not in result.content
            assert "[PII:EMAIL]" in result.content
            assert "EMAIL" in result.pii_types_found
            assert result.redactions_count == 1

    @pytest.mark.asyncio
    async def test_detect_and_redact_name(self, detector):
        """Test name PII detection and redaction."""
        text = "Contact John Smith for details."

        with patch.object(detector, "_get_client") as mock_client_getter:
            mock_client = MagicMock()
            mock_client.detect_pii_entities.return_value = {
                "Entities": [
                    {
                        "Type": "NAME",
                        "Score": 0.98,
                        "BeginOffset": 8,
                        "EndOffset": 18,
                    },
                ]
            }
            mock_client_getter.return_value = mock_client

            result = await detector.detect_and_redact(text)

            assert "John Smith" not in result.content
            assert "[PII:NAME]" in result.content

    @pytest.mark.asyncio
    async def test_detect_and_redact_phone(self, detector):
        """Test phone number PII detection."""
        text = "Call me at 555-123-4567 please."

        with patch.object(detector, "_get_client") as mock_client_getter:
            mock_client = MagicMock()
            mock_client.detect_pii_entities.return_value = {
                "Entities": [
                    {
                        "Type": "PHONE",
                        "Score": 0.95,
                        "BeginOffset": 11,
                        "EndOffset": 23,
                    },
                ]
            }
            mock_client_getter.return_value = mock_client

            result = await detector.detect_and_redact(text)

            assert "555-123-4567" not in result.content
            assert "[PII:PHONE]" in result.content

    @pytest.mark.asyncio
    async def test_detect_and_redact_ssn(self, detector):
        """Test SSN PII detection."""
        text = "SSN: 123-45-6789"

        with patch.object(detector, "_get_client") as mock_client_getter:
            mock_client = MagicMock()
            mock_client.detect_pii_entities.return_value = {
                "Entities": [
                    {
                        "Type": "SSN",
                        "Score": 0.99,
                        "BeginOffset": 5,
                        "EndOffset": 16,
                    },
                ]
            }
            mock_client_getter.return_value = mock_client

            result = await detector.detect_and_redact(text)

            assert "123-45-6789" not in result.content
            assert "[PII:SSN]" in result.content

    @pytest.mark.asyncio
    async def test_detect_and_redact_credit_card(self, detector):
        """Test credit card PII detection."""
        text = "Card: 4111-1111-1111-1111"

        with patch.object(detector, "_get_client") as mock_client_getter:
            mock_client = MagicMock()
            mock_client.detect_pii_entities.return_value = {
                "Entities": [
                    {
                        "Type": "CREDIT_DEBIT_NUMBER",
                        "Score": 0.99,
                        "BeginOffset": 6,
                        "EndOffset": 25,
                    },
                ]
            }
            mock_client_getter.return_value = mock_client

            result = await detector.detect_and_redact(text)

            assert "4111-1111-1111-1111" not in result.content
            assert "[PII:CREDIT_CARD]" in result.content

    @pytest.mark.asyncio
    async def test_detect_and_redact_address(self, detector):
        """Test address PII detection."""
        text = "Ship to 123 Main St, New York, NY 10001"

        with patch.object(detector, "_get_client") as mock_client_getter:
            mock_client = MagicMock()
            mock_client.detect_pii_entities.return_value = {
                "Entities": [
                    {
                        "Type": "ADDRESS",
                        "Score": 0.92,
                        "BeginOffset": 8,
                        "EndOffset": 39,
                    },
                ]
            }
            mock_client_getter.return_value = mock_client

            result = await detector.detect_and_redact(text)

            assert "123 Main St" not in result.content
            assert "[PII:ADDRESS]" in result.content

    @pytest.mark.asyncio
    async def test_detect_no_pii(self, detector):
        """Test text with no PII."""
        text = "The weather is nice today."

        with patch.object(detector, "_get_client") as mock_client_getter:
            mock_client = MagicMock()
            mock_client.detect_pii_entities.return_value = {"Entities": []}
            mock_client_getter.return_value = mock_client

            result = await detector.detect_and_redact(text)

            assert result.content == text
            assert result.redactions_count == 0
            assert result.pii_types_found == []

    @pytest.mark.asyncio
    async def test_detect_multiple_pii_types(self, detector):
        """Test detection of multiple PII types in one text."""
        text = "John Doe (john@example.com) lives at 123 Main St"

        with patch.object(detector, "_get_client") as mock_client_getter:
            mock_client = MagicMock()
            mock_client.detect_pii_entities.return_value = {
                "Entities": [
                    {"Type": "NAME", "Score": 0.95, "BeginOffset": 0, "EndOffset": 8},
                    {"Type": "EMAIL", "Score": 0.99, "BeginOffset": 10, "EndOffset": 26},
                    {"Type": "ADDRESS", "Score": 0.90, "BeginOffset": 37, "EndOffset": 48},
                ]
            }
            mock_client_getter.return_value = mock_client

            result = await detector.detect_and_redact(text)

            assert "[PII:NAME]" in result.content
            assert "[PII:EMAIL]" in result.content
            assert "[PII:ADDRESS]" in result.content
            assert result.redactions_count == 3

    @pytest.mark.asyncio
    async def test_confidence_threshold(self, detector):
        """Test that low-confidence PII is not redacted."""
        detector._confidence_threshold = 0.9
        text = "Maybe a name: John"

        with patch.object(detector, "_get_client") as mock_client_getter:
            mock_client = MagicMock()
            mock_client.detect_pii_entities.return_value = {
                "Entities": [
                    {"Type": "NAME", "Score": 0.6, "BeginOffset": 14, "EndOffset": 18},  # Below threshold
                ]
            }
            mock_client_getter.return_value = mock_client

            result = await detector.detect_and_redact(text)

            # Low confidence should not be redacted
            assert "John" in result.content
            assert result.redactions_count == 0

    @pytest.mark.asyncio
    async def test_detect_empty_text(self, detector):
        """Test handling empty text."""
        result = await detector.detect_and_redact("")
        assert result.content == ""
        assert result.redactions_count == 0

    @pytest.mark.asyncio
    async def test_detect_and_redact_dict(self, detector):
        """Test PII detection in nested dictionary."""
        data = {
            "user": {
                "name": "John Smith is my name",  # Longer than 10 chars to pass length check
                "email": "john@example.com is my email",  # Longer than 10 chars
            },
            "message": "Hello world",
        }

        with patch.object(detector, "_get_client") as mock_client_getter:
            mock_client = MagicMock()
            # Set up response for each text field
            mock_client.detect_pii_entities.side_effect = [
                {"Entities": [{"Type": "NAME", "Score": 0.95, "BeginOffset": 0, "EndOffset": 10}]},
                {"Entities": [{"Type": "EMAIL", "Score": 0.99, "BeginOffset": 0, "EndOffset": 16}]},
                {"Entities": []},  # Hello world has no PII
            ]
            mock_client_getter.return_value = mock_client

            result_data, result = await detector.detect_and_redact_dict(data)

            assert "[PII:NAME]" in result_data["user"]["name"]
            assert "[PII:EMAIL]" in result_data["user"]["email"]
            assert "Hello world" in result_data["message"]

    @pytest.mark.asyncio
    async def test_numeric_personal_data_uses_path_context(self, detector):
        data = {
            "content": [
                {
                    "type": "tool_use",
                    "input": {
                        "ssn": {"value": 123456789},
                        "card_number": [4111111111111111],
                        "status_code": 200,
                    },
                }
            ],
            "usage": {"input_tokens": 123456789},
        }

        with patch.object(detector, "detect_and_redact", return_value=PiiDetectionResult(content="tool_use")):
            result_data, result = await detector.detect_and_redact_dict(data)

        tool_input = result_data["content"][0]["input"]
        assert tool_input["ssn"]["value"] == "[REDACTED:NATIONAL_ID]"
        assert tool_input["card_number"] == ["[REDACTED:PAYMENT_CARD]"]
        assert tool_input["status_code"] == 200
        assert result_data["usage"]["input_tokens"] == 123456789
        assert result.redactions_count == 2
        assert set(result.pii_types_found) == {"SSN", "CREDIT_CARD"}

    @pytest.mark.asyncio
    async def test_error_handling(self, detector):
        """Test error handling when Comprehend fails."""
        text = "Some text to analyze"

        with patch.object(detector, "_get_client") as mock_client_getter:
            mock_client = MagicMock()
            mock_client.detect_pii_entities.side_effect = Exception("API Error")
            mock_client_getter.return_value = mock_client

            result = await detector.detect_and_redact(text)

            assert result.content == PII_DETECTION_FAILED_PLACEHOLDER
            assert text not in result.content
            assert result.redactions_count == 1
            assert result.error is not None
            assert result.error == "PII detection error: Exception"

    @pytest.mark.asyncio
    async def test_text_truncation(self, detector):
        """Test that long text is truncated."""
        # Create text longer than MAX_TEXT_SIZE
        long_text = "x" * (detector.MAX_TEXT_SIZE + 1000)

        with patch.object(detector, "_get_client") as mock_client_getter:
            mock_client = MagicMock()
            mock_client.detect_pii_entities.return_value = {"Entities": []}
            mock_client_getter.return_value = mock_client

            await detector.detect_and_redact(long_text)

            # Verify text was truncated before API call
            call_args = mock_client.detect_pii_entities.call_args
            text_sent = call_args[1]["Text"]
            assert len(text_sent) <= detector.MAX_TEXT_SIZE


class TestComprehendCostControls:
    """Cost controls: structural-key skip, result cache, per-org daily budget."""

    @staticmethod
    def _client(detector, entities=None):
        client = MagicMock()
        client.detect_pii_entities.return_value = {"Entities": entities or []}
        detector._client = client
        return client

    @pytest.mark.asyncio
    async def test_structural_keys_are_not_sent_to_comprehend(self):
        detector = ComprehendPiiDetector(region_name="us-east-1")
        client = self._client(detector)
        data = {"model": "claude", "stop_reason": "end_turn", "messages": [{"role": "user", "content": [{"type": "text", "text": "hello there"}]}]}

        out, result = await detector.detect_and_redact_dict(data)

        assert client.detect_pii_entities.call_count == 1
        assert client.detect_pii_entities.call_args.kwargs["Text"] == "hello there"
        assert out == data
        # 11 chars is billed at the 300 char Comprehend minimum
        assert result.billed_chars == 300

    @pytest.mark.asyncio
    async def test_repeated_text_is_served_from_cache_with_redactions_intact(self):
        detector = ComprehendPiiDetector(region_name="us-east-1")
        client = self._client(detector, [{"Type": "EMAIL", "Score": 0.99, "BeginOffset": 6, "EndOffset": 22}])
        text = "Email: a@example.com ok"

        first = await detector.detect_and_redact(text)
        second = await detector.detect_and_redact(text)

        assert client.detect_pii_entities.call_count == 1
        assert second.content == first.content
        assert "[PII:EMAIL]" in second.content
        assert second.redactions_count == first.redactions_count == 1
        assert first.billed_chars == 300
        assert second.billed_chars == 0

    @pytest.mark.asyncio
    async def test_failures_are_not_cached(self):
        detector = ComprehendPiiDetector(region_name="us-east-1")
        client = MagicMock()
        client.detect_pii_entities.side_effect = [RuntimeError("boom"), {"Entities": []}]
        detector._client = client

        failed = await detector.detect_and_redact("some text to scan")
        retried = await detector.detect_and_redact("some text to scan")

        assert failed.content == PII_DETECTION_FAILED_PLACEHOLDER
        assert retried.content == "some text to scan"
        assert client.detect_pii_entities.call_count == 2

    @pytest.mark.asyncio
    async def test_cache_respects_char_bound(self):
        detector = ComprehendPiiDetector(region_name="us-east-1", cache_max_chars=50)
        client = self._client(detector)

        await detector.detect_and_redact("a" * 40)
        await detector.detect_and_redact("b" * 40)  # evicts the first
        await detector.detect_and_redact("a" * 40)

        assert client.detect_pii_entities.call_count == 3

    @pytest.mark.asyncio
    async def test_daily_budget_fails_closed_per_org(self):
        detector = ComprehendPiiDetector(region_name="us-east-1", daily_char_budget_per_org=700)
        client = self._client(detector)

        token = scan_org_id.set("org-a")
        try:
            ok = await detector.detect_and_redact("x" * 400)
            over = await detector.detect_and_redact("y" * 400)  # 400 + 400 > 700
        finally:
            scan_org_id.reset(token)
        token = scan_org_id.set("org-b")
        try:
            other_org = await detector.detect_and_redact("z" * 400)
        finally:
            scan_org_id.reset(token)

        assert ok.error is None
        assert over.content == PII_DETECTION_FAILED_PLACEHOLDER
        assert over.error == "Comprehend daily budget exceeded"
        assert over.billed_chars == 0
        assert other_org.error is None
        assert client.detect_pii_entities.call_count == 2

    @pytest.mark.asyncio
    async def test_budget_resets_on_new_utc_day(self):
        detector = ComprehendPiiDetector(region_name="us-east-1", daily_char_budget_per_org=500)
        self._client(detector)
        token = scan_org_id.set("org-a")
        try:
            with patch.object(detector, "_today", return_value="2026-11-09"):
                assert (await detector.detect_and_redact("a" * 400)).error is None
                assert (await detector.detect_and_redact("b" * 400)).error is not None
            with patch.object(detector, "_today", return_value="2026-11-10"):
                assert (await detector.detect_and_redact("c" * 400)).error is None
        finally:
            scan_org_id.reset(token)

    @pytest.mark.asyncio
    async def test_zero_budget_means_unlimited(self):
        detector = ComprehendPiiDetector(region_name="us-east-1", daily_char_budget_per_org=0)
        self._client(detector)
        for i in range(5):
            assert (await detector.detect_and_redact(f"{i}" * 5000)).error is None

    @pytest.mark.asyncio
    async def test_billed_chars_aggregate_through_nested_data(self):
        detector = ComprehendPiiDetector(region_name="us-east-1")
        self._client(detector)
        data = {"a": "first text", "b": {"c": ["second text", "q" * 1000]}}

        _, result = await detector.detect_and_redact_dict(data)

        assert result.billed_chars == 300 + 300 + 1000
