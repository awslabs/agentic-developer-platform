"""Collect an exact owner-reviewed diagnostic manifest without claiming stdin proof.

Only the existing authenticated installation owner can publish the resulting
evidence. A subsequent original-human native decision must accept its exact
metadata; this collector cannot authorize recovery or change an operation.
"""

import copy
import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from harness_jobs import bootstrap_diagnostic_attestation as contract
from harness_jobs.bootstrap_provenance_assumption import JOURNAL_FIELDS, SOURCE_FIELDS
from harness_jobs.settled_bootstrap import validate as validate_closure

from .bootstrap_diagnostics import digest, environment, instant, mutation_identity
from .provider_authority import require


class OwnerAttestedDiagnosticHistory:
    def __init__(
        self,
        *,
        manifest_path,
        manifest_sha256,
        program_paths,
        environment_archive_path=None,
    ):
        self.path = Path(manifest_path)
        self.manifest_sha256 = manifest_sha256
        self.program_paths = {key: Path(value) for key, value in program_paths.items()}
        self.known = self._read()
        self.environment_archive = None
        if "environment_assumption" in self.known:
            from .bootstrap_attested_environment import AttestedEnvironment

            self.environment_archive = AttestedEnvironment(
                self.known, environment_archive_path
            )
        else:
            require(environment_archive_path is None)
        self.closure_sha256 = None
        known = self.known
        require(known["version"] == 1 and known["kind"] == contract.KIND)
        require(known["local_programs_reviewed_as_read_only"] is True)
        require(1 <= len(known["execs"]) <= 256)
        require(len({r["audit_id"] for r in known["execs"]}) == len(known["execs"]))
        self.stdin_records = sorted(
            [
                {"audit_id": run["audit_id"], "program_sha256": run["program_sha256"]}
                for run in known["execs"]
                if run["source_origin"] == "operator-attested-stdin"
            ],
            key=lambda r: r["audit_id"],
        )
        require(1 <= len(self.stdin_records) <= 32)
        require(
            set(self.program_paths) == {r["program_sha256"] for r in self.stdin_records}
        )
        self._programs()
        progress = known["closed_progress"]
        require(progress["phase"] == "revoked" and progress["complete"] is True)
        require(digest(progress) == known["closed_progress_sha256"])

    def _read(self):
        raw = self.path.read_bytes()
        require(hashlib.sha256(raw).hexdigest() == self.manifest_sha256)
        return json.loads(raw)

    def _programs(self):
        for expected, path in self.program_paths.items():
            require(hashlib.sha256(path.read_bytes()).hexdigest() == expected)

    def select(self, cluster, namespace, name, uid):
        require(
            (cluster, namespace, name, uid)
            == tuple(
                self.known[k] for k in ("cluster", "namespace", "pod_name", "pod_uid")
            )
        )

    def bind_descriptor(self, descriptor):
        closure = validate_closure(descriptor["settled_bootstrap"])
        require(
            all(
                descriptor[k] == self.known["source_binding"][k]
                for k in SOURCE_FIELDS
                if k != "source_image"
            )
        )
        require(
            all(
                closure["operation"][k] == descriptor[k]
                for k in ("operation_id", "workspace_id", "org_id", "plan_digest")
            )
        )
        require(closure["call"]["attempt_id"] == descriptor["source_principal"])
        require(closure["call"]["fence_token"] == descriptor["source_fence"])
        current = digest(closure)
        require(self.closure_sha256 in {None, current})
        self.closure_sha256 = current

    def bind_journal(self, row):
        require(row["revoked"] is True)
        require(
            all(
                row[k] == self.known["journal_binding"][k]
                for k in JOURNAL_FIELDS
                if k != "plan_sha256"
            )
        )
        require(
            digest(json.loads(row["plan_json"]))
            == self.known["journal_binding"]["plan_sha256"]
        )
        require(json.loads(row["progress_json"]) == self.known["closed_progress"])

    def metadata(self):
        value = {
            "kind": contract.KIND,
            "classification": contract.CLASSIFICATION,
            "executed_stdin_verified": False,
            "local_programs_reviewed_as_read_only": True,
            "manifest_sha256": self.manifest_sha256,
            "closure_sha256": self.closure_sha256,
            "source_binding_sha256": digest(self.known["source_binding"]),
            "journal_binding_sha256": digest(self.known["journal_binding"]),
            "closed_source_journal_sha256": self.known["closed_progress_sha256"],
            "protected_history_sha256": digest(self.known["protected_event_hashes"]),
            "stdin_records": copy.deepcopy(self.stdin_records),
            **(
                {
                    "environment_assumption": copy.deepcopy(
                        self.known["environment_assumption"]
                    )
                }
                if self.environment_archive
                else {}
            ),
        }
        return contract.validate(value, closure_sha256=self.closure_sha256)

    def qualify(
        self,
        events,
        *,
        cluster,
        pod,
        creation_event,
        terminals,
        session,
        management_region,
    ):
        known = self.known
        self.select(
            cluster,
            pod["metadata"]["namespace"],
            pod["metadata"]["name"],
            pod["metadata"]["uid"],
        )
        require(self._read() == known)
        self._programs()
        hashes = known["protected_event_hashes"]
        require(1 <= len(events) == len(hashes) <= 10000)
        require({e["eventId"] for e, _ in events} == set(hashes))
        require(
            all(
                hashlib.sha256(e["message"].encode()).hexdigest()
                == hashes[e["eventId"]]
                for e, _ in events
            )
        )
        require(creation_event["eventId"] == known["creation_event_id"])
        require(
            sorted(e["eventId"] for e, _ in terminals) == known["terminal_event_ids"]
        )
        spec = pod["spec"]
        require(
            len(spec["containers"]) == 1
            and not spec.get("initContainers")
            and not spec.get("ephemeralContainers")
        )
        worker = spec["containers"][0]
        require(
            worker["image"] == known["image"] == known["source_binding"]["source_image"]
        )
        require(
            digest(worker) == known["container_sha256"]
            and digest(spec["volumes"]) == known["pod_volumes_sha256"]
        )
        require(worker["securityContext"]["readOnlyRootFilesystem"] is True)
        mutations = [
            (e, v) for e, v in events if v.get("verb") not in {"get", "list", "watch"}
        ]
        require(len(mutations) == len(known["mutations"]))
        require({e["eventId"] for e, _ in mutations} == set(known["mutations"]))
        require(
            all(
                mutation_identity(v) == known["mutations"][e["eventId"]]
                for e, v in mutations
            )
        )
        expected = {
            s["event_id"]: (run, s) for run in known["execs"] for s in run["stages"]
        }
        actual = [
            (e, v)
            for e, v in events
            if v.get("objectRef", {}).get("subresource")
            in {"exec", "attach", "ephemeralcontainers"}
        ]
        require(
            len(expected) == len(actual)
            and {e["eventId"] for e, _ in actual} == set(expected)
        )
        created = instant(pod["metadata"]["creationTimestamp"])
        ended = min(
            instant(json.loads(e["message"])["stageTimestamp"]) for e, _ in terminals
        )
        for event, value in actual:
            run, stage = expected[event["eventId"]]
            require(value["auditID"] == run["audit_id"] and value["verb"] == "get")
            require(value["objectRef"]["subresource"] == "exec")
            require(
                value["stage"] == stage["stage"]
                and value["stage"] in {"ResponseStarted", "ResponseComplete"}
            )
            require(value["responseStatus"]["code"] == stage["response_code"] == 101)
            require(
                value["stageTimestamp"] == stage["time"]
                and created < instant(stage["time"]) < ended
            )
            require(digest(value["user"]) == run["actor_sha256"])
            uri = value["requestURI"]
            parsed = urlsplit(uri)
            require(
                hashlib.sha256(uri.encode()).hexdigest() == run["request_uri_sha256"]
            )
            require(not parsed.scheme and not parsed.netloc and not parsed.fragment)
            require(
                parsed.path
                == f"/api/v1/namespaces/{known['namespace']}/pods/{known['pod_name']}/exec"
            )
            query = parse_qs(parsed.query, strict_parsing=True)
            require(query == run["query"])
            require(
                query.get("container") == ["paid-worker"]
                and query.get("stdout") == query.get("stderr") == ["true"]
            )
            require(
                not (
                    set(query)
                    - {"command", "container", "stdout", "stderr", "stdin", "timeout"}
                )
            )
            if run["source_origin"] == "operator-attested-stdin":
                require(
                    query.get("stdin") == ["true"]
                    and query["command"] in (["python", "-"], ["python", "-B", "-"])
                )
                require(run["program_sha256"] in self.program_paths)
            else:
                require(
                    run["source_origin"] == "protected-request-uri"
                    and "stdin" not in query
                )
                require(digest(query["command"]) == run["command_sha256"])
        for _, value in events:
            response = value.get("responseObject", {})
            if response.get("kind") == "Pod":
                require(response["metadata"]["uid"] == known["pod_uid"])
                require(
                    response["spec"]["containers"] == spec["containers"]
                    and response["spec"]["volumes"] == spec["volumes"]
                )
                require(not response["spec"].get("ephemeralContainers"))
        if self.environment_archive:
            self.environment_archive.qualify(
                session, pod, created, ended, management_region
            )
        else:
            environment(
                session,
                known,
                created=created,
                management_region=management_region,
                precise=True,
            )
        require(self._read() == known)
        self._programs()
        return self.metadata()
