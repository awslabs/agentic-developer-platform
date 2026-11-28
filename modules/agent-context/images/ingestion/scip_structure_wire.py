"""Omit rendered documentation from source-only structural SCIP transfers.

Graph identities, positions, roles, relationships and unknown fields stay intact.
Product documentation is produced separately from immutable source evidence.
"""

import mmap
import os
from pathlib import Path

from scip_indexer import _scip_fields

MAX_INPUT_BYTES = 1024 * 1024 * 1024


def _varint(value):
    encoded = bytearray()
    while value > 127:
        encoded.append((value & 127) | 128)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def _message(number, raw, payload):
    if raw[0] & 7 != 2:
        raise ValueError("Invalid structural SCIP message")
    return _varint(number << 3 | 2) + _varint(len(payload)) + payload


def _without_documentation(data, omitted):
    return b"".join(raw for number, raw, _ in _scip_fields(data) if number != omitted)


def _document(data):
    fields = []
    for number, raw, value in _scip_fields(data):
        if number in (2, 3):
            # Occurrence.override_documentation=4; SymbolInformation.documentation=3.
            raw = _message(number, raw, _without_documentation(value, 4 if number == 2 else 3))
        fields.append(raw)
    return b"".join(fields)


def compact_structure_scip(source, destination, *, limit):
    source, destination = Path(source), Path(destination)
    if not 0 < source.stat().st_size <= MAX_INPUT_BYTES:
        raise ValueError("SCIP input exceeds structural projection bounds")
    temporary = destination.with_name(destination.name + ".compacting")
    try:
        with (
            source.open("rb") as stream,
            mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data,
            temporary.open("wb") as output,
        ):
            for number, raw, value in _scip_fields(data):
                if number == 2:
                    raw = _message(number, raw, _document(value))
                elif number == 3:
                    raw = _message(number, raw, _without_documentation(value, 3))
                if output.tell() + len(raw) > limit:
                    raise ValueError("Structural SCIP output exceeds transfer bounds")
                output.write(raw)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


class StructuralSCIPReader:
    """Re-iterable, one-document-at-a-time view of a bounded parser result.

    Each pass owns its file mapping. Only the current document is decoded, so
    cross-file definition resolution does not require retaining all occurrences.
    The caller keeps the immutable parser-output directory alive for every pass.
    """

    def __init__(self, path):
        self.path = Path(path)

    def _documents(self):
        with self.path.open("rb") as stream:
            if not 0 < os.fstat(stream.fileno()).st_size <= MAX_INPUT_BYTES:
                raise ValueError("SCIP input exceeds structural reader bounds")
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
                for number, raw, value in _scip_fields(data):
                    if number == 2:
                        if raw[0] & 7 != 2:
                            raise ValueError("Invalid structural SCIP document")
                        yield value

    @property
    def source_paths(self):
        for data in self._documents():
            path = ""
            for number, raw, value in _scip_fields(data):
                if number == 1:
                    if raw[0] & 7 != 2:
                        raise ValueError("Invalid structural SCIP path")
                    path = value.decode("utf-8")
            yield path

    @property
    def documents(self):
        from scip_proto.scip_pb2 import _decode_document

        for data in self._documents():
            # Validate document framing before the lightweight protobuf decoder.
            for _ in _scip_fields(data):
                pass
            yield _decode_document(data)
