"""Real git fixtures cover portable preparation without relaxing executable source."""
import hashlib
import importlib.util
from pathlib import Path
import subprocess

import pytest

spec = importlib.util.spec_from_file_location('runner_foundation_source', Path(__file__).resolve().parents[1] / 'prepare-runner-foundation.py')
foundation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(foundation)


@pytest.fixture
def source(tmp_path):
    root = tmp_path / 'source'; root.mkdir()
    files = {'runner/main.tf': 'resource "test" "foundation" {}\n', 'scripts/planner.py': 'print("selected source")\n',
             'codebuild/build.yml': 'version: 0.2\n', 'environments/dev/platform.tfvars': 'before = true\n',
             '.gitignore': '*.shadow.py\n'}
    for name, contents in files.items():
        path = root / name; path.parent.mkdir(exist_ok=True, parents=True); path.write_text(contents)
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    subprocess.run(['git', '-C', str(root), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(root), '-c', 'user.name=Source fixture', '-c', 'user.email=fixture@example.invalid',
                    'commit', '-qm', 'immutable fixture'], check=True)
    sha = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
    paths = [root / 'runner', root / 'scripts', root / 'codebuild/build.yml']
    return root, sha, paths


def test_matching_committed_bytes_produce_sha256_execution_receipts(source):
    root, sha, paths = source
    assert foundation.execution_sources(sha, paths, root=root) == {
        name: hashlib.sha256(contents).hexdigest() for name, contents in {
            'runner/main.tf': b'resource "test" "foundation" {}\n',
            'scripts/planner.py': b'print("selected source")\n',
            'codebuild/build.yml': b'version: 0.2\n',
        }.items()
    }


def test_portable_environment_and_backend_generation_do_not_change_executable_inputs(source):
    root, sha, paths = source
    before = foundation.execution_sources(sha, paths, root=root)
    (root / 'environments/dev/platform.tfvars').write_text('portable = true\n')
    (root / 'environments/dev/modules').mkdir()
    (root / 'environments/dev/modules/gitlab-backend.tfvars').write_text('private_backend = "selected"\n')
    assert foundation.execution_sources(sha, paths, root=root) == before


@pytest.mark.parametrize('contents', [b'print("different executable")\n', b'print("selected source")\r\n'])
def test_tracked_code_changes_refuse_even_when_git_stat_checks_are_disabled(source, contents):
    root, sha, paths = source
    subprocess.run(['git', '-C', str(root), 'update-index', '--assume-unchanged', 'scripts/planner.py'], check=True)
    (root / 'scripts/planner.py').write_bytes(contents)
    with pytest.raises(ValueError, match='differs from selected commit'):
        foundation.execution_sources(sha, paths, root=root)


@pytest.mark.parametrize('name', ['scripts/untracked.py', 'scripts/ignored.shadow.py', 'runner/override.tf'])
def test_untracked_or_ignored_executable_inputs_are_not_silently_accepted(source, name):
    root, sha, paths = source
    (root / name).write_text('unexpected executable input\n')
    with pytest.raises(ValueError, match='Untracked file'):
        foundation.execution_sources(sha, paths, root=root)


def test_only_known_non_source_cache_forms_are_tolerated(source):
    root, sha, paths = source
    (root / 'runner/.terraform').mkdir()
    (root / 'runner/.terraform/local-provider-metadata').write_text('not copied into private root')
    (root / 'runner/.terraform.lock.hcl').write_text('generated metadata; not copied when untracked')
    cache = root / 'scripts/__pycache__'; cache.mkdir()
    (cache / 'planner.cpython-312.pyc').write_bytes(b'synthetic cache')
    (cache / 'planner.cpython-312-pytest-8.4.2.pyc').write_bytes(b'synthetic test cache')
    foundation.execution_sources(sha, paths, root=root)
    (cache / 'hidden.py').write_text('unexpected code')
    with pytest.raises(ValueError, match='Untracked code'):
        foundation.execution_sources(sha, paths, root=root)
