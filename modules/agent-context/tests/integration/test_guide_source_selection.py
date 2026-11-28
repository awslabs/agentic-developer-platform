"""Representative guide inputs and citation boundaries, independent of model prose."""

import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "images" / "ingestion"))


def test_large_module_cannot_hide_nested_runtime_in_other_module(tmp_path):
    from guide_sources import discover

    large = tmp_path / "modules" / "aaa"
    large.mkdir(parents=True)
    for n in range(2500):
        (large / f"file{n}.py").write_text("def helper(): return 1\n")
    important = tmp_path / "modules" / "zzz" / "src" / "knowledge" / "router.py"
    important.parent.mkdir(parents=True)
    important.write_text("def retrieve(): return result\n")
    inventory, total = discover(str(tmp_path))
    assert total == 2501 and len(inventory) == 2501
    assert important.relative_to(tmp_path).as_posix() in inventory[:4]


def test_large_file_excerpts_retain_actual_line_numbers(tmp_path):
    from guide_sources import SOURCE_BYTES, read_files

    lines = [f"value_{n} = {n}\n" for n in range(30000)]
    (tmp_path / "app.py").write_text("".join(lines))
    sources = read_files(str(tmp_path), ["app.py"])
    assert len(sources) > 1
    assert sum(len(s["content"].encode()) for s in sources) <= SOURCE_BYTES
    assert any(s["first_line"] > 20000 for s in sources)
    for source in sources:
        offset = source["first_line"] - 1
        assert source["content"] == "".join(lines[offset:offset + len(source["content"].splitlines())])


@pytest.mark.parametrize("paths", [["../private.py"], ["not-in-inventory.py"]])
def test_planner_cannot_expand_snapshot_authority(tmp_path, paths):
    from guide_sources import plan_topics

    with pytest.raises(RuntimeError, match="unavailable source"):
        plan_topics(str(tmp_path), ["service.py"], True,
                    lambda *_args: json.dumps({"topics": [{"title": "Service", "paths": paths}]}))


def test_planner_corrects_one_invalid_selection_without_expanding_authority(tmp_path):
    from guide_sources import plan_topics

    calls = []

    def request(_prompt, content, _tokens):
        calls.append(json.loads(content))
        paths = ["invented.py"] if len(calls) == 1 else ["runtime.py"]
        return json.dumps({"topics": [{"title": "Runtime", "paths": paths}]})

    assert plan_topics(str(tmp_path), ["runtime.py"], True, request) == [
        {"title": "Runtime", "paths": ["runtime.py"]}
    ]
    assert len(calls) == 2
    assert calls[1]["files"] == ["runtime.py"]
    assert "unavailable source" in calls[1]["correction_required"]


def test_planner_refuses_repeated_over_selection(tmp_path):
    from guide_sources import plan_topics

    paths = [f"file{n}.py" for n in range(5)]
    request = Mock(return_value=json.dumps({"topics": [{"title": "Runtime", "paths": paths}]}))
    with pytest.raises(RuntimeError, match="4 files per topic"):
        plan_topics(str(tmp_path), paths, True, request)
    assert request.call_count == 2


def test_model_citation_shorthand_resolves_only_unique_supplied_paths():
    from guide_adapters import normalize_citations

    paths = ["docs/design.md", "service/routes.py", "api/routes.py"]
    text = "Design [design.md#L2-L4]. Call [source](routes.py#L1). [missing.py#L5]."
    assert normalize_citations(text, paths) == (
        "Design [source](docs/design.md#L2-L4). Call [source](routes.py#L1). [source](missing.py#L5)."
    )
    # Ambiguous/unavailable names stay unresolved for the range validator to reject.
    assert normalize_citations("[source](../design.md#L2)", paths) == "[source](../design.md#L2)"


def test_literal_citation_examples_are_not_evidence():
    from guide_adapters import citations_in, normalize_citations

    markdown = (
        "Use `[source](path#L1-L4)` or ``[file.py#L2]``.\n"
        "```markdown\n[source](example.py#L99)\n````\n"
        "~~~\n[source](another.py#L10)\n~~~\n"
        "Actual behavior [runtime.py#L1-L2]."
    )
    normalized = normalize_citations(markdown, ["src/runtime.py"])
    assert "`[source](path#L1-L4)`" in normalized
    assert "``[file.py#L2]``" in normalized
    assert [match.group(1) for match in citations_in(normalized)] == ["src/runtime.py"]


