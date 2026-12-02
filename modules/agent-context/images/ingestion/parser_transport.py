"""Fixed, credential-free Kubernetes parser transfer commands.

Only the staging init container can write source/input. The parser init
container receives those mounts read-only. Export starts after that container
has terminated, so no parser process can change the exported bytes.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import sys
import tarfile
import time

MAX_BYTES = 512 * 1024 * 1024  # Source admission remains unchanged.
MAX_OUTPUT_BYTES = 1024 * 1024 * 1024
CHUNK_BYTES = 1024 * 1024


def receive(root: Path, offset: int, payload: bytes) -> dict:
    if offset < 0 or not payload or len(payload) > CHUNK_BYTES or offset + len(payload) > MAX_BYTES:
        raise ValueError("Invalid source chunk")
    if (root / "ready").exists():
        raise ValueError("Source transfer is already closed")
    fd = os.open(root / "source.tar", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as stream:
        size = os.fstat(stream.fileno()).st_size
        if offset < size:
            stream.seek(offset)
            if stream.read(len(payload)) != payload:
                raise ValueError("Source chunk replay differs")
        elif offset == size:
            stream.seek(offset)
            stream.write(payload)
            stream.flush()
        else:
            raise ValueError("Source chunk is out of order")
    return {"offset": offset + len(payload)}


def unpack(stream, destination: Path, *, budget: int = MAX_BYTES, flat: bool = False):
    total, seen = 0, set()
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if (
                not member.isfile()
                or path.is_absolute()
                or ".." in path.parts
                or str(path) != member.name
                or "\\" in member.name
                or not path.parts
                or len(member.name) > 4096
                or any(ord(c) < 32 for c in member.name)
                or member.name in seen
                or len(seen) >= (256 if flat else 100000)
                or (flat and len(path.parts) != 1)
            ):
                raise ValueError("Invalid parser archive entry")
            seen.add(member.name)
            total += member.size
            if member.size < 0 or total > budget:
                raise ValueError("Parser archive exceeds its byte limit")
            target = destination.joinpath(*path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
            target.chmod(0o444)


def finalize(root: Path, source: Path, inputs: Path, descriptor: dict):
    from parser_manifest import compute_tree_digest

    archive = root / "source.tar"
    if archive.stat().st_size != descriptor["archive_bytes"]:
        raise ValueError("Source archive length differs")
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != descriptor["archive_sha256"]:
            raise ValueError("Source archive digest differs")
        stream.seek(0)
        unpack(stream, source)
    manifest = descriptor["manifest"]
    if compute_tree_digest(str(source)) != manifest["source_digest"]:
        raise ValueError("Source tree digest differs")
    (inputs / "input_manifest.json").write_text(json.dumps(manifest))
    (root / "ready").touch(exist_ok=False)


def export(output: Path, archive: Path, budget: int):
    total = 0
    with (
        archive.open("xb") as raw,
        gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=1, mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w|") as target,
    ):
        for count, entry in enumerate(sorted(output.iterdir())):
            if count >= 256:
                raise ValueError("Too many parser outputs")
            fd = os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Parser output must be a regular file")
                total += info.st_size
                if total > budget:
                    raise ValueError("Parser output exceeds its byte limit")
                member = tarfile.TarInfo(entry.name)
                member.size = info.st_size
                member.mode = 0o400
                target.addfile(member, source)
    with archive.open("rb") as source:
        return {
            "bytes": archive.stat().st_size,
            "sha256": hashlib.file_digest(source, "sha256").hexdigest(),
        }


def main():
    command = sys.argv[1]
    root = Path("/stage")
    if command == "stage":
        while not (root / "ready").exists():
            time.sleep(0.2)
    elif command == "receive":
        offset, size = map(int, sys.argv[2:])
        if not 0 < size <= CHUNK_BYTES:
            raise ValueError("Invalid transfer size")
        data = sys.stdin.buffer.read(size)
        if len(data) != size:
            raise ValueError("Incomplete source transfer")
        print(json.dumps(receive(root, offset, data)))
    elif command == "finalize":
        finalize(root, Path("/source"), Path("/input"), json.loads(os.environ["PARSER_TRANSFER"]))
        print(json.dumps({"staged": True}))
    elif command == "export":
        descriptor = json.loads(os.environ["PARSER_TRANSFER"])
        result = export(
            Path("/output"),
            Path("/export/output.tar"),
            descriptor["manifest"]["resource_limits"]["output_bytes_max"],
        )
        Path("/export/receipt.json").write_text(json.dumps(result))
        while True:
            time.sleep(10)
    elif command == "receipt":
        print(Path("/export/receipt.json").read_text())
    elif command == "read":
        offset = int(sys.argv[2])
        if offset < 0 or offset > MAX_OUTPUT_BYTES + CHUNK_BYTES:
            raise ValueError("Invalid output offset")
        with Path("/export/output.tar").open("rb") as stream:
            stream.seek(offset)
            data = stream.read(CHUNK_BYTES)
        print(json.dumps({"offset": offset, "data": base64.b64encode(data).decode()}))
    else:
        raise ValueError("Unknown parser transport command")


if __name__ == "__main__":
    main()
