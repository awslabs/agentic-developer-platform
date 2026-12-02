"""Reproduce the documentation-only discovery audit for issue 10277."""

import argparse
import ast
from collections import Counter
import csv
import io
from pathlib import Path
import re
import subprocess
from urllib.parse import unquote, urlsplit


BASELINE = "02bdf639c5ba68bedcc6e9eb61b16a7bbd86ee01"
ROOT = Path(__file__).resolve().parents[2]
DOCUMENTS = Path(__file__).resolve().parent
DOMAIN = "modules/domain-apps/superplane/"
MIGRATIONS = DOMAIN + "src/superplane-api/alembic/versions/"
ARTIFACTS = (
    "10277-existing-cluster-registration.md",
    "10277-registration-backlog.md",
)


def git(*arguments):
    return subprocess.check_output(["git", *arguments], cwd=ROOT).decode()


def source(path):
    return git("show", f"{BASELINE}:{path}")


def tracked():
    result = {}
    for entry in git("ls-tree", "-rz", BASELINE).split("\0"):
        if entry:
            metadata, path = entry.split("\t", 1)
            result[path] = metadata.split()[2]
    return result


def entrypoint(path):
    name = Path(path).name.lower()
    return (
        path.startswith(".github/workflows/")
        or name in {
            "action.yml", "action.yaml", "makefile", "gnumakefile",
            "package.json", "pyproject.toml", "setup.py", "setup.cfg",
            "chart.yaml", "kustomization.yaml", "kustomization.yml",
            "cargo.toml", "go.mod", "pom.xml", "build.gradle",
        }
        or name.startswith(("dockerfile", "docker-compose", "compose.", "buildspec"))
        or Path(path).suffix in {".tf", ".tfvars", ".hcl"}
        or (
            Path(path).suffix in {".sh", ".py", ".yml", ".yaml"}
            and re.match(r"(?:build|deploy|undeploy|install|teardown|bootstrap|migrate)(?:[-_.]|$)", name)
        )
    )


def gateway_authority(path):
    return path.startswith("modules/gateway/src/") and (
        any(part in path for part in (
            "/domain_proxy/", "/cli_download/", "/cli_capabilities/",
            "credential", "vault", "tenant_context", "aws_connect",
            "domain_operation", "domain_current_identity", "domain_provider",
            "domain_producer", "sts_assume", "organization", "onboarding",
            "route_authority_manifest", "auth/middleware",
        ))
    )


def classify(path, references):
    if path.startswith(DOMAIN):
        relative = path.removeprefix(DOMAIN)
        if relative.startswith("src/superplane-api/"):
            return "superplane-api", "design-and-regression-scope"
        if relative.startswith(("auth/", "contracts/")):
            return "superplane-contracts", "identity-and-contract-compatibility"
        if relative.startswith(("workspace_bootstrap/", "workspace_provisioning/", "src/superplane-controller/", "src/superplane-platform-monitor/", "executor/")):
            return "superplane-lifecycle-consumers", "external-ownership-negative-paths-no-execution"
        if relative.startswith(("infra/", "installation/", "k8s/", "releases/", "images/", "scripts/")) or entrypoint(path):
            return "superplane-delivery", "inventory-only-no-infrastructure-or-deployment"
        if relative.startswith("tests/"):
            return "superplane-tests", "regression-and-packaging-evidence"
        return "superplane-other", "excluded-new-ui-tools-agents-research-and-reference-material"
    if path.startswith("modules/gateway/cli/"):
        return "adp-cli", "registration-auth-receipts-and-distribution"
    if gateway_authority(path):
        return "gateway-authority", "shared-interface-and-compatibility-review"
    if path in references:
        return "shared-superplane-reference", "integration-discovery-not-blanket-change-authorization"
    return "other-build-deploy-entrypoint", "excluded-unrelated-component-no-changes"


def tsv(rows):
    output = io.StringIO()
    writer = csv.writer(output, delimiter="\t", lineterminator="\n")
    writer.writerows(rows)
    return output.getvalue()


