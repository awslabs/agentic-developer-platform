"""Large sources must fit both the control transport and vector-service limits."""

import json

import pytest
import requests

import job_client


@pytest.mark.parametrize("count,dense", [(450, True), (501, False)])
def test_vector_upload_preserves_every_record_with_bounded_requests(monkeypatch, count, dense):
    monkeypatch.setattr(job_client, "job", lambda: {"registry_asset_id": "asset", "ingestion_attempt_id": "attempt"})
    records = [
        {"key": f"chunk-{i}", "embedding": [0.12345678901234567 if dense else 0.0] * 1024,
         "metadata": {"chunk_text": "学習" * 250 if dense else "short excerpt"}}
        for i in range(count)
    ]
    if dense:
        assert len(json.dumps({"index_name": "tenant-a", "vectors": records})) > 8 * 1024 * 1024
    writes, operations = [], []

    def gateway(operation, arguments):
        operations.append(operation)
        if operation != "vectors.put":
            return
        wire = requests.Request("POST", "https://gateway.invalid", json={
            "callback_grant": "signed-attempt", "operation": operation, "arguments": arguments,
        }).prepare().body
        received = json.loads(wire)["arguments"]
        assert len(json.dumps(received)) <= 4 * 1024 * 1024
        assert len(wire) < 8 * 1024 * 1024
        assert 1 <= len(received["vectors"]) <= 500
        writes.extend(received["vectors"])

    monkeypatch.setattr(job_client, "call", gateway)
    job_client.VectorWriter().put_vectors("tenant-a", records)
    assert operations[0] == "vectors.prepare"
    assert operations.count("vectors.prepare") == 1
    assert operations.count("vectors.put") > 1
    assert writes == [{**row, "key": "asset:attempt:" + row["key"]} for row in records]


def test_individually_oversized_vector_is_refused(monkeypatch):
    monkeypatch.setattr(job_client, "job", lambda: {"registry_asset_id": "asset", "ingestion_attempt_id": "attempt"})
    operations = []
    monkeypatch.setattr(job_client, "call", lambda operation, args: operations.append(operation))
    with pytest.raises(ValueError, match="One vector exceeds"):
        job_client.VectorWriter().put_vectors("tenant-a", [{
            "key": "asset:attempt:large", "embedding": [0.1] * 1024,
            "metadata": {"chunk_text": "x" * (4 * 1024 * 1024)},
        }])
    assert "vectors.put" not in operations


def test_failed_batch_stops_upload_without_suppressing_error(monkeypatch):
    monkeypatch.setattr(job_client, "job", lambda: {"registry_asset_id": "asset", "ingestion_attempt_id": "attempt"})
    writes = []

    def gateway(operation, arguments):
        if operation == "vectors.put":
            writes.append(arguments)
            raise RuntimeError("Ingestion operation refused (403)")

    monkeypatch.setattr(job_client, "call", gateway)
    records = [{"key": f"asset:attempt:{i}", "embedding": [0.1] * 1024} for i in range(501)]
    with pytest.raises(RuntimeError, match="403"):
        job_client.VectorWriter().put_vectors("tenant-a", records)
    assert len(writes) == 1
