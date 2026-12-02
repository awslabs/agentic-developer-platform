"""Read immutable ECR image blobs and inspect their source-bound OCI layout."""

import hashlib
import http.client
import json
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import publish

MAX_CONFIG = 1024 * 1024
MAX_LAYER = 256 * 1024 * 1024
MAX_IMAGE = 350 * 1024 * 1024


def _download(url, destination, size, region):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if (
            parsed.scheme != "https"
            or not isinstance(host, str)
            or not host.endswith(f".s3.{region}.amazonaws.com")
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
            or not parsed.path.startswith("/")
            or not parsed.query
            or parsed.fragment
        ):
            raise ValueError("untrusted registry layer URL")
        with closing(http.client.HTTPSConnection(host, timeout=30)) as connection:
            connection.request("GET", parsed.path + "?" + parsed.query)
            response = connection.getresponse()
            length = response.getheader("Content-Length")
            if response.status != 200 or (length is not None and int(length) != size):
                raise ValueError("registry layer readback differs from descriptor")
            remaining = size
            with destination.open("xb") as output:
                while remaining:
                    content = response.read(min(remaining, 1024 * 1024))
                    if not content:
                        raise ValueError("registry layer readback is incomplete")
                    output.write(content)
                    remaining -= len(content)
                if response.read(1):
                    raise ValueError("registry layer readback exceeds descriptor")
    except (OSError, http.client.HTTPException, ValueError, TypeError):
        raise ValueError(
            "registry layer readback is unavailable or untrusted"
        ) from None


def inspect(
    raw,
    manifest,
    receipt,
    revision,
    label,
    region,
    component,
    broker=publish.broker,
    download=_download,
):
    """Inspect pulled blobs, not the publisher's local OCI build directory."""
    descriptors = [manifest["config"], *manifest["layers"]]
    if (
        type(descriptors[0].get("size")) is not int
        or not 0 < descriptors[0]["size"] <= MAX_CONFIG
        or any(
            type(item.get("size")) is not int or not 0 < item["size"] <= MAX_LAYER
            for item in descriptors[1:]
        )
        or sum(item["size"] for item in descriptors) > MAX_IMAGE
    ):
        raise ValueError("registry image blobs exceed bounded OCI inspection")
    with tempfile.TemporaryDirectory(prefix="devlake-registry-inspect-") as temporary:
        layout = Path(temporary)
        blobs = layout / "blobs" / "sha256"
        blobs.mkdir(parents=True)
        manifest_bytes = raw.encode()
        (blobs / receipt["image_digest"][7:]).write_bytes(manifest_bytes)
        (layout / "index.json").write_text(
            json.dumps(
                {
                    "manifests": [
                        {"digest": receipt["image_digest"], "size": len(manifest_bytes)}
                    ],
                }
            )
        )
        for descriptor in descriptors:
            digest = descriptor["digest"]
            repository = "devlake-poc/" + component
            try:
                response = json.loads(
                    broker(
                        label,
                        "aws",
                        "ecr",
                        "get-download-url-for-layer",
                        "--region",
                        region,
                        "--repository-name",
                        repository,
                        "--layer-digest",
                        digest,
                        "--output",
                        "json",
                    )
                )
            except (ValueError, TypeError):
                raise ValueError("registry image blob source is unavailable") from None
            if (
                not isinstance(response, dict)
                or response.get("layerDigest") != digest
                or not isinstance(response.get("downloadUrl"), str)
            ):
                raise ValueError("registry image blob source differs from manifest")
            destination = blobs / digest[7:]
            download(response["downloadUrl"], destination, descriptor["size"], region)
            if destination.stat().st_size != descriptor["size"]:
                raise ValueError("registry image blob size differs from manifest")
            with destination.open("rb") as blob:
                if hashlib.file_digest(blob, "sha256").hexdigest() != digest[7:]:
                    raise ValueError("registry image blob digest differs from manifest")
        if (
            publish.inspect(layout, receipt["image_digest"], revision, component)
            != receipt["schema_sha256"]
        ):
            raise ValueError("registry OCI image differs from pinned source and schema")
    return {
        "scope": "independent-ecr-oci-content-inspection",
        "image_digest": receipt["image_digest"],
        "schema_sha256": receipt["schema_sha256"],
    }
