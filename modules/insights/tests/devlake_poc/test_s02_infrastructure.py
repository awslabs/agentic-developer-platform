import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


MODULE = Path(__file__).resolve().parents[2] / "poc/devlake"
sys.path.insert(0, str(MODULE))

import infrastructure_source


class S02InfrastructureReadbackTest(unittest.TestCase):
    def setUp(self):
        self.revision = "a" * 40
        self.database = {"account": "000000000000", "region": "us-east-1"}
        self.config = {"cells": [], "workloads": []}
        for index in (1, 2):
            cell = {"account": "000000000000", "region": "us-east-1", "tenant_id": "tenant-one",
                    "project_id": f"minted-project-{index}", "cell_id": f"00000000-0000-4000-8000-{index:012d}",
                    "consumer": f"worker-{index}", "database_ref": f"cell-db-{index}",
                    "role_arn": f"arn:aws:iam::000000000000:role/worker-{index}"}
            self.config["cells"].append(cell)
            self.config["workloads"].append({"config": {"job": {"tenant_id": cell["tenant_id"],
                                                                 "project_id": cell["project_id"]},
                                                      "cell_id": cell["cell_id"], "worker_role_arn": cell["role_arn"],
                                                      "source_revision": self.revision},
                                              "assignment": {"source_revision": self.revision,
                                                             "job_uid": f"00000000-0000-4000-8000-{index + 2:012d}"}})

    def registry(self, cell):
        return {field: cell[field] for field in ("tenant_id", "project_id", "cell_id", "consumer", "database_ref")}

    def pod(self, worker, assignment):
        return {"scope": "independent-collector-pod-readback", "source_revision": self.revision,
                "job_uid": assignment["job_uid"], "pod_uid": assignment["job_uid"]}

    def test_two_real_cell_and_pod_readers_produce_only_partial_source_measurement(self):
        result = infrastructure_source.s02_readback(self.config, self.revision, self.database,
                                                     registry=self.registry, pod=self.pod)
        self.assertEqual(result["scope"], "independent-cell-and-worker-readback")
        self.assertEqual(len(result["cells"]), 2)
        self.assertEqual(len(result["pods"]), 2)
        self.assertNotIn("outcome", result)
        self.assertNotIn("restart", result)
        self.assertNotIn("renewal", result)

    def test_foreign_cell_worker_and_missing_pod_proof_refuse(self):
        for field, value in (("account", "111111111111"), ("project_id", "minted-project-1"),
                             ("consumer", "worker-1")):
            selected = copy.deepcopy(self.config)
            selected["cells"][1][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "S02"):
                infrastructure_source.s02_readback(selected, self.revision, self.database,
                                                     registry=self.registry, pod=self.pod)
        selected = copy.deepcopy(self.config)
        selected["workloads"][0]["config"]["worker_role_arn"] = "arn:aws:iam::000000000000:role/foreign"
        with self.assertRaisesRegex(ValueError, "worker does not match"):
            infrastructure_source.s02_readback(selected, self.revision, self.database,
                                                 registry=self.registry, pod=self.pod)
        with self.assertRaisesRegex(ValueError, "Pod observations"):
            infrastructure_source.s02_readback(self.config, self.revision, self.database,
                                                 registry=self.registry, pod=lambda config, assignment: {})
        with self.assertRaisesRegex(ValueError, "Pod observations"):
            infrastructure_source.s02_readback(self.config, self.revision, self.database,
                                                 registry=self.registry,
                                                 pod=lambda config, assignment: {**self.pod(config, assignment),
                                                                                 "pod_uid": "same-invalid"})

    def test_active_source_invokes_selected_readback_without_awarding_outcome(self):
        db = {"host": "fixture", "database": "db", "cell": "cell", "resource_id": "resource",
              "username": "owner", "ca_path": "ca", "region": "us-east-1", "account": "000000000000",
              "role": "reader", "label": "connection"}
        config = {"source_revision": self.revision, "database": db,
                  "iam": {"account": db["account"], "region": db["region"], "resource_id": db["resource_id"]},
                  "s02": self.config}
        with mock.patch.object(infrastructure_source, "iam_policy", return_value={"scope": "policy-simulation-only"}), \
                mock.patch.object(infrastructure_source.migration_receipt, "verify_migrated", return_value="b" * 64), \
                mock.patch.object(infrastructure_source, "lineage", return_value={"status": "observed"}), \
                mock.patch.object(infrastructure_source, "s02_readback", return_value={"scope": "independent-cell-and-worker-readback"}) as read:
            source = infrastructure_source.collect(config, self.revision, "active")
        read.assert_called_once_with(self.config, self.revision, db)
        self.assertEqual(source["observations"]["s02"], {"scope": "independent-cell-and-worker-readback"})
        self.assertNotIn("outcome", source)

    def test_selected_sql_state_and_foreign_connect_are_independently_read(self):
        selected = copy.deepcopy(self.config)
        selected["sql"] = []
        for index, cell in enumerate(selected["cells"], 1):
            target = {"host": "fixture.rds.amazonaws.com", "resource_id": "cluster-FIXTURE123",
                      "account": cell["account"], "region": cell["region"], "ca_path": "/private/ca.pem",
                      "database": f"cell_{index}", "cell": f"cell_{index}", "username": f"reader_{index}",
                      "writer_username": f"writer_{index}", "role": "observer",
                      "worker_role": f"worker-{index}", "label": "selected-connection"}
            selected["sql"].append({"cell_id": cell["cell_id"], "database_ref": cell["database_ref"],
                                    "state": {"database": target, "relations": ["public.issues"]}})

        def sql_probe(target, statement):
            foreign = "cell_2" if target["database"] == "cell_1" else "cell_1"
            self.assertIn(f"has_database_privilege('{foreign}', 'CONNECT')", statement)
            return {"database": target["database"], "reader": target["username"],
                    "backend_pid": 600 + int(target["database"][-1]),
                    "backend_start": "2026-11-10T09:00:00+00:00", "verified_tls": True,
                    "own_connect": True, "foreign_connect": False}

        with mock.patch.object(infrastructure_source.shared_state_source, "selection"), \
                mock.patch.object(infrastructure_source.shared_state_source, "validate_state") as validate:
            result = infrastructure_source.s02_sql_readback(
                selected["sql"], [self.registry(cell) for cell in selected["cells"]], selected["cells"],
                {**self.database, "host": "fixture.rds.amazonaws.com", "resource_id": "cluster-FIXTURE123",
                 "ca_path": "/private/ca.pem"},
                read=lambda state: {"database": state["database"]["database"]}, probe=sql_probe)
            self.assertEqual(validate.call_count, 2)
            self.assertEqual(result["scope"], "independent-cell-sql-and-acl-readback")
            self.assertTrue(all(entry["cross_cell_connect_denied"] for entry in result["cells"]))
            self.assertTrue(all(entry["connection"]["verified_tls"] for entry in result["cells"]))
            self.assertNotIn("outcome", result)

            with mock.patch.object(infrastructure_source, "s02_sql_readback", return_value=result) as sql:
                observed = infrastructure_source.s02_readback(
                    selected, self.revision, self.database, registry=self.registry, pod=self.pod)
            self.assertEqual(observed["sql"], result)
            sql.assert_called_once()
            for selection in selected["sql"]:
                selection["worker_connection_label"] = "worker-connection"
            with mock.patch.object(infrastructure_source, "s02_denied_connection",
                                   return_value={"scope": "worker-iam-foreign-database-connect-denied"}) as denial:
                admitted = infrastructure_source.s02_sql_readback(
                    selected["sql"], [self.registry(cell) for cell in selected["cells"]], selected["cells"],
                    {**self.database, "host": "fixture.rds.amazonaws.com", "resource_id": "cluster-FIXTURE123",
                     "ca_path": "/private/ca.pem"}, read=lambda state: {}, probe=sql_probe)
            self.assertEqual(denial.call_count, 2)
            self.assertEqual(denial.call_args_list[0].args[1:3],
                             ("cell_2", selected["cells"][0]["role_arn"]))
            self.assertEqual(admitted["cells"][0]["worker_denial"]["scope"],
                             "worker-iam-foreign-database-connect-denied")
            del selected["sql"][0]["worker_connection_label"]
            with self.assertRaisesRegex(ValueError, "both worker connection labels"):
                infrastructure_source.s02_sql_readback(
                    selected["sql"], [self.registry(cell) for cell in selected["cells"]], selected["cells"],
                    {**self.database, "host": "fixture.rds.amazonaws.com", "resource_id": "cluster-FIXTURE123",
                     "ca_path": "/private/ca.pem"}, read=lambda state: {}, probe=sql_probe)
            del selected["sql"][1]["worker_connection_label"]

            def wrong_identity(target, statement):
                return {**sql_probe(target, statement), "reader": "foreign"}

            with self.assertRaisesRegex(ValueError, "cross-cell SQL"):
                infrastructure_source.s02_sql_readback(
                    selected["sql"], [self.registry(cell) for cell in selected["cells"]], selected["cells"],
                    {**self.database, "host": "fixture.rds.amazonaws.com", "resource_id": "cluster-FIXTURE123",
                     "ca_path": "/private/ca.pem"}, read=lambda state: {}, probe=wrong_identity)
            with self.assertRaisesRegex(ValueError, "cross-cell SQL"):
                infrastructure_source.s02_sql_readback(
                    selected["sql"], [self.registry(cell) for cell in selected["cells"]], selected["cells"],
                    {**self.database, "host": "fixture.rds.amazonaws.com", "resource_id": "cluster-FIXTURE123",
                     "ca_path": "/private/ca.pem"}, read=lambda state: {},
                    probe=lambda target, statement: {**sql_probe(target, statement), "verified_tls": False})
            selected["sql"][1]["state"]["database"]["database"] = "cell_1"
            with self.assertRaisesRegex(ValueError, "SQL reader differs"):
                infrastructure_source.s02_sql_readback(
                    selected["sql"], [self.registry(cell) for cell in selected["cells"]], selected["cells"],
                    {**self.database, "host": "fixture.rds.amazonaws.com", "resource_id": "cluster-FIXTURE123",
                     "ca_path": "/private/ca.pem"}, read=lambda state: {}, probe=sql_probe)
            selected["sql"][1]["database_ref"] = "foreign"
            with self.assertRaisesRegex(ValueError, "SQL selection differs"):
                infrastructure_source.s02_sql_readback(
                    selected["sql"], [self.registry(cell) for cell in selected["cells"]], selected["cells"],
                    {**self.database, "host": "fixture.rds.amazonaws.com", "resource_id": "cluster-FIXTURE123",
                     "ca_path": "/private/ca.pem"}, read=lambda state: {}, probe=sql_probe)

    def test_sql_probe_uses_selected_iam_role_and_verified_tls_without_password_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            ca = Path(directory) / "ca.pem"
            ca.write_text("fixture-ca")
            target = {"host": "fixture.rds.amazonaws.com", "database": "cell_one", "cell": "cell_one",
                      "resource_id": "cluster-FIXTURE123", "username": "reader_one", "writer_username": "writer_one",
                      "ca_path": str(ca), "region": "us-east-1", "account": "000000000000",
                      "role": "observer", "worker_role": "worker-one", "label": "connection"}
            issued = []

            def broker(label, *arguments):
                self.assertEqual(label, "connection")
                if arguments[1] == "sts":
                    return json.dumps({"Account": "000000000000",
                                       "Arn": "arn:aws:sts::000000000000:assumed-role/observer/session"})
                self.assertEqual(arguments[1:3], ("rds", "generate-db-auth-token"))
                issued.append("fresh-token")
                return issued[-1]

            def execute(arguments, **kwargs):
                self.assertEqual(kwargs["env"]["PGSSLMODE"], "verify-full")
                self.assertEqual(kwargs["env"]["PGSSLROOTCERT"], str(ca))
                self.assertEqual(kwargs["env"]["PGPASSWORD"], "fresh-token")
                self.assertIn("read_only=on", kwargs["env"]["PGOPTIONS"])
                self.assertEqual(arguments[-4:], ["--dbname", "cell_one", "--file", "-"])
                return mock.Mock(stdout=json.dumps({"database": "cell_one", "reader": "reader_one",
                                                    "own_connect": True, "foreign_connect": False}).encode())

            with mock.patch.object(infrastructure_source.publish, "broker", side_effect=broker), \
                    mock.patch.object(infrastructure_source.subprocess, "run", side_effect=execute):
                observed = infrastructure_source.collection_result_source._read_query(
                    target, "SELECT json_build_object('database', current_database())",
                    infrastructure_source.publish.broker, infrastructure_source.subprocess.run)
            self.assertEqual(observed["database"], "cell_one")
            self.assertEqual(len(issued), 1)

    def test_worker_connects_to_own_cell_then_observes_actual_foreign_sql_denial(self):
        with tempfile.TemporaryDirectory() as directory:
            ca = Path(directory) / "ca.pem"
            ca.write_text("fixture-ca")
            target = {"host": "fixture.rds.amazonaws.com", "database": "cell_one", "cell": "cell_one",
                      "resource_id": "cluster-FIXTURE123", "username": "reader_one", "writer_username": "writer_one",
                      "ca_path": str(ca), "region": "us-east-1", "account": "000000000000",
                      "role": "observer", "worker_role": "worker-one", "label": "reader-connection"}
            role_arn = "arn:aws:iam::000000000000:role/worker-one"
            attempted = []
            issued = []

            def broker(label, *arguments):
                self.assertEqual(label, "worker-connection")
                if arguments[1] == "sts":
                    return json.dumps({"Account": "000000000000",
                                       "Arn": "arn:aws:sts::000000000000:assumed-role/worker-one/session"})
                self.assertEqual(arguments[1:3], ("rds", "generate-db-auth-token"))
                issued.append(f"iam-token-{len(issued) + 1}")
                return issued[-1]

            def execute(arguments, **kwargs):
                database = arguments[arguments.index("--dbname") + 1]
                attempted.append(database)
                self.assertEqual(kwargs["env"]["PGSSLMODE"], "verify-full")
                self.assertEqual(kwargs["env"]["PGSSLROOTCERT"], str(ca))
                self.assertEqual(kwargs["env"]["PGPASSWORD"], issued[-1])
                self.assertIn("read_only=on", kwargs["env"]["PGOPTIONS"])
                if database == "cell_one":
                    return mock.Mock(returncode=0, stdout=json.dumps({
                        "database": "cell_one", "writer": "writer_one", "backend_pid": 301,
                        "backend_start": "2026-11-10T09:00:00+00:00", "verified_tls": True}).encode(), stderr=b"")
                return mock.Mock(returncode=2, stdout=b"", stderr=b"FATAL:  42501: permission denied for database")

            result = infrastructure_source.s02_denied_connection(
                target, "cell_two", role_arn, "worker-connection", broker=broker, execute=execute)
            self.assertEqual(result["scope"], "worker-iam-foreign-database-connect-denied")
            self.assertEqual(result["worker_connection"]["backend_pid"], 301)
            self.assertEqual(attempted, ["cell_one", "cell_two"])
            self.assertEqual(issued, ["iam-token-1", "iam-token-2"])
            for response in (mock.Mock(returncode=0, stdout=b"1\n", stderr=b""),
                             mock.Mock(returncode=2, stdout=b"", stderr=b"certificate verify failed"),
                             mock.Mock(returncode=2, stdout=b"", stderr=b"FATAL:  28P01: password rejected")):
                with self.subTest(response=response), self.assertRaisesRegex(ValueError, "SQL permission denial"):
                    infrastructure_source.s02_denied_connection(
                        target, "cell_two", role_arn, "worker-connection", broker=broker,
                        execute=lambda arguments, **kwargs: (execute(arguments, **kwargs)
                                                              if "cell_one" in arguments else response))
            attempted.clear()
            with self.assertRaisesRegex(ValueError, "exact role differs"):
                infrastructure_source.s02_denied_connection(
                    target, "cell_two", role_arn, "worker-connection", broker=lambda label, *arguments:
                    json.dumps({"Account": "000000000000",
                                "Arn": "arn:aws:sts::000000000000:assumed-role/foreign/session"}), execute=execute)
            self.assertEqual(attempted, [])

    def test_separate_mode_source_reads_served_gateway_flags_and_optional_deployments(self):
        for selected_mode, flags, connector, collection in (
                ("off", ("false", "false"), False, False),
                ("connector-only", ("true", "false"), True, False),
                ("collection", ("true", "true"), True, True)):
            with self.subTest(mode=selected_mode):
                gateway = {"kubeconfig": "/private/cluster", "namespace": "gateway",
                           "deployments": [{"name": "gateway-api", "uid": "00000000-0000-4000-8000-000000000009",
                                            "container": "gateway", "image": "example.invalid/gateway@sha256:" + "a" * 64}]}
                optional = {"connector_namespace": "connector", "collection_namespace": "collector",
                            "connector_deployment": "connector-api", "collection_deployment": "worker"}
                consumer = "registered-connector-api" if connector else ""
                address = ("http://connector-api.connector.svc.cluster.local:8080/v1/profile-discovery"
                           if connector else "")
                config = {"mode": selected_mode, "gateway": gateway, "optional": optional,
                          "profile_discovery_consumer": consumer}
                gateway_object = {"metadata": {"uid": gateway["deployments"][0]["uid"], "namespace": "gateway"},
                                  "spec": {"template": {"spec": {"containers": [{"name": "gateway", "image":
                                      gateway["deployments"][0]["image"], "env": [
                                      {"name": "FEATURE_DEVLAKE_CONNECTORS_ENABLED", "value": flags[0]},
                                      {"name": "DEVLAKE_COLLECTION_ENABLED", "value": flags[1]},
                                      {"name": "CONNECTOR_PROFILE_DISCOVERY_URL", "value": address},
                                      {"name": "CONNECTOR_PROFILE_DISCOVERY_CONSUMER", "value": consumer}]}]}}}}

                def kubernetes(selection, verb, kind, name):
                    if selection["namespace"] == "gateway":
                        return gateway_object
                    enabled = connector if selection["namespace"] == "connector" else collection
                    return {"metadata": {"name": name, "namespace": selection["namespace"]}} if enabled else None

                with mock.patch.object(infrastructure_source, "s02_mode_readback",
                                       return_value={"scope": "selected-gateway-and-optional-mode-readback"}) as reader:
                    observed = infrastructure_source.collect(
                        {"source_revision": self.revision, "s02_mode": config}, self.revision, "s02-mode")
                reader.assert_called_once_with(config)
                with mock.patch.object(infrastructure_source.disabled_mode_source, "selection"):
                    source = infrastructure_source.s02_mode_readback(
                        config, read_gateway=lambda selected: {"status": "disabled" if not connector else "enabled",
                                                               "readback_sha256": "a" * 64},
                        gateway_api=kubernetes, optional_api=kubernetes)
                self.assertEqual(source["mode"], selected_mode)
                self.assertEqual(source["optional_workloads"]["connector"]["namespace_present"], connector)
                self.assertEqual(source["gateway_profile"]["CONNECTOR_PROFILE_DISCOVERY_URL"], address)
                self.assertNotIn("database", observed["observations"])
                self.assertNotIn("outcome", source)

                wrong_binding = copy.deepcopy(gateway_object)
                wrong_binding["spec"]["template"]["spec"]["containers"][0]["env"][2]["value"] = "http://169.254.169.254:8080/v1/profile-discovery"
                with mock.patch.object(infrastructure_source.disabled_mode_source, "selection"), \
                        self.assertRaisesRegex(ValueError, "profile discovery wiring"):
                    infrastructure_source.s02_mode_readback(
                        config, read_gateway=lambda selected: {"status": "disabled" if not connector else "enabled",
                                                               "readback_sha256": "a" * 64},
                        gateway_api=lambda selection, verb, kind, name: wrong_binding if selection["namespace"] == "gateway"
                        else kubernetes(selection, verb, kind, name), optional_api=kubernetes)

                drifted = copy.deepcopy(gateway_object)
                drifted["spec"]["template"]["spec"]["containers"][0]["env"][1]["value"] = "false" if collection else "true"
                with mock.patch.object(infrastructure_source.disabled_mode_source, "selection"), \
                        self.assertRaisesRegex(ValueError, "Gateway served flags"):
                    infrastructure_source.s02_mode_readback(
                        config, read_gateway=lambda selected: {"status": "disabled" if not connector else "enabled",
                                                               "readback_sha256": "a" * 64},
                        gateway_api=lambda selection, verb, kind, name: drifted if selection["namespace"] == "gateway"
                        else kubernetes(selection, verb, kind, name), optional_api=kubernetes)


    def test_snapshot_comparison_does_not_promote_absent_restart_or_renewal(self):
        cells = [self.registry(cell) for cell in self.config["cells"]]
        observed = {"scope": "independent-cell-and-worker-readback", "source_revision": self.revision,
                    "cells": cells, "pods": [
                        {**self.pod(worker["config"], worker["assignment"]),
                         "started_at": "2026-11-10T08:59:00+00:00"} for worker in self.config["workloads"]],
                    "sql": {"scope": "independent-cell-sql-and-acl-readback", "cells": [
                        {"cell_id": cell["cell_id"], "database": f"cell_{index}",
                         "state_sha256": "a" * 64,
                         "worker_denial": {"scope": "worker-iam-foreign-database-connect-denied",
                                           "foreign_database": f"cell_{1 - index}",
                                           "worker_connection": {"database": f"cell_{index}",
                                                                 "writer": f"writer_{index}",
                                                                 "backend_pid": 300 + index,
                                                                 "backend_start": "2026-11-10T08:59:00+00:00",
                                                                 "verified_tls": True}},
                         "connection": {"backend_pid": 100 + index,
                                        "backend_start": "2026-11-10T08:59:00+00:00", "verified_tls": True}}
                        for index, cell in enumerate(cells)]}}
        before = {"scope": "live-source-measurement", "phase": "active", "source_revision": self.revision,
                  "observed_at": "2026-11-10T09:00:00+00:00", "observations": {"s02": observed}}
        after = copy.deepcopy(before)
        after["observed_at"] = "2026-11-10T09:16:00+00:00"
        after["observations"]["s02"]["pods"][0].update(
            job_uid="00000000-0000-4000-8000-000000000010",
            pod_uid="00000000-0000-4000-8000-000000000011",
            started_at="2026-11-10T09:15:00+00:00")
        for sql in after["observations"]["s02"]["sql"]["cells"]:
            sql["connection"].update(backend_pid=sql["connection"]["backend_pid"] + 100,
                                     backend_start="2026-11-10T09:15:00+00:00")
            sql["worker_denial"]["worker_connection"].update(
                backend_pid=sql["worker_denial"]["worker_connection"]["backend_pid"] + 100,
                backend_start="2026-11-10T09:15:00+00:00")
        compare = infrastructure_source.s02_compare_source_snapshots
        result = compare(before, after, cells[0]["cell_id"])
        self.assertEqual(result["scope"], "s02-source-snapshot-comparison")
        self.assertEqual([result[key] for key in ("state_retained", "replacement_worker_observed",
                                                  "independent_reader_reconnected", "worker_role_reconnected")],
                         [True, True, True, True])
        self.assertNotIn("outcome", result)
        missing = copy.deepcopy(after)
        missing["observations"]["s02"]["pods"][0] = observed["pods"][0]
        self.assertFalse(compare(before, missing, cells[0]["cell_id"])["replacement_worker_observed"])
        missing = copy.deepcopy(after)
        missing["observed_at"] = "2026-11-10T09:15:00+00:00"
        self.assertFalse(compare(before, missing, cells[0]["cell_id"])["independent_reader_reconnected"])
        self.assertFalse(compare(before, missing, cells[0]["cell_id"])["worker_role_reconnected"])
        missing = copy.deepcopy(after)
        missing["observations"]["s02"]["sql"]["cells"][0]["state_sha256"] = "b" * 64
        self.assertFalse(compare(before, missing, cells[0]["cell_id"])["state_retained"])
        self.assertFalse(compare(before, missing, cells[0]["cell_id"])["worker_role_reconnected"])
        missing = copy.deepcopy(after)
        missing["observations"]["s02"]["sql"]["cells"][0]["worker_denial"]["foreign_database"] = "cell_0"
        self.assertFalse(compare(before, missing, cells[0]["cell_id"])["state_retained"])
        missing = copy.deepcopy(after)
        missing["observations"]["s02"]["sql"]["cells"][0]["worker_denial"] = {"scope": "worker-iam-foreign-database-connect-denied"}
        self.assertFalse(compare(before, missing, cells[0]["cell_id"])["state_retained"])
        with self.assertRaisesRegex(ValueError, "S02 continuity source"):
            compare(before, {**after, "observations": {}}, cells[0]["cell_id"])


if __name__ == "__main__":
    unittest.main()
