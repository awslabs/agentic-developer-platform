"""Finish a failed engine declaration without replaying installed Context services.

A protected, digest-bound continuation names the successful service attempt and
an explicitly reviewed Gateway compatibility diff. It never rewrites the old
receipt. A new recovery consumes the existing activation allowance. Every live
phase requires the owner's active Gateway maintenance reservation; the workflow
itself holds the Context deployment lane.
"""

import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = Path(__file__).parent
SHA = re.compile(r"[0-9a-f]{64}")
REV = re.compile(r"[0-9a-f]{40}")
SCHEMA_READ = """import asyncio,json
from sqlalchemy import text
from src.shared.database_agent_context import _get_agent_context_engine
async def main():
    async with _get_agent_context_engine().connect() as c:
        await c.execute(text('SET TRANSACTION READ ONLY'))
        r=await c.execute(text('SELECT version_num FROM alembic_version ORDER BY version_num'))
        print('SCHEMA='+json.dumps(list(r.scalars())))
asyncio.run(main())"""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def continuation_uri(bucket, digest):
    """Resolve immutable evidence within the deployment's existing S3 authority."""
    require(SHA.fullmatch(digest or "") is not None, "Missing exact document digest")
    return f"s3://{bucket}/product-context/release/continuations/{digest}.json"


def qualification_renewal(original, renewed):
    """Fresh runtime evidence may renew time, never the protected parser identity."""
    require(
        original.get("schema_version")
        == renewed.get("schema_version")
        == "product-parser-qualification/v1"
        and original.get("status") == renewed.get("status") == "qualified",
        "Parser renewal requires qualified receipts",
    )
    require(
        all(
            original.get(key) and original[key] == renewed.get(key)
            for key in ("image", "source_revision", "cluster_arn")
        ),
        "Parser renewal changed the protected identity",
    )
    require(
        type(original.get("finished_at")) in (int, float)
        and type(renewed.get("finished_at")) in (int, float)
        and renewed["finished_at"] > original["finished_at"],
        "Parser renewal is not newer than the original evidence",
    )
    # The normal live verifier still validates freshness, isolation, fixtures,
    # cleanup and installed images against the selected renewal.
    return renewed


def read(args):
    return subprocess.check_output(args, cwd=ROOT, text=True, timeout=90)


def gh(path):
    request = Request(
        "https://api.github.com/repos/" + os.environ["GITHUB_REPOSITORY"] + "/" + path,
        headers={
            "Authorization": "Bearer " + os.environ["GH_TOKEN"],
            "Accept": "application/vnd.github+json",
        },
    )
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def private_document(s3, uri, digest, bucket, prefix, proof):
    require(SHA.fullmatch(digest or "") is not None, "Missing exact document digest")
    require(
        uri.startswith(f"s3://{bucket}/{prefix}") and uri.endswith(".json"),
        "Wrong protected evidence prefix",
    )
    key = uri[len(f"s3://{bucket}/") :]
    result = s3.get_object(Bucket=bucket, Key=key)
    raw = result["Body"].read(1024 * 1024 + 1)
    require(
        len(raw) <= 1024 * 1024 and hashlib.sha256(raw).hexdigest() == digest,
        "Evidence bytes differ",
    )
    require(
        result.get("VersionId") and result.get("ServerSideEncryption") in ("AES256", "aws:kms"),
        "Evidence lacks protected version",
    )
    proof.append(
        {
            "key": key,
            "version": result["VersionId"],
            "sha256": digest,
            "request_id": result["ResponseMetadata"]["RequestId"],
        }
    )
    return raw, json.loads(raw)


