"""Offline parser Jobs accessed only through the current Product callback grant."""

import base64
import gzip
import hashlib
import os
import stat
import tarfile
import tempfile
import time

import requests

from isolated_runner import ParserBackend
from job_client import IngestionControlUnavailable
from parser_transport import CHUNK_BYTES, MAX_BYTES, MAX_OUTPUT_BYTES, unpack


class ProductParserBackend(ParserBackend):
    container_paths = True
    source_only = True

    def __init__(self, *, timeout, call=None):
        import job_client

        self.call = call or job_client.call
        self.timeout = timeout
        self.started = False

    def is_available(self):
        return self.call("parser.available", {}).get("available") is True

    def run(self, input_manifest, source_dir, output_dir, *, prepared_deps=None):
        deadline = time.monotonic() + self.timeout

        def call(name, arguments):
            # A new HTTP request can reach a healthy Gateway replica after a
            # failed Kubernetes connection. Only reads and identical chunks
            # are replayable; the Gateway revalidates the original Job UID and
            # receive verifies bytes already present at the original offset.
            attempts = 3 if name in {"status", "stage", "receipt", "read"} else 1
            for attempt in range(attempts):
                if time.monotonic() >= deadline:
                    raise TimeoutError("Product parser compute budget exhausted")
                try:
                    return self.call("parser." + name, arguments)
                except (IngestionControlUnavailable, requests.ConnectionError, requests.Timeout):
                    if attempt + 1 == attempts:
                        raise
                    time.sleep(min(attempt + 1, max(0, deadline - time.monotonic())))

        with tempfile.TemporaryFile() as source_archive:
            total = 0
            with (
                gzip.GzipFile(filename="", fileobj=source_archive, mode="wb", compresslevel=1, mtime=0) as compressed,
                tarfile.open(fileobj=compressed, mode="w|") as archive,
            ):
                for root, dirs, files in os.walk(source_dir):
                    dirs.sort()
                    for filename in sorted(files):
                        path = os.path.join(root, filename)
                        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                        with os.fdopen(fd, "rb") as stream:
                            info = os.fstat(stream.fileno())
                            if not stat.S_ISREG(info.st_mode):
                                raise ValueError("Parser source must contain regular files")
                            total += info.st_size
                            if total > MAX_BYTES:
                                raise ValueError("Parser source exceeds byte limit")
                            member = tarfile.TarInfo(os.path.relpath(path, source_dir))
                            member.size, member.mode = info.st_size, 0o444
                            archive.addfile(member, stream)
            size = source_archive.tell()
            if size > MAX_BYTES:
                raise ValueError("Parser source archive exceeds byte limit")
            source_archive.seek(0)
            source_hash = hashlib.file_digest(source_archive, "sha256").hexdigest()
            self.started = True  # Cleanup also covers an uncertain response.
            result = call(
                "start",
                {
                    "archive_bytes": size,
                    "archive_sha256": source_hash,
                    "source_digest": input_manifest.source_digest,
                    "languages": input_manifest.allowed_languages,
                    "deadline_seconds": min(
                        self.timeout, input_manifest.resource_limits.deadline_seconds
                    ),
                },
            )
            manifest = result["manifest"]
            if (
                manifest["asset_id"] != input_manifest.asset_id
                or manifest["attempt_id"] != input_manifest.attempt_id
                or manifest["source_digest"] != input_manifest.source_digest
                or manifest["invocation_id"] != input_manifest.invocation_id
            ):
                raise ValueError("Server parser invocation differs")
            while True:
                status = call("status", {})["status"]
                if status == "staging":
                    break
                if status != "pending":
                    raise ValueError("Parser source cannot be replayed after staging")
                time.sleep(1)
            source_archive.seek(0)
            offset = 0
            while chunk := source_archive.read(CHUNK_BYTES):
                result = call("stage", {"offset": offset, "data": base64.b64encode(chunk).decode()})
                offset += len(chunk)
                if result != {"offset": offset}:
                    raise ValueError("Parser source transfer offset differs")
            try:
                call("finalize", {})
            except RuntimeError:
                # Stage exit can close the exec stream before its response.
                # Observe the same Job; never repeat extraction or launch.
                if call("status", {})["status"] not in {"parsing", "complete"}:
                    raise
        while True:
            status = call("status", {})["status"]
            if status == "complete":
                break
            if status == "failed":
                return 1
            time.sleep(1)
        receipt = call("receipt", {})
        if (
            type(receipt.get("bytes")) is not int
            or not 0 < receipt["bytes"] <= min(MAX_OUTPUT_BYTES, input_manifest.resource_limits.output_bytes_max) + CHUNK_BYTES
        ):
            raise ValueError("Parser result length exceeds limit")
        with tempfile.TemporaryFile() as output_archive:
            while output_archive.tell() < receipt["bytes"]:
                offset = output_archive.tell()
                result = call("read", {"offset": offset})
                chunk = base64.b64decode(result["data"], validate=True)
                if (
                    result["offset"] != offset
                    or not chunk
                    or len(chunk) > CHUNK_BYTES
                    or offset + len(chunk) > receipt["bytes"]
                ):
                    raise ValueError("Invalid parser result chunk")
                output_archive.write(chunk)
            output_archive.seek(0)
            if hashlib.file_digest(output_archive, "sha256").hexdigest() != receipt["sha256"]:
                raise ValueError("Parser result digest differs")
            output_archive.seek(0)
            from pathlib import Path

            unpack(
                output_archive,
                Path(output_dir),
                flat=True,
                budget=input_manifest.resource_limits.output_bytes_max,
            )
        return 0

    def cleanup(self):
        if self.started:
            # Foreground Job deletion also waits for Pod finalizers. Observed
            # cleanup can exceed 30 seconds even with a five-second Pod grace.
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                result = self.call("parser.cancel", {})
                if result.get("status") == "deleted":
                    self.started = False
                    return
                time.sleep(1)
            raise RuntimeError("Parser cleanup is not yet verified")
