"""Bounded GitHub Actions log extraction; provider URLs and tokens stay in gateway."""

from __future__ import annotations

import io
import re
import zipfile
from urllib.parse import urlsplit

import httpx

from src.agentauth.github_operations import OperationRefusedError

MAX_LOG_TAIL_BYTES = 64 * 1024
MAX_LOG_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_LOG_TEXT_BYTES = 16 * 1024 * 1024
MAX_LOG_FILES = 500

_SECRET_PATTERNS = (
    re.compile(rb"(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{12,}", re.IGNORECASE),
    re.compile(rb"(?:AKIA|ASIA)[A-Z0-9]{16}"),
    re.compile(rb"\bBearer\s+[^\s'\"]+", re.IGNORECASE),
    re.compile(rb"\b(?:token|password|secret|api[_-]?key)\s*[:=]\s*[^\s,;]+", re.IGNORECASE),
)


def redact_text(value: str, *, max_bytes: int = 256) -> str:
    text = value.encode("utf-8")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(b"[REDACTED]", text)
    return text[:max_bytes].decode("utf-8", errors="ignore")


def redact_log_tail(archive: bytes) -> tuple[str, bool]:
    if len(archive) > MAX_LOG_ARCHIVE_BYTES:
        raise OperationRefusedError("log archive exceeds bound")
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as contents:
            files = [entry for entry in contents.infolist() if not entry.is_dir()]
            if not files or len(files) > MAX_LOG_FILES or sum(entry.file_size for entry in files) > MAX_LOG_TEXT_BYTES:
                raise OperationRefusedError("log archive exceeds bound")
            parts = []
            for entry in files:
                if entry.file_size > MAX_LOG_TEXT_BYTES or entry.flag_bits & 0x1:
                    raise OperationRefusedError("log archive is unavailable")
                with contents.open(entry) as source:
                    part = source.read(entry.file_size + 1)
                if len(part) != entry.file_size:
                    raise OperationRefusedError("log archive is invalid")
                parts.append(part)
            text = b"\n".join(parts)
    except (zipfile.BadZipFile, RuntimeError, ValueError, OSError):
        raise OperationRefusedError("log archive is invalid") from None
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(b"[REDACTED]", text)
    truncated = len(text) > MAX_LOG_TAIL_BYTES
    encoded = text[-MAX_LOG_TAIL_BYTES:].decode("utf-8", errors="replace").encode("utf-8")
    return encoded[-MAX_LOG_TAIL_BYTES:].decode("utf-8", errors="ignore"), truncated


def _approved_archive_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and not parsed.username
        and not parsed.password
        and not parsed.fragment
        and port in (None, 443)
        # GitHub serves run-log archives from rotating hosts under
        # actions.githubusercontent.com (pipelines.*, results-receiver.*) or Azure
        # blob storage; pinning one hostname refused every log read in October 2026.
        and (host.endswith(".blob.core.windows.net") or host == "actions.githubusercontent.com" or host.endswith(".actions.githubusercontent.com"))
    )


async def fetch_log_tail(provider, binding, *, run_id: int, token: str, reauthorize):
    response = await provider.request(
        binding,
        "GET",
        f"/repos/{binding.repo}/actions/runs/{run_id}/logs",
        token=token,
        max_bytes=MAX_LOG_ARCHIVE_BYTES,
        allow_download_redirect=True,
    )
    if response.status_code == 200:
        archive = response.content
    elif response.status_code in {301, 302, 303, 307, 308}:
        location = response.headers.get("location", "")
        if not _approved_archive_url(location):
            raise OperationRefusedError("log archive location is unavailable")
        await reauthorize()
        archive_bytes = bytearray()
        async with httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False) as client:
            async with client.stream("GET", location) as redirected:
                if redirected.status_code != 200:
                    raise OperationRefusedError("log archive is unavailable")
                async for chunk in redirected.aiter_bytes():
                    if len(archive_bytes) + len(chunk) > MAX_LOG_ARCHIVE_BYTES:
                        raise OperationRefusedError("log archive exceeds bound")
                    archive_bytes.extend(chunk)
        archive = bytes(archive_bytes)
    else:
        raise OperationRefusedError("log archive is unavailable")
    return redact_log_tail(archive)