def validate_contract(c, original):
    require(
        set(c)
        == {
            "schema_version",
            "baseline_revision",
            "build_revision",
            "original",
            "gateway",
            "compatibility",
            "reservation_run",
            "engines",
            "parser",
        },
        "Invalid continuation fields",
    )
    require(
        c["schema_version"] == "product-context-declaration-recovery/v1", "Unsupported continuation"
    )
    require(
        REV.fullmatch(c["build_revision"])
        and c["baseline_revision"] == original["baseline_revision"],
        "Wrong continuation source/baseline",
    )
    require(
        set(c["original"]) == {"run_id", "attempt", "receipt_sha256"}
        and all(
            type(c["original"][k]) is int and c["original"][k] > 0 for k in ("run_id", "attempt")
        )
        and SHA.fullmatch(c["original"]["receipt_sha256"]),
        "Invalid original attempt",
    )
    require(
        type(c["reservation_run"]) is int and c["reservation_run"] > 0, "Missing lane reservation"
    )
    gateway = c["gateway"]
    require(
        set(gateway)
        in (
            {"run_id", "attempt", "workflow_revision", "source_revision", "image", "schema_heads"},
            {
                "run_id",
                "attempt",
                "workflow_revision",
                "source_revision",
                "image",
                "schema_heads",
                "pricing_recovery",
            },
        )
        and all(type(gateway[k]) is int and gateway[k] > 0 for k in ("run_id", "attempt"))
        and REV.fullmatch(gateway["workflow_revision"])
        and REV.fullmatch(gateway["source_revision"])
        and re.fullmatch(r"[a-z0-9.:-]+/[a-z0-9/_-]+@sha256:[0-9a-f]{64}", gateway["image"])
        and isinstance(gateway["schema_heads"], list)
        and gateway["schema_heads"]
        and all(re.fullmatch(r"[a-z0-9_]+", h) for h in gateway["schema_heads"]),
        "Invalid current Gateway",
    )
    if "pricing_recovery" in gateway:
        recovery = gateway["pricing_recovery"]
        require(
            set(recovery) == {"run_id", "attempt", "workflow_revision"}
            and type(recovery["run_id"]) is int
            and recovery["run_id"] > 0
            and type(recovery["attempt"]) is int
            and recovery["attempt"] == 1
            and REV.fullmatch(recovery["workflow_revision"] or ""),
            "Invalid pricing recovery reference",
        )
    review = c["compatibility"]
    require(
        set(review)
        in (
            {"gateway_diff_sha256", "review_reference", "rationale"},
            {"gateway_diff_sha256", "review_reference", "rationale", "gateway_diff_format"},
        )
        and review.get("gateway_diff_format", "git-patch/v1")
        in ("git-patch/v1", "git-tree-changes/v1")
        and SHA.fullmatch(review["gateway_diff_sha256"])
        and all(
            isinstance(review[k], str) and review[k].strip()
            for k in ("review_reference", "rationale")
        ),
        "Missing exact compatibility review",
    )
    require(c["engines"] == "search-v1,markdown-v1,scip-v1", "Unexpected engine recovery scope")
    require(
        set(c["parser"]) in ({"uri", "sha256"}, {"uri", "sha256", "renewal_sha256"})
        and SHA.fullmatch(c["parser"]["sha256"])
        and (
            "renewal_sha256" not in c["parser"]
            or SHA.fullmatch(c["parser"]["renewal_sha256"] or "")
        ),
        "Missing qualification",
    )
    candidate = deepcopy(original)
    candidate["components"]["gateway"] = {
        "source_revision": gateway["source_revision"],
        "image": gateway["image"],
        "digest": gateway["image"].rsplit("@", 1)[1],
    }
    candidate["schema_heads"]["gateway"] = gateway["schema_heads"]
    return candidate


