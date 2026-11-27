"""Real SQL authority, atomicity and byte-immutability checks on disposable databases.

Set DEVLAKE_POSTGRES_DSN to an isolated local PostgreSQL administrator. These
checks exercise SQL roles; AWS IAM/TLS acceptance remains in the live campaign.
"""

import base64
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path
import sys
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[4]
POC = ROOT / "modules/insights/poc/devlake"
sys.path.insert(0, str(POC))
import cell_grants
import cell_registry
import collection_result_source
import migration_receipt


def encoded(value):
    return json.dumps(value, separators=(",", ":")).encode()


@unittest.skipUnless(
    os.environ.get("DEVLAKE_POSTGRES_DSN"), "requires isolated PostgreSQL"
)
class CollectionSchemaPostgresTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg.conninfo import make_conninfo
        from psycopg import sql

        cls.pg = psycopg
        cls.sql = sql
        cls.manifest = migration_receipt.checked_manifest()
        cls.digest = hashlib.sha256(migration_receipt.SCHEMA.read_bytes()).hexdigest()
        suffix = uuid4().hex[:12]
        cls.database = "devlake_test_" + suffix
        cls.roles = {
            name: "devlake_" + name + "_" + suffix
            for name in ("migration", "writer", "reader", "foreign")
        }
        cls.admin = psycopg.connect(os.environ["DEVLAKE_POSTGRES_DSN"], autocommit=True)
        if not cls.admin.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = 'rds_iam'"
        ).fetchone():
            cls.admin.execute("CREATE ROLE rds_iam NOLOGIN")
        for role in cls.roles.values():
            cls.admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN NOINHERIT").format(sql.Identifier(role))
            )
            cls.admin.execute(
                sql.SQL("GRANT rds_iam TO {}").format(sql.Identifier(role))
            )
        cls.admin.execute(
            sql.SQL("CREATE DATABASE {} OWNER {}").format(
                sql.Identifier(cls.database), sql.Identifier(cls.roles["migration"])
            )
        )
        cls.dsns = {
            name: make_conninfo(
                os.environ["DEVLAKE_POSTGRES_DSN"], dbname=cls.database, user=role
            )
            for name, role in cls.roles.items()
        }
        cls.config = {
            "database_name": cls.database,
            "cell_id": "fixture-cell",
            "existing_db_resource_id": "cluster-FIXTURE123",
            "migration_username": cls.roles["migration"],
            "writer_db_username": cls.roles["writer"],
            "reader_db_username": cls.roles["reader"],
        }
        cls.migration_sql = (POC / "migrations/schema-v2.sql").read_text()
        for name, value in {
            "cell_id": "fixture-cell",
            "db_resource_id": "cluster-FIXTURE123",
            "manifest_sha256": cls.digest,
        }.items():
            cls.migration_sql = cls.migration_sql.replace(
                ":'" + name + "'", sql.Literal(value).as_string(cls.admin)
            )
        with psycopg.connect(cls.dsns["migration"]) as connection:
            connection.execute(cls.migration_sql)
            connection.execute(
                cell_grants.checked_roles(cls.config, cls.manifest, cls.digest)
            )

    @classmethod
    def tearDownClass(cls):
        cls.admin.execute(
            cls.sql.SQL("DROP DATABASE {} WITH (FORCE)").format(
                cls.sql.Identifier(cls.database)
            )
        )
        for role in cls.roles.values():
            cls.admin.execute(
                cls.sql.SQL("DROP ROLE {}").format(cls.sql.Identifier(role))
            )
        cls.admin.close()

    def setUp(self):
        with self.pg.connect(self.dsns["migration"]) as c:
            names = (
                self.manifest["raw"]["tables"]
                + self.manifest["tool"]
                + self.manifest["domain"]
            )
            c.execute("TRUNCATE " + ", ".join("public." + name for name in names))
            c.execute(
                "TRUNCATE devlake_meta.collection_generations, devlake_meta.collection_batch_manifests, "
                "devlake_meta.collection_checkpoints, devlake_meta.github_attempt_snapshots, "
                "devlake_meta.github_attempt_raw_snapshots CASCADE"
            )

    def test_story_tables_are_pinned_and_generation_guarded(self):
        names = ("_raw_github_api_events", "_raw_github_api_pull_request_reviews",
                 "_raw_gitlab_api_issues", "_raw_gitlab_api_issue_state_events", "_raw_gitlab_api_merge_requests",
                 "_raw_gitlab_api_merge_request_notes", "_tool_github_issue_events",
                 "_tool_github_pull_request_reviews", "_tool_gitlab_issues",
                 "_tool_gitlab_issue_labels", "_tool_gitlab_issue_assignees",
                 "_tool_gitlab_mr_labels", "_tool_gitlab_reviewers", "_tool_gitlab_assignees",
                 "_tool_gitlab_merge_requests", "_tool_gitlab_mr_notes", "_tool_gitlab_accounts",
                 "_tool_gitlab_mr_comments", "issue_labels", "pull_request_comments",
                 "pull_request_assignees", "pull_request_reviewers", "pull_request_labels")
        with self.pg.connect(self.dsns["migration"]) as migration:
            for name in names:
                self.assertIn(name, self.manifest["staging"]["generation_guards"])
                row = migration.execute(
                    "SELECT tgenabled, tgtype & 31 FROM pg_catalog.pg_trigger "
                    "WHERE tgrelid=pg_catalog.to_regclass(%s) "
                    "AND tgfoid='devlake_meta.require_current_generation()'::regprocedure",
                    ("public." + name,),
                ).fetchone()
                self.assertEqual(row, ("O", 31))
        with self.pg.connect(self.dsns["reader"]) as reader:
            for name in names:
                reader.execute(self.sql.SQL("SELECT 1 FROM public.{} LIMIT 1").format(self.sql.Identifier(name)))

    def test_registration_uses_visible_postgres_role_and_membership_catalog(self):
        roles = self.roles
        statement = cell_registry.ROLES
        for field, role in (("migration_username", roles["migration"]),
                            ("writer_username", roles["writer"]),
                            ("reader_username", roles["reader"])):
            statement = statement.replace(":'" + field + "'", self.sql.Literal(role).as_string(self.admin))
        masked = self.admin.execute(
            "SELECT rolpassword FROM pg_catalog.pg_roles WHERE rolname = %s",
            (roles["writer"],),
        ).fetchone()[0]
        self.assertEqual(masked, "********")
        self.assertEqual(self.admin.execute(statement).fetchone()[0], 3)
        self.admin.execute(self.sql.SQL("GRANT {} TO {}").format(
            self.sql.Identifier(roles["foreign"]), self.sql.Identifier(roles["writer"])))
        try:
            self.assertEqual(self.admin.execute(statement).fetchone()[0], 2)
        finally:
            self.admin.execute(self.sql.SQL("REVOKE {} FROM {}").format(
                self.sql.Identifier(roles["foreign"]), self.sql.Identifier(roles["writer"])))

    def begin(self, c, expected=0, attempt="attempt-one"):
        return c.execute(
            "SELECT devlake_meta.begin_collection('fixture-cell', %s, 'tenant-one', 'project-one', 'operation-one', %s)",
            (expected, attempt),
        ).fetchone()[0]

    def batch(self, generation=1, native=b'{ "source": "exact bytes" }'):
        key = dict(
            CellID="fixture-cell",
            TenantID="tenant-one",
            ProjectID="project-one",
            Tool="github",
            ConnectionID="connection-one",
            Scope="repo-one",
            Kind="issue",
            NativeID="42",
        )
        item = dict(
            Key=key,
            Revision="r1",
            NativeBytes=base64.b64encode(native).decode(),
            NormalizedBytes=base64.b64encode(b'{"id":"github:42"}').decode(),
            Links=None,
            PolicyVersion="p1",
            FieldMapVersion="f1",
            SchemaVersion="s1",
        )
        payload = encoded(item)
        batch_id = str(uuid4())
        manifest = encoded(
            dict(
                BatchID=batch_id,
                CellID="fixture-cell",
                Generation=generation,
                ItemDigests=[dict(Key=key, SHA256=hashlib.sha256(payload).hexdigest())],
            )
        )
        return batch_id, [payload], manifest

    def seal(self, c, batch, generation=1, checkpoints=None):
        return bytes(
            c.execute(
                "SELECT devlake_meta.seal_batch('fixture-cell', %s, %s, %s, %s, %s::jsonb)",
                (generation, *batch, json.dumps(checkpoints or [])),
            ).fetchone()[0]
        )

    def feed_batch(self, mode, binding_generation=3, collection_generation=1):
        batch_id, payloads, manifest_bytes = self.batch(generation=collection_generation)
        source = json.loads(payloads[0])["Key"]
        del source["Kind"], source["NativeID"]
        if mode:
            source.update(FeedMode=mode, BindingGeneration=binding_generation)
        source_key = encoded(source).decode()
        manifest = json.loads(manifest_bytes)
        manifest["SourceKeys"] = [source_key]
        manifest["SourceBindings"] = {
            source_key: {"id": "binding-one", "generation": binding_generation, "revision": 2}
        }
        checkpoints = [{"source_key": source_key, "expected_cursor": None, "next_cursor": "page-2"}]
        return (batch_id, payloads, encoded(manifest)), checkpoints

    def test_feed_qualified_seal_preserves_native_bytes_and_checkpoint_identity(self):
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            for index, (mode, generation) in enumerate((("", 3), ("repository.story_history.v1", 3),
                                                       ("pipeline.runs.v1", 3), ("pipeline.runs.v1", 4))):
                with self.subTest(mode=mode, binding_generation=generation):
                    self.begin(writer, index, f"attempt-{index}")
                    batch, checkpoints = self.feed_batch(mode, generation, index + 1)
                    for _ in range(2):
                        self.assertEqual(self.seal(writer, batch, generation=index + 1, checkpoints=checkpoints),
                                         hashlib.sha256(batch[2]).digest())
                    row = writer.execute(
                        "SELECT source_key, cursor_value, batch_id::text FROM devlake_meta.collection_checkpoints "
                        "WHERE cell_id='fixture-cell' AND source_key=%s", (checkpoints[0]["source_key"],)
                    ).fetchone()
                    self.assertEqual(row, (checkpoints[0]["source_key"], "page-2", batch[0]))
                    with self.pg.connect(self.dsns["reader"]) as reader:
                        row = reader.execute(
                            "SELECT manifest_payload FROM devlake_meta.collection_batch_manifests WHERE batch_id=%s",
                            (batch[0],),
                        ).fetchone()
                        self.assertEqual(bytes(row[0]), batch[2])
                        row = reader.execute(
                            "SELECT item_payload FROM devlake_meta.collection_batch_items WHERE batch_id=%s", (batch[0],)
                        ).fetchone()
                        self.assertEqual(bytes(row[0]), batch[1][0])
            self.assertEqual(writer.execute("SELECT count(*) FROM devlake_meta.collection_checkpoints").fetchone()[0], 4)

    def test_deployments_seal_for_both_providers_and_reject_unscoped_payloads(self):
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            for index, tool in enumerate(("github", "gitlab")):
                self.begin(writer, index, f"deployment-{tool}")
                base, checkpoints = self.feed_batch("repository.deployments.v1", collection_generation=index + 1)
                manifest = json.loads(base[2])
                old_key = manifest["SourceKeys"][0]
                source = json.loads(old_key)
                source["Tool"] = tool
                source_key = encoded(source).decode()
                manifest["SourceKeys"] = [source_key]
                manifest["SourceBindings"] = {source_key: manifest["SourceBindings"][old_key]}
                checkpoints[0]["source_key"] = source_key
                item = json.loads(base[1][0])
                item["Key"].update(Tool=tool, Kind="deployment_observation", NativeID="17:success:r1")
                item["FieldMapVersion"] = "repository-deployments/1"

                def packed(value):
                    payload = encoded(value)
                    doc = json.loads(encoded(manifest))
                    doc["ItemDigests"] = [dict(Key=value["Key"], SHA256=hashlib.sha256(payload).hexdigest())]
                    return (base[0], [payload], encoded(doc))

                for mutation in ({"FieldMapVersion": "wrong"}, {"NativeConnectionID": 1},
                                 {"RawDataOrigin": {}}, {"Links": [{"Relation": "inferred"}]}):
                    with self.subTest(tool=tool, mutation=mutation):
                        with self.assertRaises(self.pg.Error):
                            self.seal(writer, packed({**item, **mutation}), index + 1, checkpoints)
                valid = packed(item)
                self.assertEqual(self.seal(writer, valid, index + 1, checkpoints), hashlib.sha256(valid[2]).digest())
                with self.pg.connect(self.dsns["reader"]) as reader:
                    stored = reader.execute("SELECT item_payload FROM devlake_meta.collection_batch_items WHERE batch_id=%s", (base[0],)).fetchone()[0]
                    self.assertEqual(bytes(stored), valid[1][0])

    def test_completed_window_can_retain_only_exact_scoped_previously_sealed_items(self):
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            self.begin(writer)
            native_id = writer.execute("SELECT devlake_meta.native_connection('fixture-cell', 'tenant-one', 'project-one', 'gitlab', 'connection-one', 1)").fetchone()[0]
            batch, checkpoints = self.feed_batch("repository.story_history.v1")
            item = json.loads(batch[1][0])
            item["Key"].update(Tool="gitlab", Kind="story_issue")
            item.update(NativeConnectionID=native_id, FieldMapVersion="story-history/1",
                        RawDataOrigin={"_raw_data_table": "_raw_gitlab_api_issues", "_raw_data_id": 1,
                                       "_raw_data_params": json.dumps({"connectionId": native_id})})
            payload = encoded(item)
            manifest = json.loads(batch[2])
            old_key = manifest["SourceKeys"][0]
            source = json.loads(old_key)
            source["Tool"] = "gitlab"
            source_key = encoded(source).decode()
            manifest["SourceKeys"] = [source_key]
            manifest["SourceBindings"] = {source_key: manifest["SourceBindings"][old_key]}
            manifest["ItemDigests"] = [dict(Key=item["Key"], SHA256=hashlib.sha256(payload).hexdigest())]
            checkpoints[0]["source_key"] = source_key
            self.seal(writer, (batch[0], [payload], encoded(manifest)), checkpoints=checkpoints)
            self.begin(writer, 1, "window-complete")
            manifest.update(BatchID=str(uuid4()), Generation=2)
            checkpoints[0].update(expected_cursor="page-2", next_cursor="complete")
            # A carried record must retain the exact immutable payload and binding.
            for change in ("bytes", "binding"):
                invalid = json.loads(encoded(manifest))
                candidate = payload
                if change == "bytes":
                    candidate = encoded({**item, "Revision": "invented"})
                    invalid["ItemDigests"][0]["SHA256"] = hashlib.sha256(candidate).hexdigest()
                else:
                    invalid["SourceBindings"][source_key]["revision"] += 1
                with self.assertRaises(self.pg.Error):
                    self.seal(writer, (manifest["BatchID"], [candidate], encoded(invalid)), 2, checkpoints)
            final = (manifest["BatchID"], [payload], encoded(manifest))
            self.assertEqual(self.seal(writer, final, 2, checkpoints), hashlib.sha256(final[2]).digest())

    def test_feed_contract_upgrade_retains_legacy_batch_and_checkpoint(self):
        legacy, checkpoints = self.feed_batch("")
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            self.begin(writer)
            self.seal(writer, legacy, checkpoints=checkpoints)
        with self.pg.connect(self.dsns["migration"]) as migration:
            migration.execute("UPDATE devlake_meta.schema_receipts SET manifest_sha256=%s",
                              ("57a353db189cf9dec23a74bd2bbe19cd9414b93c5c64c68686789f925f910d9f",))
            migration.execute(self.migration_sql)
            self.assertEqual(migration.execute("SELECT manifest_sha256 FROM devlake_meta.schema_receipts").fetchone()[0], self.digest)
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            self.assertEqual(self.seal(writer, legacy, checkpoints=checkpoints), hashlib.sha256(legacy[2]).digest())
            self.begin(writer, 1, "attempt-two")
            versioned, updates = self.feed_batch("pipeline.runs.v1", collection_generation=2)
            self.seal(writer, versioned, generation=2, checkpoints=updates)
            rows = writer.execute("SELECT source_key, cursor_value FROM devlake_meta.collection_checkpoints").fetchall()
            self.assertEqual(set(rows), {(checkpoints[0]["source_key"], "page-2"), (updates[0]["source_key"], "page-2")})

    def test_feed_qualified_seal_rejects_foreign_or_invalid_identity_atomically(self):
        changes = [(field, "foreign") for field in ("CellID", "TenantID", "ProjectID", "ConnectionID", "Scope")]
        changes += [("Tool", "gitlab"), ("Tool", "jira"), ("FeedMode", "unknown.v1"), ("FeedMode", "backlog.issue_snapshot.v1"),
                    ("FeedMode", ""), ("BindingGeneration", 0), ("BindingGeneration", -1),
                    ("BindingGeneration", "3"), ("BindingGeneration", 4), ("BindingGeneration", None)]
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            self.begin(writer)
            for field, value in changes:
                with self.subTest(field=field, value=value):
                    batch, checkpoints = self.feed_batch("pipeline.runs.v1")
                    manifest = json.loads(batch[2])
                    original_key = manifest["SourceKeys"][0]
                    source = json.loads(original_key)
                    source[field] = value
                    key = encoded(source).decode()
                    manifest["SourceKeys"] = [key]
                    manifest["SourceBindings"] = {key: manifest["SourceBindings"][original_key]}
                    checkpoints[0]["source_key"] = key
                    with self.assertRaises(self.pg.Error):
                        self.seal(writer, (batch[0], batch[1], encoded(manifest)), checkpoints=checkpoints)
                    self.assertEqual(writer.execute("SELECT count(*) FROM devlake_meta.collection_checkpoints").fetchone()[0], 0)
                    with self.pg.connect(self.dsns["reader"]) as reader:
                        for table in ("collection_batch_manifests", "collection_batch_items"):
                            self.assertEqual(reader.execute("SELECT count(*) FROM devlake_meta." + table).fetchone()[0], 0)

    def test_independent_batch_read_rejects_item_missing_from_manifest(self):
        batch = self.batch()
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            self.begin(writer)
            self.seal(writer, batch)

        query = collection_result_source.QUERY.replace(
            ":'cell'", self.sql.Literal("fixture-cell").as_string(self.admin)
        ).replace(":'batch'", self.sql.Literal(batch[0]).as_string(self.admin))
        with self.pg.connect(self.dsns["reader"]) as reader:
            intact = reader.execute(query).fetchone()[0]
            self.assertEqual((intact["actual_items"], intact["manifest_items"], intact["items_intact"]),
                             (1, 1, True))
            self.assertEqual(intact["sealed_batch_count"], 1)
            self.assertEqual(intact["manifest_bytes"], len(batch[2]))
            self.assertGreaterEqual(intact["sealed_payload_bytes"], len(batch[2]) + len(batch[1][0]))
            self.assertIsNone(reader.execute(query.replace("'fixture-cell'", "'foreign-cell'")).fetchone())
            storage_query = collection_result_source.STORAGE_QUERY.replace(
                ":'cell'", self.sql.Literal("fixture-cell").as_string(self.admin)
            ).replace(":'resource'", self.sql.Literal(self.config["existing_db_resource_id"]).as_string(self.admin))
            storage = reader.execute(storage_query).fetchone()[0]
            self.assertEqual((storage["database"], storage["reader"], storage["cell_receipt"]),
                             (self.database, self.roles["reader"], True))
            self.assertGreaterEqual(storage["physical_bytes"], len(batch[2]))
            foreign = reader.execute(storage_query.replace("'fixture-cell'", "'foreign-cell'")).fetchone()[0]
            self.assertFalse(foreign["cell_receipt"])

        changed = json.loads(batch[1][0])
        changed["Key"]["NativeID"] = "different-item"
        payload = encoded(changed)
        with self.pg.connect(self.dsns["migration"]) as migration:
            item_key = migration.execute(
                "SELECT %s::jsonb::text", (json.dumps(changed["Key"]),)
            ).fetchone()[0]
            migration.execute(
                "UPDATE devlake_meta.collection_batch_items SET item_key = %s, item_payload = %s, "
                "payload_digest = %s WHERE batch_id = %s",
                (item_key, payload, hashlib.sha256(payload).digest(), batch[0]),
            )
            altered = migration.execute(query).fetchone()[0]
            self.assertEqual((altered["actual_items"], altered["manifest_items"], altered["items_intact"]),
                             (1, 1, False))
            migration.rollback()

    def test_github_attempt_snapshots_are_scoped_immutable_and_not_reader_visible(self):
        source = encoded(dict(CellID="fixture-cell", TenantID="tenant-one", ProjectID="project-one",
                              Tool="github", ConnectionID="connection-one", Scope="42")).decode()

        def item(attempt, status="completed"):
            raw = encoded({"id": 91, "run_attempt": attempt, "status": status})
            key = dict(CellID="fixture-cell", TenantID="tenant-one", ProjectID="project-one",
                       Tool="github", ConnectionID="connection-one", Scope="42",
                       Kind="cicd_pipelines", NativeID=f"github:GithubRun:connection-one:42:91:{attempt}")
            return encoded(dict(Key=key, NativeConnectionID=17,
                                RawDataOrigin={"_raw_data_table": "_raw_github_api_runs",
                                               "_raw_data_params": '{"ConnectionId":17,"Name":"42"}',
                                               "_raw_data_id": 3},
                                NativeBytes=base64.b64encode(raw).decode(),
                                NormalizedBytes=base64.b64encode(b'{"id":"github:GithubRun:17:42:91"}').decode(),
                                FieldMapVersion="github-actions-v1"))

        def raw_records(attempt, status="completed"):
            key = dict(CellID="fixture-cell", TenantID="tenant-one", ProjectID="project-one",
                       Tool="github", ConnectionID="connection-one", Scope="42")
            return encoded([
                dict(Key={**key, "Kind": "workflow_run", "NativeID": f"91:{attempt}"},
                     Revision="run-revision", Payload={"id": 91, "repository": {"id": 42},
                                                        "run_attempt": attempt, "status": status}),
                dict(Key={**key, "Kind": "workflow_job", "NativeID": f"91:{attempt}:501"},
                     Revision="job-revision", Payload={"id": 501, "run_id": 91,
                                                        "run_attempt": attempt, "status": "skipped"}),
            ])

        statement = "SELECT devlake_meta.seal_github_attempt('fixture-cell', %s, %s, 91, %s, %s::bytea, %s::bytea[])"
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            generation = self.begin(writer)
            writer.execute(statement, (generation, source, 1, raw_records(1), [item(1)]))
            writer.execute(statement, (generation, source, 1, raw_records(1), [item(1)]))
            with self.assertRaises(self.pg.Error):
                writer.execute(statement, (generation, source, 1, raw_records(1, "failure"), [item(1)]))
            with self.assertRaises(self.pg.Error):
                writer.execute(statement, (generation, source.replace('"Scope":"42"', '"Scope":"43"'),
                                           2, raw_records(2), [item(2)]))
            writer.execute(statement, (generation, source, 2, raw_records(2), [item(2)]))
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                writer.execute("SELECT item_payload FROM devlake_meta.github_attempt_snapshots")
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                writer.execute("SELECT raw_records FROM devlake_meta.github_attempt_raw_snapshots")
        with self.pg.connect(self.dsns["migration"]) as migration:
            rows = migration.execute("SELECT run_attempt, item_payload, item_sha256 FROM "
                                     "devlake_meta.github_attempt_snapshots ORDER BY run_attempt").fetchall()
            self.assertEqual([row[0] for row in rows], [1, 2])
            for attempt, payload, digest in rows:
                self.assertEqual(bytes(payload), item(attempt))
                self.assertEqual(bytes(digest), hashlib.sha256(item(attempt)).digest())
            raw_rows = migration.execute("SELECT run_attempt, raw_records, raw_sha256 FROM "
                                         "devlake_meta.github_attempt_raw_snapshots ORDER BY run_attempt").fetchall()
            self.assertEqual([row[0] for row in raw_rows], [1, 2])
            for attempt, payload, digest in raw_rows:
                self.assertEqual(bytes(payload), raw_records(attempt))
                self.assertEqual(bytes(digest), hashlib.sha256(raw_records(attempt)).digest())
        with self.pg.connect(self.dsns["reader"], autocommit=True) as reader:
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                reader.execute("SELECT item_payload FROM devlake_meta.github_attempt_snapshots")
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                reader.execute("SELECT raw_records FROM devlake_meta.github_attempt_raw_snapshots")

    def test_independent_batch_read_refuses_duplicate_manifest_identity(self):
        batch = self.batch()
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            self.begin(writer)
            self.seal(writer, batch)

        query = collection_result_source.QUERY.replace(
            ":'cell'", self.sql.Literal("fixture-cell").as_string(self.admin)
        ).replace(":'batch'", self.sql.Literal(batch[0]).as_string(self.admin))
        manifest = json.loads(batch[2])
        manifest["ItemDigests"].append(manifest["ItemDigests"][0])
        tampered = encoded(manifest)
        with self.pg.connect(self.dsns["migration"]) as migration:
            migration.execute(
                "UPDATE devlake_meta.collection_batch_manifests "
                "SET manifest_payload=%s, content_digest=%s, item_count=2 WHERE batch_id=%s",
                (tampered, hashlib.sha256(tampered).digest(), batch[0]),
            )
            observed = migration.execute(query).fetchone()[0]
            self.assertEqual((observed["actual_items"], observed["manifest_items"],
                              observed["items_intact"]), (1, 2, False))
            migration.rollback()

    def test_migration_replay_and_actual_role_boundaries(self):
        with self.pg.connect(self.dsns["migration"]) as c:
            c.execute(self.migration_sql)
            c.execute(
                cell_grants.checked_roles(self.config, self.manifest, self.digest)
            )
        with self.pg.connect(self.dsns["writer"], autocommit=True) as c:
            self.assertEqual(
                c.execute(
                    "SELECT manifest_sha256 FROM devlake_meta.schema_receipts"
                ).fetchone()[0],
                self.digest,
            )
            for statement in (
                "CREATE TABLE public.escape(id int)",
                "CREATE TEMP TABLE escape(id int)",
                "ALTER TABLE public.issues ADD COLUMN escape text",
                "DROP TABLE public.issues",
                "TRUNCATE public.issues",
                "UPDATE devlake_meta.collection_generations SET generation=99",
                "SET ROLE " + self.roles["migration"],
            ):
                with (
                    self.subTest(statement=statement),
                    self.assertRaises(self.pg.errors.InsufficientPrivilege),
                ):
                    c.execute(statement)
        with self.pg.connect(self.dsns["reader"], autocommit=True) as c:
            self.assertEqual(
                c.execute("SELECT cell_id, db_resource_id FROM devlake_meta.schema_receipts").fetchone(),
                ("fixture-cell", self.config["existing_db_resource_id"]),
            )
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                c.execute("UPDATE devlake_meta.schema_receipts SET status='retired'")
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                c.execute("SELECT count(*) FROM devlake_meta.collection_generations")
            self.assertEqual(
                c.execute("SELECT count(*) FROM public.issues").fetchone()[0], 0
            )
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                self.begin(c)
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                c.execute("INSERT INTO public.issues(id) VALUES ('x')")
        with self.assertRaises(self.pg.OperationalError):
            self.pg.connect(self.dsns["foreign"])

    def test_guards_cover_all_upstream_tables_and_new_scopes_need_no_ddl(self):
        with self.pg.connect(self.dsns["writer"], autocommit=True) as c:
            for name in (
                self.manifest["raw"]["tables"]
                + self.manifest["tool"]
                + self.manifest["domain"]
            ):
                with (
                    self.subTest(table=name),
                    self.assertRaises(self.pg.errors.InsufficientPrivilege),
                ):
                    c.execute("INSERT INTO public." + name + " DEFAULT VALUES")
            self.assertEqual(self.begin(c), 1)
            with c.transaction():
                c.execute("SELECT devlake_meta.lock_generation('fixture-cell', 1)")
                c.execute(
                    "INSERT INTO public._raw_github_api_issues(params,data) VALUES ('scope-one', %s), ('new-scope', %s)",
                    (b"first", b"second"),
                )
                c.execute(
                    "INSERT INTO public.issues(id,title) VALUES ('github:42', 'Github'), ('jira:42','Jira')"
                )
            self.assertEqual(
                c.execute("SELECT count(*) FROM public.issues").fetchone()[0], 2
            )
            self.assertEqual(self.begin(c, 1, "attempt-two"), 2)
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                c.execute("SELECT devlake_meta.lock_generation('fixture-cell', 1)")
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                c.execute(
                    "SELECT devlake_meta.begin_collection('other-cell', 0, 't','p','o','a')"
                )

    def test_seal_is_atomic_checkpointed_and_preserves_exact_bytes(self):
        batch = self.batch()
        updates = [
            {
                "source_key": "github:connection-one:repo-one",
                "expected_cursor": None,
                "next_cursor": "page-2",
            }
        ]
        with self.pg.connect(self.dsns["writer"], autocommit=True) as c:
            self.begin(c)
            digest = self.seal(c, batch, checkpoints=updates)
            self.assertEqual(digest, hashlib.sha256(batch[2]).digest())
            self.assertEqual(self.seal(c, batch, checkpoints=updates), digest)
            self.assertEqual(
                c.execute(
                    "SELECT cursor_value FROM devlake_meta.collection_checkpoints"
                ).fetchone()[0],
                "page-2",
            )
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                c.execute("INSERT INTO public.issues(id) VALUES ('late')")
            for table in (
                "collection_batch_items",
                "collection_batch_manifests",
                "collection_checkpoints",
            ):
                with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                    c.execute("DELETE FROM devlake_meta." + table)
            self.begin(c, 1, "attempt-two")
            with c.transaction():
                c.execute("SELECT devlake_meta.lock_generation('fixture-cell', 2)")
                c.execute("DELETE FROM public.issues")
            second = self.batch(2, b"changed")
            with self.assertRaises(self.pg.errors.SerializationFailure):
                self.seal(
                    c,
                    second,
                    2,
                    [
                        {
                            "source_key": updates[0]["source_key"],
                            "expected_cursor": "wrong",
                            "next_cursor": "lost",
                        }
                    ],
                )
            self.assertEqual(
                c.execute(
                    "SELECT state FROM devlake_meta.collection_generations"
                ).fetchone()[0],
                "collecting",
            )
            with self.pg.connect(self.dsns["reader"]) as reader:
                self.assertEqual(
                    reader.execute(
                        "SELECT count(*) FROM devlake_meta.collection_batch_manifests"
                    ).fetchone()[0],
                    1,
                )
            self.seal(
                c,
                second,
                2,
                [
                    {
                        "source_key": updates[0]["source_key"],
                        "expected_cursor": "page-2",
                        "next_cursor": "page-3",
                    }
                ],
            )
        with self.pg.connect(self.dsns["reader"]) as c:
            row = c.execute(
                "SELECT item_payload, native_payload, normalized_payload FROM devlake_meta.collection_batch_items WHERE batch_id=%s",
                (batch[0],),
            ).fetchone()
            self.assertEqual(
                tuple(bytes(x) for x in row),
                (batch[1][0], b'{ "source": "exact bytes" }', b'{"id":"github:42"}'),
            )
            self.assertEqual(
                c.execute(
                    "SELECT count(*) FROM devlake_meta.collection_batch_manifests"
                ).fetchone()[0],
                2,
            )

    @unittest.skipUnless(os.environ.get("DEVLAKE_S03_COLLECTION_TEST_BINARY"), "requires pinned collection test binary")
    def test_go_incremental_removal_adapter(self):
        result = subprocess.run(
            [os.environ["DEVLAKE_S03_COLLECTION_TEST_BINARY"], "-test.run=^TestPostgresIncrementalRemoval$", "-test.v"],
            env={**os.environ, "DEVLAKE_S03_WRITER_DSN": self.dsns["writer"],
                 "DEVLAKE_S03_READER_DSN": self.dsns["reader"], "DEVLAKE_S03_MANIFEST_DIGEST": self.digest},
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(os.environ.get("DEVLAKE_S03_WORKER_TEST_BINARY"), "requires pinned worker executable test binary")
    def test_go_worker_entry_point(self):
        result = subprocess.run(
            [os.environ["DEVLAKE_S03_WORKER_TEST_BINARY"], "-test.run=^TestPostgresWorkerEntryPoint$", "-test.v"],
            env={**os.environ, "DEVLAKE_S03_WRITER_DSN": self.dsns["writer"],
                 "DEVLAKE_S03_READER_DSN": self.dsns["reader"], "DEVLAKE_S03_SCHEMA_PATH": str(POC / "schema-manifest.json")},
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(os.environ.get("DEVLAKE_S03_NATIVE_WORKER_TEST_BINARY"), "requires pinned native worker test binary")
    def test_story_native_conversion(self):
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            self.begin(writer)
        result = subprocess.run(
            [os.environ["DEVLAKE_S03_NATIVE_WORKER_TEST_BINARY"], "-test.run=^TestPostgresStoryNativeConversion$", "-test.v"],
            env={**os.environ, "DEVLAKE_S03_WRITER_DSN": self.dsns["writer"]},
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(os.environ.get("DEVLAKE_S03_NATIVE_WORKER_TEST_BINARY"), "requires pinned native worker test binary")
    def test_story_source_isolation_sql(self):
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            self.begin(writer)
        result = subprocess.run(
            [os.environ["DEVLAKE_S03_NATIVE_WORKER_TEST_BINARY"], "-test.run=^TestPostgresStorySourceIsolation$", "-test.v"],
            env={**os.environ, "DEVLAKE_S03_WRITER_DSN": self.dsns["writer"], "DEVLAKE_S03_READER_DSN": self.dsns["reader"]},
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(os.environ.get("DEVLAKE_S03_NATIVE_WORKER_TEST_BINARY"), "requires pinned native worker test binary")
    def test_story_page_six_restart_checkpoint_sql(self):
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            self.begin(writer)
        result = subprocess.run(
            [os.environ["DEVLAKE_S03_NATIVE_WORKER_TEST_BINARY"], "-test.run=^TestPostgresStoryPageSixRestartCheckpoint$", "-test.v"],
            env={**os.environ, "DEVLAKE_S03_WRITER_DSN": self.dsns["writer"], "DEVLAKE_S03_READER_DSN": self.dsns["reader"]},
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(os.environ.get("DEVLAKE_S03_NATIVE_WORKER_TEST_BINARY"), "requires pinned native worker test binary")
    def test_jira_completed_pages_reach_events_and_retain_updates(self):
        from datetime import datetime
        from unittest.mock import patch

        from modules.insights.tests.test_jira_snapshot import JiraSnapshotTest

        with tempfile.TemporaryDirectory(prefix="jira-snapshots-") as directory:
            result = subprocess.run(
                [os.environ["DEVLAKE_S03_NATIVE_WORKER_TEST_BINARY"], "-test.run=^TestPostgresJiraCompletedPagesToAdmission$", "-test.v"],
                env={**os.environ, "DEVLAKE_S03_WRITER_DSN": self.dsns["writer"],
                     "DEVLAKE_S03_READER_DSN": self.dsns["reader"], "DEVLAKE_S03_SCHEMA_PATH": str(POC / "schema-manifest.json"),
                     "DEVLAKE_JIRA_EXPORT_DIR": directory},
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            exports = json.loads((Path(directory) / "jira.json").read_text())
            self.assertEqual(len(exports), 2)
            received = patch("modules.insights.tests.test_jira_snapshot.RECEIVED",
                             datetime.fromisoformat(exports[0]["end"].replace("Z", "+00:00")))
            received.start()
            self.addCleanup(received.stop)
            case = JiraSnapshotTest()
            case.setUp()
            self.addCleanup(case.doCleanups)
            for index, exported in enumerate(exports):
                source = exported["source"]
                selected = {field: source[field] for field in
                            ("CellID", "TenantID", "ProjectID", "Tool", "ConnectionID", "Scope", "FeedMode", "BindingGeneration")}
                source_key = json.dumps(selected, separators=(",", ":"))
                case.fixture.scope.update(cell_id=source["CellID"], receipt=exported["receipt"],
                                          window={"end": exported["end"]}, source_keys=[source_key],
                                          source_bindings={source_key: {"id": source["BindingID"], "generation": 1, "revision": 1}})
                body = {"generation": exported["generation"], "pages": exported["pages"]}
                admitted = case.publish(body)
                self.assertEqual(admitted.status_code, 200, admitted.text)
                self.assertEqual(case.publish(body).json(), admitted.json())
                events = case.read_events(start=exported["start"], end=exported["end"])["items"]
                expected = {("jira:100:91:issue:7", exported["updated"], "To Do"),
                            ("jira:100:91:issue:8", exported["updated"], "To Do")}
                if index == 1:
                    expected.add(("jira:100:91:issue:7", exported["latest"], "Done"))
                    self.assertEqual((events[0]["record_id"], events[0]["status"]), ("jira:100:91:issue:7", "Done"))
                self.assertEqual({(event["record_id"], event["record_revision"], event["status"]) for event in events}, expected)
                self.assertEqual(len(events), len(expected))

    @unittest.skipUnless(os.environ.get("DEVLAKE_S03_NATIVE_WORKER_TEST_BINARY"), "requires pinned native worker test binary")
    def test_provider_history(self):
        from modules.insights.tests.test_story_runtime import StoryPublicationTest

        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            self.begin(writer)
        with tempfile.TemporaryDirectory(prefix="story-history-") as directory:
            result = subprocess.run(
                [os.environ["DEVLAKE_S03_NATIVE_WORKER_TEST_BINARY"], "-test.run=^TestPostgresStoryProviderToAdmissionFixture$", "-test.v"],
                env={**os.environ, "DEVLAKE_S03_WRITER_DSN": self.dsns["writer"],
                     "DEVLAKE_S03_READER_DSN": self.dsns["reader"], "DEVLAKE_SCN01_EXPORT_DIR": directory},
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for tool, expected in (("github", ("101", "301", "201", "401", "402")),
                                   ("gitlab", ("111", "311", "211", "411", "412"))):
                with self.subTest(tool=tool):
                    exported = json.loads((Path(directory) / (tool + ".json")).read_text())
                    fixture = StoryPublicationTest()
                    fixture.setUp()
                    try:
                        source = exported["source"]
                        fixture.source = {field: source[field] for field in
                                          ("CellID", "TenantID", "ProjectID", "Tool", "ConnectionID", "Scope")}
                        fixture.scope.update(tenant_id=source["TenantID"], project_id=source["ProjectID"],
                                             cell_id=source["CellID"], receipt=exported["receipt"])
                        source_key = json.dumps(fixture.source, separators=(",", ":"))
                        fixture.scope["source_keys"] = [source_key]
                        fixture.scope["source_bindings"] = {source_key: {"id": source["BindingID"],
                                                                          "generation": 1, "revision": 1}}
                        body = {"generation": exported["generation"], "pages": exported["pages"]}
                        admitted = fixture.publish(body, tenant_id=source["TenantID"])
                        self.assertEqual(admitted.status_code, 200, admitted.text)
                        manifests = list(Path(fixture.directory.name).rglob("uploads/manifests/*.json"))
                        self.assertEqual(len(manifests), 5)
                        records = [json.loads(fixture.store.get_object(Key=json.loads(path.read_text())["objects"][0]["key"])["Body"].read())
                                   for path in manifests]
                        by_id = {record["native_id"]: record for record in records}
                        self.assertEqual(set(by_id), set(expected))
                        self.assertTrue(all(record["historical_membership"] == "unknown" and
                                            record["source_scope"] == "42" and record["source_system"] == tool
                                            for record in records))
                        self.assertEqual(by_id[expected[0]]["created_at"], "2026-10-01T00:00:00Z")
                        self.assertIn("earlier_body_unavailable", by_id[expected[0]]["gaps"])
                        self.assertEqual(by_id[expected[1]]["event_time"], "2026-10-03T00:00:00Z")
                        self.assertEqual(by_id[expected[2]]["merge_sha"], "b" * 40)
                        self.assertEqual(by_id[expected[2]]["head_sha"], "a" * 40)
                        self.assertEqual(by_id[expected[2]]["merged_at"], "2026-10-05T00:00:00Z")
                        self.assertEqual(by_id[expected[3]]["parent_native_id"], expected[2])
                        self.assertEqual(by_id[expected[4]]["parent_native_id"], expected[2])
                        if tool == "github":
                            self.assertEqual([by_id[identifier]["reviewed_sha"] for identifier in expected[-2:]], ["a" * 40] * 2)
                            self.assertEqual([by_id[identifier]["state"] for identifier in expected[-2:]],
                                             ["APPROVED", "CHANGES_REQUESTED"])
                        else:
                            self.assertIn("approval_history_unavailable", by_id[expected[2]]["gaps"])
                            self.assertIn("reviewed_commit_unavailable", by_id[expected[3]]["gaps"])
                    finally:
                        fixture.doCleanups()

    def test_payload_contract_upgrade_preserves_old_sealed_bytes(self):
        first = self.batch()
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            self.begin(writer)
            self.seal(writer, first)
        with self.pg.connect(self.dsns["migration"]) as migration:
            migration.execute("UPDATE devlake_meta.schema_receipts SET manifest_sha256=%s",
                              ("db902ed429de0cd914efe352bb192bab72bcb410b6441fef8a8e207d7554b8d6",))
            migration.execute("ALTER TABLE devlake_meta.collection_batch_manifests DROP CONSTRAINT collection_batch_manifests_item_count_check")
            migration.execute("ALTER TABLE devlake_meta.collection_batch_manifests ADD CONSTRAINT collection_batch_manifests_item_count_check CHECK (item_count BETWEEN 1 AND 100000)")
            migration.execute(self.migration_sql)
            self.assertEqual(migration.execute("SELECT manifest_sha256 FROM devlake_meta.schema_receipts").fetchone()[0], self.digest)
        with self.pg.connect(self.dsns["reader"]) as reader:
            self.assertEqual(bytes(reader.execute("SELECT item_payload FROM devlake_meta.collection_batch_items").fetchone()[0]), first[1][0])
            self.assertEqual(bytes(reader.execute("SELECT manifest_payload FROM devlake_meta.collection_batch_manifests").fetchone()[0]), first[2])
        with self.pg.connect(self.dsns["migration"], autocommit=True) as migration:
            with migration.transaction():
                migration.execute("UPDATE devlake_meta.schema_receipts SET manifest_sha256=%s", ("f" * 64,))
                with self.assertRaises(self.pg.Error):
                    with migration.transaction():
                        migration.execute(self.migration_sql)
                migration.execute("UPDATE devlake_meta.schema_receipts SET manifest_sha256=%s", (self.digest,))

    def test_non_native_removal_empty_result_and_checkpoint_recovery(self):
        first = self.batch()
        original = json.loads(first[1][0])
        source = {key: value for key, value in original["Key"].items() if key not in ("Kind", "NativeID")}
        source_key = encoded(source).decode()
        updates = [{"source_key": source_key, "expected_cursor": None, "next_cursor": "page-1"}]
        with self.pg.connect(self.dsns["writer"], autocommit=True) as writer:
            self.begin(writer)
            self.seal(writer, first, checkpoints=updates)
            self.begin(writer, 1, "attempt-two")
            removal = {**original, "RemovalReason": "policy_excluded", "Revision": "",
                       "NativeBytes": None, "NormalizedBytes": None, "Links": None}
            second_id = str(uuid4())

            def removal_batch(item):
                payload = encoded(item)
                manifest = encoded({"BatchID": second_id, "CellID": "fixture-cell", "Generation": 2,
                                    "ItemDigests": [{"Key": item["Key"], "SHA256": hashlib.sha256(payload).hexdigest()}],
                                    "SourceKeys": [source_key]})
                return second_id, [payload], manifest

            second = removal_batch(removal)
            next_updates = [{"source_key": source_key, "expected_cursor": "page-1", "next_cursor": "page-2"}]
            for invalid in ({**removal, "NativeBytes": original["NativeBytes"]},
                            {**removal, "Revision": "invented"},
                            {**removal, "RemovalReason": "assumed"}):
                with self.assertRaises(self.pg.Error):
                    self.seal(writer, removal_batch(invalid), 2, next_updates)
            with self.assertRaises(self.pg.errors.SerializationFailure):
                self.seal(writer, second, 2, [{**next_updates[0], "expected_cursor": "wrong"}])
            self.assertEqual(writer.execute("SELECT cursor_value FROM devlake_meta.collection_checkpoints").fetchone()[0], "page-1")
            with self.pg.connect(self.dsns["reader"]) as reader:
                self.assertEqual(reader.execute("SELECT count(*) FROM devlake_meta.collection_batch_manifests").fetchone()[0], 1)
            with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                with writer.transaction():
                    self.seal(writer, second, 2, next_updates)
                    raise RuntimeError("simulated crash")
            digest = self.seal(writer, second, 2, next_updates)
            self.assertEqual(self.seal(writer, second, 2, next_updates), digest)
            with self.assertRaises(self.pg.Error):
                self.seal(writer, removal_batch({**removal, "RemovalReason": "absent_in_complete_source"}), 2, next_updates)
            self.begin(writer, 2, "attempt-three")
            empty_id = str(uuid4())
            empty_manifest = {"BatchID": empty_id, "CellID": "fixture-cell", "Generation": 3,
                              "ItemDigests": [], "SourceKeys": [source_key]}
            empty = (empty_id, [], encoded(empty_manifest))
            empty_updates = [{"source_key": source_key, "expected_cursor": "page-2", "next_cursor": "page-3"}]
            with self.assertRaises(self.pg.Error):
                self.seal(writer, (empty_id, [], encoded({**empty_manifest, "SourceKeys": []})), 3, empty_updates)
            self.assertEqual(self.seal(writer, empty, 3, empty_updates), hashlib.sha256(empty[2]).digest())
            self.assertEqual(self.seal(writer, empty, 3, empty_updates), hashlib.sha256(empty[2]).digest())
            self.assertEqual(writer.execute("SELECT cursor_value FROM devlake_meta.collection_checkpoints").fetchone()[0], "page-3")
        with self.pg.connect(self.dsns["reader"]) as reader:
            before = reader.execute("SELECT item_payload FROM devlake_meta.collection_batch_items WHERE batch_id=%s", (first[0],)).fetchone()
            self.assertEqual(bytes(before[0]), first[1][0])
            removed = reader.execute("SELECT item_payload, native_payload, normalized_payload FROM devlake_meta.collection_batch_items WHERE batch_id=%s", (second_id,)).fetchone()
            self.assertEqual(tuple(bytes(value) for value in removed), (second[1][0], b"", b""))
            self.assertEqual(reader.execute("SELECT count(*) FROM devlake_meta.collection_batch_items WHERE batch_id=%s", (empty_id,)).fetchone()[0], 0)
            query = collection_result_source.QUERY.replace(
                ":'cell'", self.sql.Literal("fixture-cell").as_string(self.admin)
            ).replace(":'batch'", self.sql.Literal(empty_id).as_string(self.admin))
            intact = reader.execute(query).fetchone()[0]
            self.assertEqual((intact["actual_items"], intact["manifest_items"], intact["items_intact"]),
                             (0, 0, True))

    def test_bad_digest_duplicate_or_foreign_identity_never_seals(self):
        with self.pg.connect(self.dsns["writer"], autocommit=True) as c:
            self.begin(c)
            for variant in (
                "digest",
                "duplicate",
                "tenant",
                "link",
                "link_identity",
                "link_duplicate",
            ):
                batch_id, payloads, manifest = self.batch()
                if variant == "digest":
                    payloads[0] += b" "
                if variant == "duplicate":
                    payloads *= 2
                    m = json.loads(manifest)
                    m["ItemDigests"] *= 2
                    manifest = encoded(m)
                if variant in ("tenant", "link", "link_identity", "link_duplicate"):
                    doc = json.loads(payloads[0])
                    if variant == "tenant":
                        doc["Key"]["TenantID"] = "foreign"
                    else:
                        doc["Links"] = [
                            dict(
                                From=doc["Key"],
                                To={
                                    **doc["Key"],
                                    **(
                                        {"ProjectID": "foreign"}
                                        if variant == "link"
                                        else {"NativeID": ""}
                                        if variant == "link_identity"
                                        else {}
                                    ),
                                },
                                Relation="source-reference",
                                NativeEvidenceID="native-link",
                            )
                        ]
                    if variant == "link_duplicate":
                        doc["Links"] *= 2
                    payloads[0] = encoded(doc)
                    m = json.loads(manifest)
                    m["ItemDigests"] = [
                        dict(
                            Key=doc["Key"],
                            SHA256=hashlib.sha256(payloads[0]).hexdigest(),
                        )
                    ]
                    manifest = encoded(m)
                with self.subTest(variant=variant), self.assertRaises(self.pg.Error):
                    self.seal(c, (batch_id, payloads, manifest))
            with self.pg.connect(self.dsns["reader"]) as reader:
                self.assertEqual(
                    reader.execute(
                        "SELECT count(*) FROM devlake_meta.collection_batch_manifests"
                    ).fetchone()[0],
                    0,
                )
            with self.assertRaises(self.pg.Error):
                bounded = self.batch()
                self.seal(c, (bounded[0], [bounded[1][0]] * 100001, bounded[2]))
            c.execute("SELECT devlake_meta.cancel_collection('fixture-cell', 1)")
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                self.seal(c, self.batch())
            with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                self.begin(c)

    def test_successor_waits_for_workspace_transaction_then_fences_it(self):
        with (
            self.pg.connect(self.dsns["writer"], autocommit=True) as first,
            self.pg.connect(self.dsns["writer"], autocommit=True) as second,
        ):
            self.begin(first)
            with first.transaction():
                first.execute("SELECT devlake_meta.lock_generation('fixture-cell', 1)")
                first.execute(
                    "INSERT INTO public.issues(id,title) VALUES ('first','held')"
                )
                second.execute("SET lock_timeout = '100ms'")
                with self.assertRaises(self.pg.errors.LockNotAvailable):
                    self.begin(second, 1, "attempt-two")
            self.assertEqual(self.begin(second, 1, "attempt-two"), 2)
            with first.transaction():
                first.execute(
                    "SELECT set_config('devlake.cell_id','fixture-cell',true), set_config('devlake.generation','1',true)"
                )
                with self.assertRaises(self.pg.errors.InsufficientPrivilege):
                    first.execute("UPDATE public.issues SET title='stale'")
            self.assertEqual(
                first.execute(
                    "SELECT title FROM public.issues WHERE id='first'"
                ).fetchone()[0],
                "held",
            )


if __name__ == "__main__":
    unittest.main()