def test_generation_corrects_an_unseen_range_using_the_same_frozen_source(tmp_path, monkeypatch):
    import requests
    from capability_plan import hash_source
    from guide_adapters import generate_snapshot_guide

    (tmp_path / "runtime.py").write_text("def read():\n    return stored_result\n")
    calls = []

    def model(_url, **kwargs):
        calls.append(json.loads(kwargs["json"]["messages"][1]["content"]))
        end = 20 if len(calls) == 1 else 2
        body = f"## Reading\nReturns stored data. [source](runtime.py#L1-L{end})"
        return Mock(status_code=200, json=lambda: {"choices": [{"finish_reason": "stop", "message": {"content": body}}]})

    monkeypatch.setattr(requests, "post", model)
    guide = generate_snapshot_guide(snapshot=str(tmp_path), source_revision="a", source_hash=hash_source(str(tmp_path)),
                                    budget_seconds=30, base_url="http://model.invalid", model="wiki-model")
    assert "#L1-L2)" in guide.markdown and "#L1-L20)" not in guide.markdown
    assert len(calls) == 2
    assert calls[0]["files"] == calls[1]["files"]
    assert calls[1]["citation_ranges"] == {"runtime.py": [[1, 2]]}
    assert "runtime.py#L1-L20" in calls[1]["correction_required"]


@pytest.mark.parametrize("outside_topic", [False, True])
def test_generation_reads_planned_runtime_and_rejects_unsupplied_citation(tmp_path, monkeypatch, outside_topic):
    import requests
    from capability_plan import hash_source
    from guide_adapters import generate_snapshot_guide

    for n in range(33):
        (tmp_path / f"helper{n}.py").write_text("def helper(): return 1\n")
    (tmp_path / "runtime.py").write_text("def retrieve():\n    return stored_result\n")
    calls = []

    def model(_url, **kwargs):
        content = json.loads(kwargs["json"]["messages"][1]["content"])
        calls.append(content)
        if len(calls) == 1:
            assert "runtime.py" in content["files"]
            body = json.dumps({"topics": [{"title": "Retrieval", "paths": ["runtime.py"]}]})
        else:
            assert content["files"] == [{"path": "runtime.py", "content": "1: def retrieve():\n2:     return stored_result"}]
            path = "helper0.py" if outside_topic else "runtime.py"
            body = f"## Retrieval\nReturns the stored result. [source]({path}#L1-L2)"
        return Mock(status_code=200, json=lambda: {"choices": [{"finish_reason": "stop", "message": {"content": body}}]})

    monkeypatch.setattr(requests, "post", model)
    args = dict(snapshot=str(tmp_path), source_revision="revision-a", source_hash=hash_source(str(tmp_path)),
                budget_seconds=30, base_url="http://model.invalid", model="wiki-model")
    if outside_topic:
        with pytest.raises(RuntimeError, match="outside its supplied topic"):
            generate_snapshot_guide(**args)
    else:
        guide = generate_snapshot_guide(**args)
        assert "Returns the stored result" in guide.markdown
        assert guide.omitted_files == 33
    assert len(calls) == (3 if outside_topic else 2)


def test_discovery_includes_tests_without_admitting_dependencies_or_fixture_trees(tmp_path):
    from guide_sources import discover

    paths = ["src/runtime.py", "tests/test_runtime.py", "src/__tests__/runtime.test.ts", "tests/fixtures/generated.py", "node_modules/lib/index.js"]
    for path in paths:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("source = 1\n")
    inventory, total = discover(str(tmp_path))
    assert set(inventory) == set(paths[:3])
    assert total == 5


def test_plan_corrects_missing_test_evidence_within_original_file_budget(tmp_path):
    from guide_sources import plan_topics

    inventory = ["src/runtime.py", "tests/test_runtime.py"]
    calls = []

    def request(prompt, content, tokens):
        calls.append(json.loads(content))
        paths = inventory[:1] if len(calls) == 1 else inventory
        return json.dumps({"topics": [{"title": "Runtime and verification", "paths": paths}]})

    assert plan_topics(str(tmp_path), inventory, True, request)[0]["paths"] == inventory
    assert len(calls) == 2 and "test evidence" in calls[1]["correction_required"]
    assert calls[1]["files"] == inventory