def original_and_lane(c, api=gh):
    reservation = api(f"actions/runs/{c['reservation_run']}")
    require(
        reservation["path"] == ".github/workflows/gateway-release-reservation.yml"
        and reservation["head_branch"] == "main"
        and reservation["event"] == "workflow_dispatch"
        and reservation["status"] == "in_progress"
        and reservation["run_attempt"] == 1,
        "Gateway maintenance lane is not reserved",
    )
    jobs = api(f"actions/runs/{c['reservation_run']}/jobs?per_page=100")
    require(
        any(
            s["name"] == "Reserve release lane for guarded external maintenance"
            and s["status"] == "in_progress"
            for job in jobs["jobs"]
            for s in job.get("steps", [])
        ),
        "Gateway lane has not been acquired",
    )
    previous = c["original"]
    run = api(f"actions/runs/{previous['run_id']}")
    require(
        run["path"] == ".github/workflows/agent-context-deploy.yml"
        and run["head_branch"] == "main"
        and run["event"] == "workflow_dispatch"
        and run["status"] == "completed"
        and run["conclusion"] == "failure"
        and run["run_attempt"] == previous["attempt"],
        "Original operation changed or no longer needs recovery",
    )
    jobs = api(
        f"actions/runs/{previous['run_id']}/attempts/{previous['attempt']}/jobs?per_page=100"
    )
    require(jobs["total_count"] == len(jobs["jobs"]), "Incomplete original job inventory")
    require(
        sum(j["name"] == "Deploy Services" and j["conclusion"] == "success" for j in jobs["jobs"])
        == 1,
        "Original Context services did not succeed",
    )
    failures = [j for j in jobs["jobs"] if j["conclusion"] not in ("success", "skipped")]
    require(
        len(failures) == 1
        and failures[0]["name"] == "Declare verified Product engines through Gateway authority"
        and failures[0]["conclusion"] == "failure",
        "Only a failed declaration can continue",
    )


