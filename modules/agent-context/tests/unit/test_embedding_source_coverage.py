"""Repository-wide embedding coverage under a fixed provider-work allowance."""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parents[2] / "images" / "ingestion"))
import code_embedder


def test_large_early_document_tree_cannot_hide_runtime_source(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    for index in range(520):
        (docs / f"design-{index}.md").write_text("Legacy design\n" * 300)
    implementation = tmp_path / "modules" / "runtime" / "ingestion.py"
    implementation.parent.mkdir(parents=True)
    implementation.write_text('def publish_guide():\n    return "current source"\n')
    chunks, coverage = code_embedder.registered_source_chunks(str(tmp_path), max_chunks=600)
    assert implementation in {path for path, _, _ in chunks}
    assert coverage["files"] == 521
    assert len(chunks) == 600
    assert coverage["excerpted_files"] == 520
    assert coverage["omitted_files"] == 0


def test_extra_vectors_cover_both_ends_and_keep_original_chunk_indices(tmp_path):
    path = tmp_path / "runtime.py"
    path.write_text("".join(f"{index:04d} " + "x" * 195 + "\n" for index in range(100)))
    all_chunks = code_embedder.chunk_file_text(
        path.read_text(), code_embedder._REGISTERED_CHUNK_CHARS
    )
    chunks, coverage = code_embedder.registered_source_chunks(str(tmp_path), max_chunks=3)
    assert [index for _, index, _ in chunks] == [0, (len(all_chunks) - 1) // 2, len(all_chunks) - 1]
    assert all(text == all_chunks[index] for _, index, text in chunks)
    assert coverage["excerpted_files"] == 1


def test_coverage_excludes_symlinks_and_reports_unreadable_inputs(tmp_path):
    external = tmp_path.parent / "external.py"
    external.write_text("private = 1\n")
    (tmp_path / "alias.py").symlink_to(external)
    (tmp_path / "dirlink").symlink_to(tmp_path.parent, target_is_directory=True)
    (tmp_path / "binary.py").write_bytes(b"\0not text")
    (tmp_path / "large.py").write_bytes(b"x" * (4 * 1024 * 1024 + 1))
    (tmp_path / "app.py").write_text('print("hello")\n')
    chunks, coverage = code_embedder.registered_source_chunks(str(tmp_path))
    assert [path.name for path, _, _ in chunks] == ["app.py"]
    assert coverage["omitted_files"] == 2
    assert coverage["excerpted_files"] == 0


def test_small_repository_preserves_complete_chunk_content(tmp_path):
    for name in ("app.py", "rules.py"):
        (tmp_path / name).write_text("example = 1\n" * 100)
    chunks, coverage = code_embedder.registered_source_chunks(str(tmp_path))
    for path in tmp_path.iterdir():
        selected = [text for p, _, text in chunks if p == path]
        assert selected == code_embedder.chunk_file_text(
            path.read_text(), code_embedder._REGISTERED_CHUNK_CHARS
        )
    assert coverage["excerpted_files"] == coverage["omitted_files"] == 0


def test_discovery_is_independent_of_filesystem_enumeration_order(tmp_path):
    for directory in ("a", "z"):
        (tmp_path / directory).mkdir()
        for name in ("a.py", "z.py"):
            (tmp_path / directory / name).write_text("x=1")
    expected = code_embedder.discover_source_files(str(tmp_path), max_files=3)
    walk = code_embedder.os.walk

    def reversed_walk(*args, **kwargs):
        for root, dirs, files in walk(*args, **kwargs):
            dirs.reverse()
            yield root, dirs, list(reversed(files))

    with patch.object(code_embedder.os, "walk", reversed_walk):
        assert code_embedder.discover_source_files(str(tmp_path), max_files=3) == expected
    assert {p.parent.name for p in expected} == {"a", "z"}


def test_provider_concurrency_spans_small_files_without_losing_metadata(tmp_path, monkeypatch):
    for index in range(40):
        (tmp_path / f"app-{index}.py").write_text(f"value = {index}\n")
    client = code_embedder.LiteLLMEmbeddingClient("https://model.invalid", "embedding")
    batches = []

    def embed_many(texts):
        batches.append(list(texts))
        return [[float(text.split("=")[1])] for text in texts]

    monkeypatch.setattr(client, "embed_many", embed_many)
    writer = MagicMock()
    writer.count_repo_vectors.return_value = 1
    result = code_embedder.embed_code_repo(
        str(tmp_path),
        "fixture/repo",
        bucket_name="vectors",
        embedding_client=client,
        vector_writer=writer,
    )
    assert result["status"] == "complete"
    assert len(batches) == 1 and len(batches[0]) == 40
    vectors = writer.put_vectors.call_args.args[1]
    assert all(
        v["embedding"] == [float(v["metadata"]["chunk_text"].split("=")[1])] for v in vectors
    )


def test_transport_failure_retries_identical_input_within_original_budget(monkeypatch):
    client = code_embedder.LiteLLMEmbeddingClient("https://model.invalid", "embedding", timeout=120)
    response = MagicMock()
    response.json.return_value = {"data": [{"embedding": [0.5]}]}
    post = MagicMock(side_effect=[code_embedder.requests.ReadTimeout(), response])
    monkeypatch.setattr(code_embedder.requests, "post", post)
    assert client.embed("exact source") == [0.5]
    assert post.call_count == 2
    first, second = post.call_args_list
    assert first == second
    assert sum(first.kwargs["timeout"]) <= 40
    assert first.kwargs["json"]["input"] == "exact source"


def test_http_refusal_is_never_retried(monkeypatch):
    import pytest

    client = code_embedder.LiteLLMEmbeddingClient("https://model.invalid", "embedding")
    response = MagicMock()
    response.raise_for_status.side_effect = code_embedder.requests.HTTPError("refused")
    post = MagicMock(return_value=response)
    monkeypatch.setattr(code_embedder.requests, "post", post)
    with pytest.raises(code_embedder.requests.HTTPError):
        client.embed("source")
    assert post.call_count == 1


def test_transport_retries_are_bounded_across_the_repository(monkeypatch):
    import pytest

    client = code_embedder.LiteLLMEmbeddingClient("https://model.invalid", "embedding")
    post = MagicMock(side_effect=code_embedder.requests.ConnectionError())
    monkeypatch.setattr(code_embedder.requests, "post", post)
    for _ in range(6):
        with pytest.raises(code_embedder.requests.ConnectionError):
            client.embed("source")
    assert post.call_count == 6 + 8


def test_expired_transport_deadline_does_not_start_another_attempt(monkeypatch):
    import pytest

    client = code_embedder.LiteLLMEmbeddingClient("https://model.invalid", "embedding", timeout=120)
    now = [0]
    monkeypatch.setattr(code_embedder.time, "monotonic", lambda: now[0])

    def fail(*args, **kwargs):
        now[0] = 121
        raise code_embedder.requests.ReadTimeout()

    post = MagicMock(side_effect=fail)
    monkeypatch.setattr(code_embedder.requests, "post", post)
    with pytest.raises(code_embedder.requests.ReadTimeout):
        client.embed("source")
    assert post.call_count == 1
