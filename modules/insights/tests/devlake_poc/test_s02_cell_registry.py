import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


MODULE = Path(__file__).resolve().parents[2] / "poc/devlake"


class CellRegistryTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(MODULE))
        self.addCleanup(lambda: sys.path.remove(str(MODULE)))
        spec = importlib.util.spec_from_file_location("fixture_cell_registry", MODULE / "cell_registry.py")
        self.registry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.registry)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        ca = Path(directory.name) / "rds.pem"
        ca.write_text("fixture")
        self.config = {
            "account": "000000000000", "region": "us-east-1", "role": "registration-role",
            "label": "fixture-connection", "host": "gateway.cluster-abc.us-east-1.rds.amazonaws.com",
            "database": "gateway", "username": "registration_owner", "ca_path": str(ca),
            "registry_table": "fixture-agent-registry", "tenant_id": "tenant-one",
            "product_id": "product-one", "project_id": "minted-project", "cell_id": "00000000-0000-4000-8000-000000000001",
            "realm_id": "00000000-0000-4000-8000-000000000002", "realm_revision": 1,
            "database_ref": "registered-db", "role_ref": "registered-role", "object_prefix": "tenant-one/",
            "consumer": "registered-worker", "role_arn": "arn:aws:iam::000000000000:role/registered-worker",
            "audience": "private", "migration_username": "migrator", "writer_username": "writer",
            "reader_username": "reader",
        }

    def observed(self):
        return {key: self.config[key] for key in ("tenant_id", "project_id", "cell_id", "realm_id",
                                                  "realm_revision", "database_ref", "role_ref", "object_prefix",
                                                  "consumer", "audience")} | {"state": "active", "routing_revision": 1}

    def test_realm_bootstrap_never_widens_or_overwrites_existing_policy(self):
        for changes in ({"audience": "shared"}, {"realm_revision": 2}):
            reader = mock.Mock()
            with self.assertRaisesRegex(ValueError, "initial realm must be private"):
                self.registry.initialize_private_realm({**self.config, **changes}, read=reader)
            reader.assert_not_called()
        for observed in ("", json.dumps({"id": self.config["realm_id"], "revision": 1,
                                        "descriptor_digest": "foreign-policy"})):
            with self.assertRaisesRegex(ValueError, "conflicts"):
                self.registry.initialize_private_realm(self.config, read=lambda *_: observed)

    def test_registers_only_after_registered_worker_and_iam_roles_and_reads_back(self):
        calls = []

        def read(config, query):
            calls.append(query)
            if query == self.registry.ROLES:
                return "3"
            if query == self.registry.READ_CELL:
                return json.dumps(self.observed())
            return ""

        worker = mock.Mock(side_effect=lambda _: calls.append("worker"))
        self.assertEqual(self.registry.register(self.config, read=read, worker=worker), self.observed())
        self.assertEqual(calls, ["worker", self.registry.ROLES, self.registry.INSERT_CELL,
                                 self.registry.READ_CELL, "worker"])
        self.assertIn("binding.product_id = :'product_id'", self.registry.INSERT_CELL)
        self.assertIn("project.archived_at IS NULL", self.registry.READ_CELL)
        self.assertIn("realm.state = 'active'", self.registry.READ_CELL)
        self.assertIn("competing.id <> :'cell_id'", self.registry.INSERT_CELL)
        self.assertIn("competing.id <> cell.id AND competing.state = 'active'", self.registry.READ_CELL)
        self.assertNotIn("roles.rolpassword", self.registry.ROLES)
        self.assertIn("other.rolname <> 'rds_iam'", self.registry.ROLES)

    def test_conflicting_or_missing_registration_never_succeeds(self):
        for result in ("", json.dumps({**self.observed(), "consumer": "foreign-worker"}),
                       json.dumps({**self.observed(), "project_id": "foreign-project"})):
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, "readback differs"):
                self.registry.register(self.config, worker=lambda _: None,
                                       read=lambda config, query: "3" if query == self.registry.ROLES else
                                       result if query == self.registry.READ_CELL else "")
        for count in ("0", "2", "4"):
            calls = []

            def read(config, query):
                calls.append(query)
                return count

            with self.subTest(count=count), self.assertRaisesRegex(ValueError, "IAM-only"):
                self.registry.register(self.config, worker=lambda _: None, read=read)
            self.assertEqual(calls, [self.registry.ROLES])
        with self.assertRaisesRegex(ValueError, "readback differs"):
            self.registry.register(self.config, worker=lambda _: None,
                                   read=lambda config, query: "3" if query == self.registry.ROLES else "")
        with self.assertRaisesRegex(ValueError, "invalid"):
            self.registry.register({**self.config, "project_id": "unknown' OR true --"},
                                   worker=mock.Mock(), read=mock.Mock())
        with self.assertRaisesRegex(ValueError, "invalid"):
            self.registry.register({**self.config, "realm_revision": True}, worker=mock.Mock(), read=mock.Mock())

    def test_registered_worker_requires_consistent_base_readback_and_actual_role(self):
        entry = {key: {"S": value} for key, value in
                 (("agent_id", self.config["consumer"]), ("role_arn", self.config["role_arn"]),
                  ("org_id", self.config["tenant_id"]), ("status", "active"),
                  ("scope", "internal"), ("iam_role_id", "AROAEXAMPLE"))}
        def broker(label, *command):
            self.assertEqual(label, "fixture-connection")
            if command[1] == "dynamodb":
                return json.dumps({"Items": [entry]} if command[2] == "query" else {"Item": entry})
            return json.dumps({"Role": {"Arn": self.config["role_arn"], "RoleId": "AROAEXAMPLE"}})

        self.registry.registered_worker(self.config, broker=broker)
        with self.assertRaisesRegex(ValueError, "registration differs"):
            self.registry.registered_worker(self.config, broker=lambda label, *command: json.dumps(
                {"Items": [{**entry, "org_id": {"S": "foreign"}}]} if command[2] == "query" else
                {"Item": {**entry, "org_id": {"S": "foreign"}}}))
        with self.assertRaisesRegex(ValueError, "IAM role differs"):
            self.registry.registered_worker(self.config, broker=lambda label, *command: json.dumps(
                {"Items": [entry]} if command[2] == "query" else {"Item": entry} if command[2] == "get-item"
                else {"Role": {"Arn": self.config["role_arn"], "RoleId": "CHANGED"}}))

    def test_private_cli_writes_exact_receipt_and_rejects_public_output(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "selected.json"
            output = Path(directory) / "receipt.json"
            path.write_text(json.dumps(self.config))
            path.chmod(0o600)
            with mock.patch.object(self.registry, "register", return_value=self.observed()) as register:
                self.assertEqual(self.registry.main(["--config", str(path), "--output", str(output)]), 0)
                register.assert_called_once_with(self.config)
                self.assertEqual(json.loads(output.read_text()), self.observed())
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(self.registry.main(["--config", str(path), "--output", str(output)]), 1)
                    self.assertEqual(self.registry.main(["--config", str(path), "--output", str(MODULE / "receipt.json")]), 1)
                register.assert_called_once()
            delayed = Path(directory) / "delayed.json"
            with mock.patch.object(self.registry, "register_ready", return_value=self.observed()) as ready:
                self.assertEqual(self.registry.main(["--config", str(path), "--output", str(delayed),
                                                     "--wait-seconds", "4"]), 0)
                ready.assert_called_once_with(self.config, timeout=4)
                self.assertEqual(json.loads(delayed.read_text()), self.observed())

    def test_fresh_token_and_verified_tls_on_each_physical_database_connection(self):
        issued = []
        def broker(label, *command):
            if command[:3] == ("aws", "sts", "get-caller-identity"):
                return '{"Account":"000000000000","Arn":"arn:aws:sts::000000000000:assumed-role/registration-role/session"}'
            self.assertEqual(command[:3], ("aws", "rds", "generate-db-auth-token"))
            token = "token-" + str(len(issued) + 1)
            issued.append(token)
            return token

        def execute(command, **kwargs):
            self.assertEqual(command[:5], ["psql", "-X", "-w", "-A", "-t"])
            self.assertEqual(kwargs["env"]["PGSSLMODE"], "verify-full")
            self.assertEqual(kwargs["env"]["PGSSLROOTCERT"], self.config["ca_path"])
            self.assertEqual(kwargs["env"]["PGPASSWORD"], issued[-1])
            return mock.Mock(stdout=b"3\n")

        with mock.patch.dict("os.environ", {"PGPASSWORD": "untrusted", "PGHOST": "untrusted.invalid"}):
            self.assertEqual(self.registry.database(self.config, self.registry.ROLES, execute=execute, broker=broker), "3")
            self.assertEqual(self.registry.database(self.config, self.registry.ROLES, execute=execute, broker=broker), "3")
        self.assertEqual(issued, ["token-1", "token-2"])
        with self.assertRaisesRegex(ValueError, "selected registration account or exact role differs"):
            self.registry.database(self.config, self.registry.ROLES, execute=mock.Mock(),
                                   broker=lambda label, *command: '{"Account":"000000000000","Arn":"arn:aws:sts::000000000000:assumed-role/foreign/session"}')

    def test_waits_for_selected_project_and_realm_before_registering(self):
        moment = [0]
        observed = {"project_state": "pending", "archived": False,
                    "realm_active": False, "competing_cell": False}
        calls = []

        def read(config, query):
            calls.append(query)
            if query == self.registry.READ_READINESS:
                return json.dumps(observed)
            if query == self.registry.ROLES:
                return "3"
            return json.dumps(self.observed()) if query == self.registry.READ_CELL else ""

        def sleep(seconds):
            moment[0] += seconds
            if moment[0] == 2:
                observed.update(project_state="registered", realm_active=True)

        self.assertEqual(self.registry.register_ready(self.config, read=read, worker=lambda _: None,
                                                      clock=lambda: moment[0], sleep=sleep, timeout=4), self.observed())
        self.assertEqual(moment[0], 2)
        self.assertEqual(calls[:3], [self.registry.READ_READINESS] * 3)
        self.assertEqual(calls[-3:], [self.registry.ROLES, self.registry.INSERT_CELL, self.registry.READ_CELL])

    def test_missing_foreign_conflicting_or_timed_out_setup_never_inserts(self):
        state = {"project_state": "pending", "archived": False,
                 "realm_active": False, "competing_cell": False}
        for response, reason in (("", "foreign"),
                                 (json.dumps({**state, "archived": True}), "retired"),
                                 (json.dumps({**state, "competing_cell": True}), "conflicting"),
                                 (json.dumps(state), "timed out")):
            with self.subTest(reason=reason):
                moment = [0]
                calls = []

                def read(config, query):
                    calls.append(query)
                    return response

                with self.assertRaisesRegex(ValueError, reason):
                    self.registry.register_ready(self.config, read=read, worker=lambda _: None,
                                                 timeout=2, clock=lambda: moment[0],
                                                 sleep=lambda seconds: moment.__setitem__(0, moment[0] + seconds))
                self.assertTrue(all(query == self.registry.READ_READINESS for query in calls))
                if reason != "timed out":
                    self.assertEqual(len(calls), 1)
        for bad in ({**self.config, "tenant_id": "foreign' OR true --"},
                    {**self.config, "project_id": ""}):
            with self.assertRaisesRegex(ValueError, "invalid"):
                self.registry.register_ready(bad, read=mock.Mock(), worker=mock.Mock(), timeout=90)
        with self.assertRaisesRegex(ValueError, "at most 90 seconds"):
            self.registry.register_ready(self.config, read=mock.Mock(), worker=mock.Mock(), timeout=91)
        database = mock.Mock()
        with self.assertRaisesRegex(ValueError, "foreign worker"):
            self.registry.register_ready(self.config, read=database,
                                         worker=lambda config: (_ for _ in ()).throw(ValueError("foreign worker")),
                                         timeout=2)
        database.assert_not_called()


if __name__ == "__main__":
    unittest.main()