def gateway_change_manifest(old, new):
    """Bind exact changed paths, modes and objects without rendering a patch.

    Patch output depends on Git settings, attributes and binary compression.
    Tree entries identify the content itself, including deletions and symlinks.
    Hex paths preserve arbitrary Git filename bytes without locale conversion.
    """

    def tree(revision):
        raw = subprocess.check_output(
            ["git", "ls-tree", "-r", "-z", "--full-tree", revision], cwd=ROOT
        )
        entries = {}
        for entry in raw.split(b"\0"):
            if entry:
                identity, path = entry.split(b"\t", 1)
                entries[path] = identity.decode("ascii").split(" ")
        return entries

    before, after = tree(old), tree(new)
    changes = [
        {"path_hex": path.hex(), "before": before.get(path), "after": after.get(path)}
        for path in sorted(before.keys() | after.keys())
        if before.get(path) != after.get(path)
    ]
    return json.dumps(
        {"format": "git-tree-changes/v1", "base": old, "head": new, "changes": changes},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")


def source_compatibility(c, original):
    require(
        read(["git", "rev-parse", "HEAD"]).strip() == c["build_revision"],
        "Continuation checkout changed",
    )
    old = original["components"]["gateway"]["source_revision"]
    new = c["gateway"]["source_revision"]
    for ancestor, descendant in (
        (old, new),
        (new, c["build_revision"]),
        (original["build_revision"], c["build_revision"]),
    ):
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", ancestor, descendant], cwd=ROOT, check=True
        )
    if c["compatibility"].get("gateway_diff_format") == "git-tree-changes/v1":
        diff = gateway_change_manifest(old, new)
    else:
        diff = subprocess.check_output(
            ["git", "diff", "--binary", "--no-ext-diff", old, new, "--"], cwd=ROOT
        )
    actual = hashlib.sha256(diff).hexdigest()
    require(
        actual == c["compatibility"]["gateway_diff_sha256"],
        "Gateway changes differ from compatibility review: expected "
        + c["compatibility"]["gateway_diff_sha256"]
        + ", observed "
        + actual,
    )
    # Existing migrations may not be edited/deleted; new heads must come from
    # the actual released Gateway source, not the recovery checkout's heads.
    migrations = "modules/gateway/alembic/versions"
    changes = read(
        ["git", "diff", "--no-renames", "--name-status", old, new, "--", migrations]
    ).splitlines()
    require(
        all(line.startswith("A\t") for line in changes),
        "Recovery must preserve existing migrations",
    )
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / "versions"
        target.mkdir()
        for path in read(
            ["git", "ls-tree", "-r", "--name-only", new, "--", migrations]
        ).splitlines():
            if path.endswith(".py"):
                (target / Path(path).name).write_text(read(["git", "show", f"{new}:{path}"]))
        release = runpy.run_path(str(SCRIPTS / "product-context-release.py"))
        require(
            release["migration_heads"](Path(directory)) == c["gateway"]["schema_heads"],
            "Gateway schema differs from released source",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("verify", "reserve", "declare"))
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--proof", type=Path, required=True)
    args = parser.parse_args()
    proof = {"phase": args.phase, "started_at": time.time(), "reads": [], "status": "checking"}
    try:
        import boto3

        session = boto3.Session()
        identity = session.client("sts").get_caller_identity()
        account, environment = os.environ["ACCOUNT_ID"], os.environ["ENVIRONMENT"]
        require(identity["Account"] == account, "Wrong target account")
        proof["principal"] = identity["Arn"]
        s3 = session.client("s3")
        bucket = f"adp-{environment}-deployment-evidence-{account}"
        recovery_uri = continuation_uri(bucket, args.sha256)
        proof["recovery_uri"] = recovery_uri
        raw, c = private_document(
            s3,
            recovery_uri,
            args.sha256,
            bucket,
            "product-context/release/",
            proof["reads"],
        )
        _, original = private_document(
            s3,
            os.environ["ADP_CONTEXT_RELEASE_RECEIPT_URI"],
            c["original"]["receipt_sha256"],
            bucket,
            "product-context/release/",
            proof["reads"],
        )
        candidate = validate_contract(c, original)
        original_and_lane(c)
        source_compatibility(c, original)
        proof.update(
            original=c["original"],
            candidate=candidate,
            recovery_sha256=args.sha256,
            reservation_run=c["reservation_run"],
        )
        if args.phase == "reserve":
            release = runpy.run_path(str(SCRIPTS / "product-context-release.py"))
            ledger_uri = os.environ["ADP_CONTEXT_ACTIVATION_LEDGER_URI"]
            match = release["S3_URI"].fullmatch(ledger_uri)
            require(match and match[1] == bucket, "Wrong activation ledger")
            ledger, _ = release["read_ledger"](*match.groups())
            previous = c["original"]
            require(
                {
                    "run_id": f"{previous['run_id']}/{previous['attempt']}",
                    "receipt_sha256": previous["receipt_sha256"],
                    "source_revision": original["build_revision"],
                }
                in ledger["activations"],
                "Original service activation missing from ledger",
            )
            proof["activation_count"] = release["reserve_activation"](
                raw,
                args.sha256,
                ledger_uri,
                recovery_uri,
                "agent-context",
                os.environ["GITHUB_RUN_ID"] + "/" + os.environ["GITHUB_RUN_ATTEMPT"],
            )
        else:
            require(
                c["parser"]["uri"] == os.environ["ADP_PRODUCT_PARSER_QUALIFICATION_URI"]
                and c["parser"]["sha256"] == os.environ["ADP_PRODUCT_PARSER_QUALIFICATION_SHA256"]
                and c["engines"] == os.environ["ADP_CONTEXT_AVAILABLE_ENGINES"],
                "Protected parser/engine binding changed",
            )
            _, qualification = private_document(
                s3,
                c["parser"]["uri"],
                c["parser"]["sha256"],
                bucket,
                "product-context/parser/",
                proof["reads"],
            )
            if "renewal_sha256" in c["parser"]:
                renewal_digest = c["parser"]["renewal_sha256"]
                _, renewed = private_document(
                    s3,
                    f"s3://{bucket}/product-context/parser/qualifications/{renewal_digest}.json",
                    renewal_digest,
                    bucket,
                    "product-context/parser/",
                    proof["reads"],
                )
                qualification = qualification_renewal(qualification, renewed)
                proof["parser_renewal_sha256"] = renewal_digest
            sys.path.insert(0, str(ROOT / "modules/gateway"))
            from deployment_evidence.store import EvidenceStore

            g = c["gateway"]
            signed = EvidenceStore(s3=s3).read(
                account=account,
                environment=environment,
                region=os.environ["AWS_REGION"],
                repository=os.environ["GITHUB_REPOSITORY"],
                repository_id=int(os.environ["GITHUB_REPOSITORY_ID"]),
                run_id=g["run_id"],
                attempt=g["attempt"],
                kind="release",
                name="gateway-backend",
                workflow_path=".github/workflows/gateway-deploy.yml",
                workflow_revision=g["workflow_revision"],
            )
            require(signed is not None, "Gateway signed release missing")
            release = json.loads(signed[0])
            require(
                release["source_revision"] == g["source_revision"]
                and release["image_digest"] == candidate["components"]["gateway"]["digest"]
                and [release["migration_head"]] == g["schema_heads"],
                "Gateway signed receipt differs",
            )
            run = gh(f"actions/runs/{g['run_id']}")
            if "pricing_recovery" in g:
                reference = g["pricing_recovery"]
                recovery = runpy.run_path(
                    str(ROOT / "modules/gateway/scripts/gateway-pricing-recovery.py")
                )
                recovered = EvidenceStore(s3=s3).read_archive(
                    source_revision=reference["workflow_revision"],
                    account=account,
                    environment=environment,
                    region=os.environ["AWS_REGION"],
                    repository=os.environ["GITHUB_REPOSITORY"],
                    repository_id=int(os.environ["GITHUB_REPOSITORY_ID"]),
                    run_id=reference["run_id"],
                    attempt=reference["attempt"],
                    kind="workflow-artifact",
                    name="gateway-pricing-recovery",
                    workflow_path=recovery["WORKFLOW"],
                    workflow_revision=reference["workflow_revision"],
                )
                require(recovered is not None, "Signed pricing recovery missing")
                receipt = recovery["decode_receipt"](recovered[0])
                require(
                    receipt["original_receipt_sha256"] == signed[1],
                    "Original pricing release receipt differs",
                )
                recovery["verify_recovery"](gh, g, reference, receipt, account)
                proof["pricing_recovery"] = {
                    **reference,
                    "receipt_sha256": recovered[1],
                    "refresh": receipt["refresh"],
                }
            else:
                require(
                    run["status"] == "completed"
                    and run["conclusion"] == "success"
                    and run["run_attempt"] == g["attempt"],
                    "Gateway release is not successful",
                )
            contract = runpy.run_path(str(SCRIPTS / "product-context-gateway.py"))
            installed = contract["verify_gateway"](
                candidate, c["engines"], read, qualification=qualification
            )
            inventory = os.environ.get("ADP_GATEWAY_WRITER_INVENTORY", "[]")
            installed.update(contract["installed_writers"](candidate, inventory, read))
            proof["writer_inventory"] = json.loads(inventory)
            proof["verified_writers"] = sorted(installed)
            pod = installed["bedrockgateway"][1][0]["metadata"]["name"]
            schema = read(
                [
                    "kubectl",
                    "exec",
                    "-n",
                    "adp-gateway",
                    pod,
                    "-c",
                    "bedrockgateway",
                    "--",
                    "env",
                    "OTEL_SDK_DISABLED=true",
                    "python3",
                    "-c",
                    SCHEMA_READ,
                ]
            )
            require(
                json.loads(
                    next(line[7:] for line in schema.splitlines() if line.startswith("SCHEMA="))
                )
                == original["schema_heads"]["context"],
                "Installed Context schema changed",
            )
            proof["gateway_signed_sha256"] = signed[1]
            proof["parser_read_verified"] = True
            if args.phase == "declare":
                # This job can only run after the same workflow's successful
                # reservation job, never as an independent/replayed job attempt.
                require(
                    os.environ["GITHUB_RUN_ATTEMPT"] == "1",
                    "Recovery reruns require a fresh guarded continuation",
                )
                original_and_lane(c)
                contract["declare"](
                    candidate, c["engines"], read, inventory=inventory, qualification=qualification
                )
                proof["engine_declaration_verified"] = True
        proof["status"] = "verified"
    except Exception as error:
        proof.update(status="failed", error_type=type(error).__name__, error=str(error))
        raise
    finally:
        proof["finished_at"] = time.time()
        args.proof.write_text(json.dumps(proof, indent=2) + "\n")


if __name__ == "__main__":
    main()