def inventory(files):
    references = {
        value.removeprefix(BASELINE + ":")
        for value in git("grep", "-I", "-l", "-i", "superplane", BASELINE, "--").splitlines()
        if Path(value).suffix.lower() not in {".md", ".rst", ".txt", ".svg"}
    }
    selected = sorted(
        path for path in files
        if path.startswith((DOMAIN, "modules/gateway/cli/"))
        or gateway_authority(path) or entrypoint(path) or path in references
    )
    rows = [("path", "component", "disposition", "git_blob")]
    for path in selected:
        rows.append((path, *classify(path, references), files[path]))
    return tsv(rows), Counter(row[1] for row in rows[1:]), len(files)


def migration_graph(files):
    revisions = {}
    for path in sorted(files):
        if not path.startswith(MIGRATIONS) or not path.endswith(".py"):
            continue
        values = {}
        for node in ast.parse(source(path)).body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in {"revision", "down_revision"}:
                        values[target.id] = ast.literal_eval(node.value)
        revision = values["revision"]
        if revision in revisions:
            raise ValueError(f"duplicate revision: {revision}")
        parents = values["down_revision"]
        parents = () if parents is None else (parents,) if isinstance(parents, str) else tuple(parents)
        revisions[revision] = (parents, path)
    pending, done = dict(revisions), set()
    rows = [("order", "revision", "parents", "path", "git_blob")]
    while pending:
        available = sorted(revision for revision, (parents, _) in pending.items() if set(parents) <= done)
        if not available:
            raise ValueError("cyclic or unresolved migration graph")
        for revision in available:
            parents, path = pending.pop(revision)
            rows.append((len(rows), revision, ",".join(parents), path, files[path]))
            done.add(revision)
    heads = set(revisions) - {parent for parents, _ in revisions.values() for parent in parents}
    if heads != {"059_bootstrap_progress"}:
        raise ValueError(f"unexpected migration heads: {sorted(heads)}")
    return tsv(rows), len(revisions), heads


def check_documents(files):
    links, examples = 0, 0
    for name in ARTIFACTS:
        document = DOCUMENTS / name
        text = document.read_text()
        targets = re.findall(r"\]\(([^)]+)\)", text)
        targets += re.findall(r"^\[[^\]]+\]:\s*(\S+)", text, flags=re.MULTILINE)
        for target in targets:
            parsed = urlsplit(target)
            if parsed.scheme:
                if parsed.scheme != "https":
                    raise ValueError(f"unexpected link scheme: {target}")
                continue
            resolved = (document.parent / unquote(parsed.path)).resolve() if parsed.path else document
            relative = str(resolved.relative_to(ROOT))
            if not resolved.is_file():
                raise ValueError(f"missing link: {name}: {target}")
            if parsed.fragment.startswith("L") and parsed.fragment[1:].isdigit():
                if relative not in files:
                    raise ValueError(f"source not at baseline: {target}")
                if not 1 <= int(parsed.fragment[1:]) <= len(source(relative).splitlines()):
                    raise ValueError(f"invalid source line: {target}")
            elif parsed.fragment:
                headings = re.findall(r"^#+\s+(.+)$", resolved.read_text(), re.MULTILINE)
                anchors = {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}
                if parsed.fragment not in anchors:
                    raise ValueError(f"missing heading: {target}")
            links += 1
        import json

        for example in re.findall(r"```json\n(.*?)\n```", text, re.DOTALL):
            json.loads(example)
            examples += 1
    return links, examples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--emit", choices=("inventory", "migrations"))
    arguments = parser.parse_args()
    files = tracked()
    artifact_inventory, components, total = inventory(files)
    migrations, revision_count, heads = migration_graph(files)
    if arguments.emit:
        print(artifact_inventory if arguments.emit == "inventory" else migrations, end="")
        return
    if not arguments.check:
        parser.error("choose --check or --emit")
    for name, expected in (
        ("10277-registration-inventory.tsv", artifact_inventory),
        ("10277-registration-migrations.tsv", migrations),
    ):
        if (DOCUMENTS / name).read_text() != expected:
            raise ValueError(f"inventory drift: {name}")
    links, examples = check_documents(files)
    print(f"Baseline: {BASELINE}; tracked files: {total}; inventoried: {sum(components.values())}")
    for component, count in sorted(components.items()):
        print(f"  {component}: {count}")
    print(f"Migrations: {revision_count}; heads: {', '.join(sorted(heads))}")
    print(f"Local links: {links}; parsed JSON examples: {examples}; inventory: exact match")


if __name__ == "__main__":
    main()
