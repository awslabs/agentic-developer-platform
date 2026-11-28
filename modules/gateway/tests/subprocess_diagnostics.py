"""Bounded, credential-redacted output from failed offline test children."""

import re


def report_child_failure(label, stdout, stderr, *, secrets=()):
    def decode(value):
        return value.decode(errors="replace") if isinstance(value, bytes) else value or ""

    output = decode(stdout) + "\n" + decode(stderr)
    # Redact before truncation so a boundary cannot expose part of a credential.
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            output = output.replace(secret, "[redacted]")
    output = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "[redacted JWT]", output)
    output = re.sub(r"(?i)\bBearer\s+[^\s\"'<>]+", "Bearer [redacted]", output)
    output = re.sub(r"postgres(?:ql)?(?:\+[a-z0-9_]+)?://[^\s\"'<>]+", "[redacted database URL]", output)
    print(f"{label}: last 16384 characters of child output\n{output[-16384:]}")
