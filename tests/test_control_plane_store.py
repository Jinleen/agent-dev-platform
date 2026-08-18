import sqlite3
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from inspect import signature
from pathlib import Path
from unittest.mock import patch

from agent_dev_platform.control_plane import migrations as migrations_module
from agent_dev_platform.control_plane.models import (
    ApprovalGrant,
    ApprovalRequest,
    Artifact,
    Attempt,
    AttemptStatus,
    Checkout,
    ContextBundle,
    ContextSource,
    Event,
    InstructionManifest,
    Lease,
    Project,
    ProjectBinding,
    ProjectCapsuleSnapshot,
    Repository,
    Run,
    TrustLevel,
    WorkItem,
    WorkItemStatus,
    Workspace,
)
from agent_dev_platform.control_plane import sqlite_store as sqlite_store_module
from agent_dev_platform.control_plane.sqlite_store import (
    FencingConflict,
    IdempotencyConflict,
    IdempotentCommandInProgress,
    LeaseConflict,
    SQLiteControlPlaneStore,
    StoreBusy,
)
from agent_dev_platform.control_plane.store import ControlPlaneStore
from agent_dev_platform.models import DevelopmentTask, Project as LegacyProject
from agent_dev_platform.sqlite_store import SQLiteStore


UTC = timezone.utc


class ControlPlaneStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = Path(self.temp_dir.name) / "state.sqlite"
        self.store = SQLiteControlPlaneStore(self.db_path, busy_timeout_ms=100)
        self.addCleanup(self.store.close)

    def _initialize(self) -> SQLiteControlPlaneStore:
        self.store.initialize()
        return self.store

    def _bundle(self) -> ContextBundle:
        return ContextBundle(
            sources=(ContextSource(source_id="repo", revision="r1", hash="source", trust=TrustLevel.TRUSTED),),
            instruction_manifest=InstructionManifest(entries=("AGENTS.md",), manifest_hash="manifest"),
            input_artifacts=(Artifact(kind="input", hash="input", uri="memory://input"),),
        )

    def _approval(self) -> ApprovalGrant:
        request = ApprovalRequest(
            principal="operator",
            action="commit",
            resource="repo:repo_1",
            task_contract_revision=1,
            repository_id="repo_1",
            base_sha="base",
            integration_tree_hash="tree",
            verification_evidence_digest="verified",
            parameters={"message": "feat: example"},
            scope=("src",),
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
        return ApprovalGrant.from_request(request)

    def test_empty_database_migrates_idempotently_with_required_tables_and_pragmas(self) -> None:
        store = self._initialize()
        first = store.schema_diagnostics()
        store.initialize()
        second = store.schema_diagnostics()

        expected = {
            "schema_migrations", "workspaces", "repositories", "projects", "project_bindings",
            "checkouts", "runs", "work_items", "context_bundles", "instruction_manifests",
            "attempts", "leases", "artifacts", "handoffs", "approval_requests",
            "approval_grants", "daemon_instances", "events", "idempotent_commands",
        }
        expected.update({"integration_results", "experiments", "learning_proposals"})
        self.assertTrue(expected.issubset(set(first["tables"])))
        self.assertEqual(first["schema_version"], second["schema_version"])
        self.assertEqual(first["migration_count"], second["migration_count"])
        self.assertEqual(first["journal_mode"], "wal")
        self.assertEqual(first["foreign_keys"], 1)
        self.assertGreater(first["busy_timeout"], 0)

    def test_integration_results_enforce_repository_foreign_key_on_fresh_schema(self) -> None:
        store = self._initialize()
        foreign_keys = store._connect().execute("PRAGMA foreign_key_list(integration_results)").fetchall()  # type: ignore[attr-defined]
        self.assertTrue(any(row[2] == "repositories" and row[3] == "repository_id" for row in foreign_keys))

    def test_migration_backfills_checkout_work_item_projection_and_uses_index(self) -> None:
        connection = sqlite3.connect(self.db_path)
        connection.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
            INSERT INTO schema_migrations(version, applied_at)
                VALUES (1, 'now'), (2, 'now'), (3, 'now'), (4, 'now'), (5, 'now'), (6, 'now');
            CREATE TABLE work_items (
                entity_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
                run_id TEXT, task_contract_id TEXT NOT NULL,
                status TEXT NOT NULL, payload_json TEXT NOT NULL
            );
            CREATE TABLE checkouts (
                entity_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
                repository_id TEXT NOT NULL, project_id TEXT,
                status TEXT NOT NULL, payload_json TEXT NOT NULL
            );
            CREATE TABLE project_capsules (
                entity_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
                project_id TEXT NOT NULL, repository_id TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE integration_result_quarantine (
                entity_id TEXT PRIMARY KEY, quarantine_reason TEXT NOT NULL
            );
            """
        )
        checkout = Checkout(
            checkout_id="checkout-valid", repository_id="repo", project_id="project",
            work_item_id="work-valid", absolute_path="/tmp/checkout-valid",
            base_sha="base",
        )
        connection.execute(
            "INSERT INTO work_items(entity_id, revision, run_id, task_contract_id, status, payload_json) "
            "VALUES ('work-valid', 0, NULL, 'contract', 'pending', '{}')"
        )
        connection.execute(
            "INSERT INTO checkouts(entity_id, revision, repository_id, project_id, status, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                checkout.checkout_id,
                checkout.revision,
                checkout.repository_id,
                checkout.project_id,
                checkout.status.value,
                json.dumps(checkout.to_dict(), sort_keys=True),
            ),
        )
        orphan_checkout = Checkout(
            checkout_id="checkout-orphan", repository_id="repo", project_id="project",
            work_item_id="work-missing", absolute_path="/tmp/checkout-orphan",
            base_sha="base",
        )
        connection.execute(
            "INSERT INTO checkouts(entity_id, revision, repository_id, project_id, status, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                orphan_checkout.checkout_id,
                orphan_checkout.revision,
                orphan_checkout.repository_id,
                orphan_checkout.project_id,
                orphan_checkout.status.value,
                json.dumps(orphan_checkout.to_dict(), sort_keys=True),
            ),
        )
        connection.execute(
            "INSERT INTO project_capsules(entity_id, revision, project_id, repository_id, payload_json) "
            "VALUES ('capsule-legacy', 1, 'project', 'repo', ?)",
            (json.dumps({"digest": "legacy-digest"}),),
        )
        connection.execute(
            "INSERT INTO checkouts(entity_id, revision, repository_id, project_id, status, payload_json) "
            "VALUES ('checkout-corrupt', 0, 'repo', 'project', 'requested', '{bad')"
        )
        connection.execute(
            "INSERT INTO project_capsules(entity_id, revision, project_id, repository_id, payload_json) "
            "VALUES ('capsule-corrupt', 1, 'project', 'repo', '{bad')"
        )
        connection.commit()

        migrations_module.apply_migrations(connection)
        migrations_module.apply_migrations(connection)

        row = connection.execute(
            "SELECT work_item_id FROM checkouts WHERE entity_id = 'checkout-valid'"
        ).fetchone()
        self.assertEqual(row[0], "work-valid")
        self.assertEqual(connection.execute(
            "SELECT work_item_id FROM checkouts WHERE entity_id = 'checkout-orphan'"
        ).fetchone()[0], "work-missing")
        self.assertEqual(connection.execute(
            "SELECT capsule_digest FROM project_capsules "
            "WHERE entity_id = 'capsule-legacy'"
        ).fetchone()[0], "legacy-digest")
        self.assertIsNone(connection.execute(
            "SELECT work_item_id FROM checkouts WHERE entity_id = 'checkout-corrupt'"
        ).fetchone()[0])
        self.assertIsNone(connection.execute(
            "SELECT capsule_digest FROM project_capsules "
            "WHERE entity_id = 'capsule-corrupt'"
        ).fetchone()[0])
        checkout_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(checkouts)")
        }
        self.assertIn("work_item_id", checkout_columns)
        capsule_columns = {
            row[1]: row for row in connection.execute("PRAGMA table_info(project_capsules)")
        }
        self.assertEqual(capsule_columns["capsule_digest"][3], 0)
        self.assertEqual(
            [row[2] for row in connection.execute(
                "PRAGMA index_info(project_capsules_identity_idx)"
            )],
            ["project_id", "repository_id", "revision", "capsule_digest", "entity_id"],
        )
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT payload_json FROM checkouts "
            "WHERE work_item_id = ? ORDER BY entity_id",
            ("work-valid",),
        ).fetchall()
        self.assertTrue(any("checkouts_work_item_idx" in str(item) for item in plan))
        self.assertFalse(any("USE TEMP B-TREE" in str(item) for item in plan))
        connection.close()

        store = SQLiteControlPlaneStore(self.db_path)
        self.addCleanup(store.close)
        diagnostics = store.schema_diagnostics()
        self.assertEqual(
            diagnostics["projection_gaps"]["checkouts"],
            {"count": 1, "sample_entity_ids": ["checkout-corrupt"]},
        )
        self.assertEqual(
            diagnostics["projection_gaps"]["project_capsules"],
            {"count": 1, "sample_entity_ids": ["capsule-corrupt"]},
        )

    def test_fresh_schema_indexes_exact_capsule_identity(self) -> None:
        store = self._initialize()
        store.save(Repository(
            name="repo", locator="git@example.com:team/repo.git",
            repository_id="repo-capsule-index",
        ))
        store.save(Project(
            repository_id="repo-capsule-index", name="project", relative_root=".",
            project_id="project-capsule-index",
        ))
        snapshot = store.save(ProjectCapsuleSnapshot(
            capsule_id="capsule-index", project_id="project-capsule-index",
            repository_id="repo-capsule-index", revision="revision-1",
            digest="digest-1", payload={"project_id": "project-capsule-index"},
        ))

        matches = store.query_page(
            ProjectCapsuleSnapshot,
            page_size=1,
            filters={
                "project_id": snapshot.project_id,
                "repository_id": snapshot.repository_id,
                "revision": snapshot.revision,
                "digest": snapshot.digest,
            },
        )

        self.assertEqual(matches, [snapshot])
        plan = store._connect().execute(  # type: ignore[attr-defined]
            "EXPLAIN QUERY PLAN SELECT payload_json FROM project_capsules "
            "WHERE project_id = ? AND repository_id = ? AND revision = ? "
            "AND capsule_digest = ? ORDER BY entity_id LIMIT 2",
            (
                snapshot.project_id,
                snapshot.repository_id,
                snapshot.revision,
                snapshot.digest,
            ),
        ).fetchall()
        self.assertTrue(
            any(
                "project_capsules_identity_idx" in str(tuple(item))
                for item in plan
            )
        )
        self.assertFalse(
            any("USE TEMP B-TREE" in str(tuple(item)) for item in plan)
        )
        capsule_columns = {
            row[1]: row
            for row in store._connect().execute(  # type: ignore[attr-defined]
                "PRAGMA table_info(project_capsules)"
            )
        }
        self.assertEqual(capsule_columns["capsule_digest"][3], 0)
        self.assertEqual(
            [row[2] for row in store._connect().execute(  # type: ignore[attr-defined]
                "PRAGMA index_info(project_capsules_identity_idx)"
            )],
            ["project_id", "repository_id", "revision", "capsule_digest", "entity_id"],
        )

    def test_fresh_schema_indexes_bounded_run_item_and_handoff_pages(self) -> None:
        store = self._initialize()
        connection = store._connect()  # type: ignore[attr-defined]

        work_item_plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT payload_json FROM work_items "
            "WHERE run_id = ? ORDER BY entity_id LIMIT 3",
            ("run-page",),
        ).fetchall()
        handoff_plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT payload_json FROM handoffs "
            "WHERE attempt_id = ? ORDER BY entity_id LIMIT 3",
            ("attempt-page",),
        ).fetchall()

        self.assertTrue(any(
            "work_items_run_idx" in str(tuple(item)) for item in work_item_plan
        ))
        self.assertFalse(any(
            "USE TEMP B-TREE" in str(tuple(item)) for item in work_item_plan
        ))
        self.assertTrue(any(
            "handoffs_attempt_idx" in str(tuple(item)) for item in handoff_plan
        ))
        self.assertFalse(any(
            "USE TEMP B-TREE" in str(tuple(item)) for item in handoff_plan
        ))

    def test_v7_upgrade_rebuilds_bounded_page_indexes(self) -> None:
        connection = sqlite3.connect(self.db_path)
        connection.executescript(
            """
            CREATE TABLE schema_migrations (
                version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL
            );
            INSERT INTO schema_migrations(version, applied_at)
                VALUES (1, 'now'), (2, 'now'), (3, 'now'), (4, 'now'),
                       (5, 'now'), (6, 'now'), (7, 'now');
            CREATE TABLE work_items (
                entity_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
                run_id TEXT, task_contract_id TEXT NOT NULL,
                status TEXT NOT NULL, payload_json TEXT NOT NULL
            );
            CREATE INDEX work_items_run_idx ON work_items(run_id);
            CREATE TABLE handoffs (
                entity_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
                attempt_id TEXT NOT NULL, status TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );
            """
        )

        migrations_module.apply_migrations(connection)

        self.assertEqual(
            [row[2] for row in connection.execute(
                "PRAGMA index_info(work_items_run_idx)"
            )],
            ["run_id", "entity_id"],
        )
        self.assertEqual(
            [row[2] for row in connection.execute(
                "PRAGMA index_info(handoffs_attempt_idx)"
            )],
            ["attempt_id", "entity_id"],
        )
        self.assertEqual(
            [row[2] for row in connection.execute(
                "PRAGMA index_info(work_items_run_status_idx)"
            )],
            ["run_id", "status", "entity_id"],
        )
        self.assertEqual(
            connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0],
            migrations_module.CURRENT_SCHEMA_VERSION,
        )
        connection.close()

    def test_legacy_integration_results_quarantines_orphans_and_preserves_valid_rows(self) -> None:
        connection = sqlite3.connect(self.db_path)
        connection.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
            INSERT INTO schema_migrations(version, applied_at) VALUES (1, 'now'), (2, 'now'), (3, 'now'), (4, 'now');
            CREATE TABLE repositories (entity_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, payload_json TEXT NOT NULL);
            CREATE TABLE integration_results (
                entity_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
                repository_id TEXT NOT NULL, status TEXT NOT NULL, payload_json TEXT NOT NULL
            );
            """
        )
        connection.execute(
            "INSERT INTO repositories(entity_id, revision, payload_json) VALUES (?, ?, ?)",
            ("repo_valid", 0, "{}"),
        )
        connection.executemany(
            "INSERT INTO integration_results(entity_id, revision, repository_id, status, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                ("integration_valid", 1, "repo_valid", "committed", '{"value":"valid"}'),
                ("integration_orphan", 2, "repo_missing", "failed", '{"value":"orphan"}'),
            ),
        )
        connection.commit()

        migrations_module.apply_migrations(connection)
        migrations_module.apply_migrations(connection)

        foreign_keys = connection.execute("PRAGMA foreign_key_list(integration_results)").fetchall()
        self.assertTrue(any(row[2] == "repositories" and row[3] == "repository_id" for row in foreign_keys))
        migrated = connection.execute(
            "SELECT entity_id, revision, repository_id, status, payload_json FROM integration_results"
        ).fetchall()
        self.assertEqual(
            migrated,
            [("integration_valid", 1, "repo_valid", "committed", '{"value":"valid"}')],
        )
        quarantined = connection.execute(
            "SELECT entity_id, revision, repository_id, status, payload_json, quarantine_reason "
            "FROM integration_result_quarantine"
        ).fetchall()
        self.assertEqual(
            quarantined,
            [
                (
                    "integration_orphan",
                    2,
                    "repo_missing",
                    "failed",
                    '{"value":"orphan"}',
                    "missing_repository",
                )
            ],
        )
        self.assertEqual(connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0], migrations_module.CURRENT_SCHEMA_VERSION)
        connection.close()

        self.store.initialize()
        self.assertEqual(
            self.store.schema_diagnostics()["migration_quarantine"],
            {
                "integration_results": {
                    "count": 1,
                    "reason_counts": {"missing_repository": 1},
                    "sample_entity_ids": ["integration_orphan"],
                }
            },
        )

    def test_legacy_projects_migrate_without_url_deduplication_or_history_fabrication(self) -> None:
        legacy = SQLiteStore(self.db_path)
        legacy.initialize()
        first = legacy.save_project(LegacyProject("legacy_1", "One", "git@example.com:same.git"))
        second = legacy.save_project(LegacyProject("legacy_2", "Two", "git@example.com:same.git"))
        task = DevelopmentTask(first.project_id, "Task", "Keep readable", "operator")
        legacy.save_task(task)
        legacy.close()

        store = self._initialize()
        store.initialize()
        repositories = store.query(Repository)
        projects = store.query(Project)

        self.assertEqual(len(repositories), 2)
        self.assertEqual({item.project_id for item in projects}, {first.project_id, second.project_id})
        self.assertEqual(len({item.repository_id for item in projects}), 2)
        self.assertEqual(store.query(Run), [])
        self.assertEqual(store.query(Attempt), [])
        self.assertEqual(store.legacy_binding(first.project_id)["status"], "unresolved")

        reopened = SQLiteStore(self.db_path)
        reopened.initialize()
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.get_task(task.task_id).description, "Keep readable")

    def test_legacy_local_path_becomes_unresolved_remote_hint(self) -> None:
        legacy = SQLiteStore(self.db_path)
        legacy.initialize()
        legacy.save_project(LegacyProject("legacy_local", "Local", "/home/dev/local-app"))
        legacy.close()

        store = self._initialize()
        repository = store.query(Repository)[0]

        self.assertEqual(repository.locator, "legacy:unresolved")
        self.assertEqual(store.get(Project, "legacy_local").repository_id, repository.repository_id)

    def test_legacy_remote_credentials_are_sanitized_during_projection(self) -> None:
        legacy = SQLiteStore(self.db_path)
        legacy.initialize()
        legacy.save_project(
            LegacyProject(
                "legacy_secret",
                "Secret",
                "https://user:password@example.test/app.git?token=hidden",
            )
        )
        legacy.close()

        store = self._initialize()
        repository = next(
            item for item in store.query(Repository) if item.name == "Secret"
        )

        self.assertEqual(repository.locator, "https://example.test/app.git")

    def test_existing_legacy_repository_locator_is_sanitized_before_export(self) -> None:
        legacy = SQLiteStore(self.db_path)
        legacy.initialize()
        legacy.save_project(
            LegacyProject("legacy_secret", "Secret", "https://example.test/app.git")
        )
        legacy.close()

        store = self._initialize()
        repository = store.query(Repository)[0]
        store.close()
        connection = sqlite3.connect(self.db_path)
        payload = repository.to_dict()
        payload["locator"] = (
            "https://user:password@example.test/app.git?token=hidden#fragment"
        )
        connection.execute(
            "UPDATE repositories SET payload_json = ? WHERE entity_id = ?",
            (json.dumps(payload, sort_keys=True, separators=(",", ":")), repository.repository_id),
        )
        connection.commit()
        connection.close()

        reopened = SQLiteControlPlaneStore(self.db_path)
        reopened.initialize()
        self.addCleanup(reopened.close)
        exported = list(reopened.iter_export_records())
        raw = repr(exported)

        self.assertNotIn("password", raw)
        self.assertNotIn("token=hidden", raw)
        repository_record = next(
            record
            for record in exported
            if record.get("entity_type") == "Repository"
        )
        self.assertEqual(
            repository_record["payload"]["locator"],
            "https://example.test/app.git",
        )

    def test_legacy_project_created_while_running_is_immediately_projected(self) -> None:
        legacy = SQLiteStore(self.db_path)
        legacy.initialize()
        self.addCleanup(legacy.close)
        store = self._initialize()

        project = legacy.save_project(
            LegacyProject("legacy_runtime", "Runtime", "git@example.com:runtime.git")
        )

        self.assertEqual(store.get(Project, project.project_id).name, project.name)
        self.assertEqual(store.legacy_binding(project.project_id)["status"], "unresolved")

    def test_legacy_project_rebind_preserves_identity_and_legacy_api(self) -> None:
        legacy = SQLiteStore(self.db_path)
        legacy.initialize()
        legacy.save_project(LegacyProject("legacy_1", "One", "git@example.com:one.git"))
        legacy.close()

        store = self._initialize()
        workspace = store.save(Workspace(name="Imported", workspace_id="workspace_1"))
        self.assertEqual(store.query(ProjectBinding), [])
        binding = store.resolve_legacy_binding("legacy_1", workspace.workspace_id, "/work/one")

        self.assertIsInstance(binding, ProjectBinding)
        self.assertEqual(binding.project_id, "legacy_1")
        self.assertEqual(store.query(ProjectBinding), [binding])
        self.assertEqual(store.get(Project, "legacy_1").project_id, "legacy_1")
        reopened = SQLiteStore(self.db_path)
        reopened.initialize()
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.get_project("legacy_1").name, "One")

    def test_transaction_commits_related_snapshots_and_rolls_back_all_on_failure(self) -> None:
        store = self._initialize()
        item = WorkItem(title="Work", task_contract_id="contract_1", work_item_id="work_1")
        attempt = Attempt(work_item_id=item.work_item_id, attempt_id="attempt_1")
        event = Event(kind="attempt.created", entity_id=attempt.attempt_id, payload={})
        with store.transaction():
            store.save(item)
            store.save(attempt)
            store.append_event(event)

        self.assertEqual(store.get(WorkItem, item.work_item_id), item)
        self.assertEqual(store.get(Attempt, attempt.attempt_id), attempt)
        self.assertEqual(store.events()[0], event)

        with self.assertRaisesRegex(RuntimeError, "injected"):
            with store.transaction():
                store.save(WorkItem(title="Rollback", task_contract_id="contract_2", work_item_id="work_2"))
                store.append_event(Event(kind="rollback", entity_id="work_2", payload={}))
                raise RuntimeError("injected")
        with self.assertRaises(KeyError):
            store.get(WorkItem, "work_2")
        self.assertEqual([entry.kind for entry in store.events()], ["attempt.created"])

    def test_nested_transaction_rollback_preserves_outer_transaction(self) -> None:
        store = self._initialize()
        outer_first = Workspace(name="Outer first", workspace_id="workspace_1")
        inner = Workspace(name="Inner", workspace_id="workspace_2")
        outer_second = Workspace(name="Outer second", workspace_id="workspace_3")

        with store.transaction():
            store.save(outer_first)
            with store.transaction() as nested:
                store.save(inner)
                nested.rollback()
            store.save(outer_second)

        self.assertEqual(store.get(Workspace, outer_first.workspace_id), outer_first)
        with self.assertRaises(KeyError):
            store.get(Workspace, inner.workspace_id)
        self.assertEqual(store.get(Workspace, outer_second.workspace_id), outer_second)

    def test_compare_and_set_allows_only_one_coordinator_revision(self) -> None:
        store = self._initialize()
        item = store.save(WorkItem(title="CAS", task_contract_id="contract_1", work_item_id="work_1"))
        first = item.transition(WorkItemStatus.READY)
        second = item.transition(WorkItemStatus.READY)

        self.assertTrue(store.compare_and_set(WorkItem, item.work_item_id, 0, first))
        self.assertFalse(store.compare_and_set(WorkItem, item.work_item_id, 0, second))
        self.assertEqual(store.get(WorkItem, item.work_item_id).revision, 1)

    def test_compare_and_set_rejects_non_monotonic_snapshot_revision(self) -> None:
        store = self._initialize()
        item = store.save(WorkItem(title="CAS", task_contract_id="contract_1", work_item_id="work_1"))
        with self.assertRaisesRegex(ValueError, r"expected_revision \+ 1"):
            store.compare_and_set(WorkItem, item.work_item_id, 0, item)
        with self.assertRaisesRegex(ValueError, r"expected_revision \+ 1"):
            store.compare_and_set(WorkItem, item.work_item_id, 0, item.transition(WorkItemStatus.READY).transition(WorkItemStatus.BLOCKED))

    def test_save_is_insert_only_and_lease_requires_fenced_lifecycle_methods(self) -> None:
        store = self._initialize()
        workspace = store.save(Workspace(name="Original", workspace_id="workspace_1"))
        with self.assertRaisesRegex(RuntimeError, "already exists"):
            store.save(Workspace(name="Stale overwrite", workspace_id=workspace.workspace_id))

        lease = Lease(
            work_item_id="work_1",
            attempt_id="attempt_1",
            context_bundle=self._bundle(),
            holder="worker",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        with self.assertRaisesRegex(TypeError, "lease lifecycle"):
            store.save(lease)
        with self.assertRaisesRegex(TypeError, "lease lifecycle"):
            store.compare_and_set(Lease, lease.lease_id, 0, lease)

    def test_idempotent_command_replays_same_payload_and_rejects_key_reuse(self) -> None:
        store = self._initialize()
        calls = 0

        def create() -> WorkItem:
            nonlocal calls
            calls += 1
            return WorkItem(title="Idempotent", task_contract_id="contract_1", work_item_id="work_1")

        first = store.execute_idempotent("command_1", "payload_a", create)
        replay = store.execute_idempotent("command_1", "payload_a", create)
        self.assertEqual(first, replay)
        self.assertEqual(calls, 1)
        with self.assertRaises(IdempotencyConflict):
            store.execute_idempotent("command_1", "payload_b", create)

    def test_artifact_hash_filter_uses_normalized_index_column(self) -> None:
        store = self._initialize()
        store.save(Artifact(kind="evidence", hash="wanted", uri="memory://wanted"))
        store.save(Artifact(kind="evidence", hash="other", uri="memory://other"))
        statements: list[str] = []
        connection = store._connect()  # type: ignore[attr-defined]
        connection.set_trace_callback(statements.append)
        self.addCleanup(connection.set_trace_callback, None)

        matches = store.query(Artifact, filters={"hash": "wanted"})

        self.assertEqual([item.hash for item in matches], ["wanted"])
        self.assertTrue(
            any("WHERE content_hash = 'wanted'" in statement for statement in statements),
            statements,
        )

    def test_staged_idempotent_value_runs_operation_outside_store_transaction(self) -> None:
        store = self._initialize()
        operation_started = threading.Event()
        release_operation = threading.Event()
        operation_finished = threading.Event()
        results: list[dict[str, bool]] = []
        calls = 0

        def operation() -> dict[str, bool]:
            nonlocal calls
            calls += 1
            self.assertEqual(int(getattr(store._transaction_state, "depth", 0)), 0)  # type: ignore[attr-defined]
            operation_started.set()
            self.assertTrue(release_operation.wait(timeout=2))
            return {"ok": True}

        def execute() -> None:
            try:
                results.append(
                    store.execute_staged_idempotent_value(
                        "command_staged",
                        "payload_staged",
                        {"action": "worker_start", "work_item_id": "work_1"},
                        operation,
                    )
                )
            finally:
                operation_finished.set()

        worker = threading.Thread(target=execute)
        worker.start()
        self.assertTrue(operation_started.wait(timeout=2))

        reader_finished = threading.Event()

        def read_store() -> None:
            store.schema_diagnostics()
            reader_finished.set()

        reader = threading.Thread(target=read_store)
        reader.start()
        self.assertTrue(reader_finished.wait(timeout=1), "staged external I/O held the Store lock")
        with self.assertRaises(IdempotentCommandInProgress):
            store.execute_staged_idempotent_value(
                "command_staged",
                "payload_staged",
                {"action": "worker_start", "work_item_id": "work_1"},
                operation,
            )

        release_operation.set()
        self.assertTrue(operation_finished.wait(timeout=2))
        worker.join(timeout=2)
        reader.join(timeout=2)
        self.assertEqual(results, [{"ok": True}])
        self.assertEqual(
            store.execute_staged_idempotent_value(
                "command_staged",
                "payload_staged",
                {"action": "worker_start", "work_item_id": "work_1"},
                operation,
            ),
            {"ok": True},
        )
        self.assertEqual(calls, 1)

    def test_staged_idempotent_value_preserves_intent_after_ambiguous_failure(self) -> None:
        store = self._initialize()
        calls = 0

        def fail_after_external_side_effect() -> dict[str, bool]:
            nonlocal calls
            calls += 1
            raise RuntimeError("provider start outcome is unknown")

        with self.assertRaisesRegex(RuntimeError, "outcome is unknown"):
            store.execute_staged_idempotent_value(
                "command_ambiguous",
                "payload_ambiguous",
                {"action": "worker_start", "work_item_id": "work_1"},
                fail_after_external_side_effect,
            )
        with self.assertRaises(IdempotentCommandInProgress):
            store.execute_staged_idempotent_value(
                "command_ambiguous",
                "payload_ambiguous",
                {"action": "worker_start", "work_item_id": "work_1"},
                fail_after_external_side_effect,
            )
        self.assertEqual(calls, 1)

    def test_concurrent_lease_claim_has_one_owner_and_revision_checked_heartbeat(self) -> None:
        store = self._initialize()
        item = store.save(WorkItem(title="Lease", task_contract_id="contract_1", work_item_id="work_1"))
        bundle = store.save(self._bundle())
        store.save(Attempt(work_item_id=item.work_item_id, attempt_id="attempt_a"))
        store.save(Attempt(work_item_id=item.work_item_id, attempt_id="attempt_b"))
        token = store.activate_daemon("daemon", "epoch_1")
        barrier = threading.Barrier(2)
        outcomes: list[str] = []

        def claim(attempt_id: str, holder: str) -> None:
            contender = SQLiteControlPlaneStore(self.db_path, busy_timeout_ms=500)
            contender.initialize()
            try:
                barrier.wait()
                lease = Lease(
                    work_item_id=item.work_item_id,
                    attempt_id=attempt_id,
                    context_bundle=bundle,
                    holder=holder,
                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                )
                contender.acquire_lease(lease, fencing_token=token)
                outcomes.append(holder)
            except LeaseConflict:
                outcomes.append("rejected")
            finally:
                contender.close()

        threads = [
            threading.Thread(target=claim, args=("attempt_a", "worker_a")),
            threading.Thread(target=claim, args=("attempt_b", "worker_b")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

        self.assertEqual(outcomes.count("rejected"), 1)
        active = store.active_lease(item.work_item_id)
        renewed = active.renew(active.expires_at + timedelta(minutes=1))
        self.assertEqual(
            store.renew_lease(renewed, expected_revision=active.revision, fencing_token=token),
            renewed,
        )
        with self.assertRaises(LeaseConflict):
            store.renew_lease(renewed, expected_revision=active.revision, fencing_token=token)

        current = store.active_lease(item.work_item_id)
        released = current.release()
        self.assertEqual(
            store.release_lease(
                released,
                expected_revision=current.revision,
                fencing_token=token,
            ),
            released,
        )
        self.assertIsNone(store.active_lease(item.work_item_id))

        replacement = Lease(
            work_item_id=item.work_item_id,
            attempt_id="attempt_a",
            context_bundle=bundle,
            holder="worker_replacement",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        self.assertEqual(store.acquire_lease(replacement, fencing_token=token), replacement)

    def test_new_daemon_fences_old_lease_attempt_and_protected_writes(self) -> None:
        store = self._initialize()
        item = store.save(WorkItem(title="Fence", task_contract_id="contract_1", work_item_id="work_1"))
        bundle = store.save(self._bundle())
        attempt = store.save(Attempt(work_item_id=item.work_item_id, attempt_id="attempt_1"))
        grant = store.save(self._approval())
        old_token = store.activate_daemon("daemon_old", "epoch_1")
        lease = store.acquire_lease(
            Lease(work_item_id=item.work_item_id, attempt_id=attempt.attempt_id, context_bundle=bundle,
                  holder="worker", expires_at=datetime.now(UTC) + timedelta(minutes=5)),
            fencing_token=old_token,
        )
        new_token = store.activate_daemon("daemon_new", "epoch_2")
        self.assertGreater(new_token, old_token)

        with self.assertRaises(FencingConflict):
            store.renew_lease(lease.renew(lease.expires_at + timedelta(minutes=1)),
                              expected_revision=lease.revision, fencing_token=old_token)
        with self.assertRaises(FencingConflict):
            store.save_fenced(attempt.transition(AttemptStatus.RUNNING), expected_revision=attempt.revision,
                              fencing_token=old_token)
        with self.assertRaises(FencingConflict):
            store.consume_approval(grant, fencing_token=old_token)

        running = attempt.transition(AttemptStatus.RUNNING)
        self.assertEqual(
            store.save_fenced(
                running,
                expected_revision=attempt.revision,
                fencing_token=new_token,
            ),
            running,
        )
        self.assertEqual(store.get(Attempt, attempt.attempt_id), running)

        consumed = store.consume_approval(grant, fencing_token=new_token)
        self.assertEqual(store.get(ApprovalGrant, grant.grant_id), consumed)
        with self.assertRaisesRegex(ValueError, "not active"):
            store.consume_approval(consumed, fencing_token=new_token)

    def test_daemon_activation_is_idempotent_only_for_current_generation(self) -> None:
        store = self._initialize()
        first = store.activate_daemon("daemon", "epoch_1")
        self.assertEqual(store.activate_daemon("daemon", "epoch_1"), first)

        restarted = store.activate_daemon("daemon", "epoch_2")
        self.assertGreater(restarted, first)
        with self.assertRaises(FencingConflict):
            store.activate_daemon("daemon", "epoch_1")

        other = store.activate_daemon("other", "epoch_2")
        self.assertGreater(other, restarted)

    def test_lease_protocol_requires_explicit_fencing_token(self) -> None:
        for method_name in ("acquire_lease", "renew_lease", "release_lease"):
            parameters = signature(getattr(ControlPlaneStore, method_name)).parameters
            self.assertIn("fencing_token", parameters)
            self.assertIs(parameters["fencing_token"].default, parameters["fencing_token"].empty)

    def test_restart_restores_typed_snapshots_and_event_order(self) -> None:
        store = self._initialize()
        workspace = store.save(Workspace(name="Restart", workspace_id="workspace_1"))
        run = store.save(Run(workspace_id=workspace.workspace_id, title="Run", run_id="run_1"))
        item = store.save(WorkItem(title="Work", task_contract_id="contract_1", work_item_id="work_1",
                                   run_id=run.run_id))
        attempt = store.save(Attempt(work_item_id=item.work_item_id, attempt_id="attempt_1"))
        artifact = store.save(Artifact(kind="patch", hash="patch", uri="content://patch"))
        grant = store.save(self._approval())
        store.append_event(Event(kind="first", entity_id=run.run_id, payload={}))
        store.append_event(Event(kind="second", entity_id=attempt.attempt_id, payload={}))
        store.close()

        reopened = SQLiteControlPlaneStore(self.db_path)
        reopened.initialize()
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.get(Run, run.run_id), run)
        self.assertEqual(reopened.get(Attempt, attempt.attempt_id), attempt)
        self.assertEqual(reopened.get(Artifact, artifact.artifact_id), artifact)
        self.assertEqual(reopened.get(ApprovalGrant, grant.grant_id), grant)
        self.assertEqual([event.kind for event in reopened.events()], ["first", "second"])

    def test_consumed_approval_round_trips_after_restart(self) -> None:
        store = self._initialize()
        grant = store.save(self._approval())
        token = store.activate_daemon("daemon", "epoch_1")
        consumed = store.consume_approval(grant, fencing_token=token)
        store.close()

        reopened = SQLiteControlPlaneStore(self.db_path)
        reopened.initialize()
        self.addCleanup(reopened.close)

        self.assertEqual(reopened.get(ApprovalGrant, grant.grant_id), consumed)

    def test_failed_migration_rolls_back_schema_and_version_together(self) -> None:
        connection = sqlite3.connect(self.db_path, isolation_level=None)
        self.addCleanup(connection.close)
        broken = "CREATE TABLE migration_probe (id INTEGER); INVALID SQL;"

        with patch.object(migrations_module, "MIGRATIONS", ((99, broken),)):
            with self.assertRaises(sqlite3.OperationalError):
                migrations_module.apply_migrations(connection)

        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        self.assertNotIn("migration_probe", tables)
        self.assertNotIn("schema_migrations", tables)

    def test_first_connect_configuration_failure_closes_connection_and_maps_busy(self) -> None:
        raw = sqlite3.connect(self.db_path)
        store = SQLiteControlPlaneStore(self.db_path)
        self.addCleanup(store.close)

        with patch.object(sqlite_store_module.sqlite3, "connect", return_value=raw):
            with patch.object(
                sqlite_store_module,
                "configure_connection",
                side_effect=sqlite3.OperationalError("database is locked"),
            ):
                with self.assertRaises(StoreBusy):
                    store.initialize()

        with self.assertRaises(sqlite3.ProgrammingError):
            raw.execute("SELECT 1")

    def test_busy_database_is_reported_and_export_redacts_machine_values(self) -> None:
        store = self._initialize()
        workspace = store.save(Workspace(name="Safe", workspace_id="workspace_1"))
        repository = store.save(
            Repository(
                name="Portable",
                locator="git@example.com:portable.git",
                repository_id="repo_1",
            )
        )
        project = store.save(
            Project(
                repository_id=repository.repository_id,
                name="Portable",
                relative_root=".",
                project_id="project_1",
            )
        )
        store.save(
            ProjectBinding(
                workspace_id=workspace.workspace_id,
                project_id=project.project_id,
                repository_id=repository.repository_id,
                absolute_path="/home/dev/secret-workdir",
                binding_id="binding_1",
            )
        )
        store.save(
            Checkout(
                repository_id=repository.repository_id,
                project_id=project.project_id,
                absolute_path="/home/dev/secret-checkout",
                base_sha="base",
                checkout_id="checkout_1",
            )
        )
        store.save(
            Artifact(
                kind="report",
                hash="artifact-hash",
                uri="memory://report",
                artifact_id="artifact_1",
                metadata={"registry_password": "artifact-secret", "portable": "drop-with-map"},
            )
        )
        request = ApprovalRequest(
            principal="operator",
            action="commit",
            resource="repo:repo_1",
            task_contract_revision=1,
            repository_id="repo_1",
            base_sha="base",
            integration_tree_hash="tree",
            verification_evidence_digest="verified",
            parameters={"authorization": "Bearer approval-secret", "message": "feat: safe"},
            scope=("src",),
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
        store.save(ApprovalGrant.from_request(request, grant_id="grant_1"))
        store.append_event(
            Event(
                kind="portable.test",
                entity_id=project.project_id,
                payload={"cwd": "~/secret-workdir", "api_key": "event-secret"},
            )
        )
        raw = sqlite3.connect(self.db_path, isolation_level=None)
        self.addCleanup(raw.close)
        raw.execute("BEGIN IMMEDIATE")
        self.addCleanup(lambda: raw.rollback() if raw.in_transaction else None)
        with self.assertRaises(StoreBusy):
            store.save(Workspace(name="Busy", workspace_id="workspace_2"))
        raw.rollback()

        records = list(store.iter_export_records())
        encoded = repr(records)
        for secret in (
            str(self.db_path),
            "/home/dev/secret-workdir",
            "/home/dev/secret-checkout",
            "artifact-secret",
            "approval-secret",
            "event-secret",
            "~/secret-workdir",
        ):
            self.assertNotIn(secret, encoded)
        self.assertIn("Safe", encoded)

        by_type = {
            record["entity_type"]: record
            for record in records
            if record["record_kind"] == "snapshot"
            and record["entity_type"] in {"ProjectBinding", "Checkout", "Artifact", "ApprovalGrant"}
        }
        self.assertNotIn("absolute_path", by_type["ProjectBinding"]["payload"])
        self.assertNotIn("absolute_path", by_type["Checkout"]["payload"])
        self.assertEqual(by_type["Artifact"]["payload"]["metadata"], {"redacted": True})
        self.assertEqual(by_type["ApprovalGrant"]["payload"]["parameters"], {"redacted": True})
        event = next(record for record in records if record["record_kind"] == "event")
        self.assertEqual(event["payload"]["payload"], {"redacted": True})


if __name__ == "__main__":
    unittest.main()