def test_large_test_inventory_cannot_displace_runtime_sources(tmp_path):
    from guide_sources import discover

    tests = tmp_path / "tests"
    tests.mkdir()
    for index in range(10001):
        (tests / f"test_{index}.py").write_text("assert True\n")
    runtime = tmp_path / "modules" / "service" / "src" / "runtime.py"
    runtime.parent.mkdir(parents=True)
    runtime.write_text("def retrieve(): return result\n")
    inventory, total = discover(str(tmp_path))
    assert total == 10002 and len(inventory) == 10000
    assert inventory[0] == "modules/service/src/runtime.py"
    assert any(path.startswith("tests/") for path in inventory)


def test_long_workflow_keeps_product_paragraph_separately_cited(tmp_path):
    from guide_adapters import build_sections

    (tmp_path / "runtime.py").write_text("".join(f"step{n} = {n}\n" for n in range(20)))
    product = "Product path: clone, embeddings, then documentation. " + " ".join(f"[source](runtime.py#L{n})" for n in range(1, 7))
    legacy = "Legacy path: separate global storage. " + " ".join(f"[source](runtime.py#L{n})" for n in range(7, 14))
    result = build_sections(str(tmp_path), "## Ingestion\n" + product + "\n\n" + legacy,
                            source_id="asset", source_revision="revision", producer_version="markdown-v1", configuration_revision=1)
    assert [s["body"] for s in result["sections"]] == [product, legacy]
    assert [len(s["citations"]) for s in result["sections"]] == [6, 7]
    assert result["coverage"]["omitted_uncited_sections"] == 0
    assert result["sections"][0]["citations"][-1]["end"] <= result["sections"][1]["citations"][0]["start"]


def test_passage_boundaries_preserve_code_fences_and_uncited_context():
    from guide_adapters import _guide_passages

    code = "```python\nfirst()\n\nsecond()\n```"
    prose = "Context for the workflow.\n\n" + code + "\n\nObserved call [source](runtime.py#L1).\n\n" + "Trailing context."
    assert _guide_passages(prose) == [prose]


def test_passage_keeps_cited_introduction_with_its_following_steps():
    from guide_adapters import _guide_passages

    introduction = "Generation [source](runtime.py#L1). Steps:"
    steps = "\n".join(f"{n}. Step [source](runtime.py#L{n + 1})." for n in range(1, 7))
    assert _guide_passages(introduction + "\n\n" + steps) == [introduction + "\n\n" + steps]


@pytest.mark.parametrize("second_finish", ["stop", "length"])
def test_generation_retries_truncated_output_once_without_publishing_it(tmp_path, monkeypatch, second_finish):
    import requests
    from capability_plan import hash_source
    from guide_adapters import generate_snapshot_guide

    (tmp_path / "app.py").write_text("def main(): pass\n")
    calls = []
    def post(_url, **kwargs):
        calls.append(kwargs)
        finish = "length" if len(calls) == 1 else second_finish
        body = "TRUNCATED draft" if finish == "length" else "## Entry\nRun main. [source](app.py#L1)"
        return Mock(status_code=200, json=lambda: {"choices": [{"finish_reason": finish, "message": {"content": body}}]})
    monkeypatch.setattr(requests, "post", post)
    kwargs = dict(snapshot=str(tmp_path), source_revision="r", source_hash=hash_source(str(tmp_path)),
                  budget_seconds=30, base_url="http://model/v1", model="model")
    if second_finish == "length":
        with pytest.raises(RuntimeError, match="incomplete output"):
            generate_snapshot_guide(**kwargs)
    else:
        assert "TRUNCATED" not in generate_snapshot_guide(**kwargs).markdown
    assert len(calls) == 2
    assert calls[1]["json"]["messages"][1] == calls[0]["json"]["messages"][1]
    assert calls[1]["timeout"] <= calls[0]["timeout"]


def test_guide_sections_retain_parent_topic_without_changing_default_wiki_titles():
    from wiki_store import split_guide_sections
    from guide_adapters import _guide_section_passages
    markdown = "## Local development\n### Setup\nInstall dependencies. [source](setup.py#L1)\n### Verify\nRun tests. [source](tests.py#L1)"
    assert [title for title, _ in split_guide_sections(markdown)] == ["Setup", "Verify"]
    assert [title for title, _ in _guide_section_passages(markdown)] == ["Local development / Setup", "Local development / Verify"]
