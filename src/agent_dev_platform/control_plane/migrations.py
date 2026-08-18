"""Versioned SQLite schema and legacy-project backfill for the control plane."""

from __future__ import annotations

import hashlib
import json
import sqlite3

from .models import Project, Repository, sanitize_repository_locator, utc_now


MIGRATION_1 = """
CREATE TABLE IF NOT EXISTS workspaces (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS repositories (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    repository_id TEXT NOT NULL REFERENCES repositories(entity_id),
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS projects_repository_idx ON projects(repository_id);
CREATE TABLE IF NOT EXISTS project_bindings (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    workspace_id TEXT REFERENCES workspaces(entity_id),
    project_id TEXT NOT NULL REFERENCES projects(entity_id),
    repository_id TEXT NOT NULL REFERENCES repositories(entity_id),
    absolute_path TEXT,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS project_bindings_project_idx ON project_bindings(project_id);
CREATE TABLE IF NOT EXISTS legacy_project_bindings (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    project_id TEXT NOT NULL UNIQUE REFERENCES projects(entity_id),
    repository_id TEXT NOT NULL REFERENCES repositories(entity_id),
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checkouts (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    repository_id TEXT NOT NULL REFERENCES repositories(entity_id),
    project_id TEXT REFERENCES projects(entity_id),
    work_item_id TEXT,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS checkouts_work_item_idx
    ON checkouts(work_item_id, entity_id);
CREATE TABLE IF NOT EXISTS runs (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    workspace_id TEXT NOT NULL REFERENCES workspaces(entity_id),
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_contracts (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    repository_id TEXT NOT NULL REFERENCES repositories(entity_id),
    project_id TEXT NOT NULL REFERENCES projects(entity_id),
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS work_items (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    run_id TEXT REFERENCES runs(entity_id),
    task_contract_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS work_items_run_idx ON work_items(run_id, entity_id);
CREATE INDEX IF NOT EXISTS work_items_run_status_idx ON work_items(run_id, status, entity_id);
CREATE TABLE IF NOT EXISTS instruction_manifests (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS context_bundles (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    work_item_id TEXT NOT NULL REFERENCES work_items(entity_id),
    status TEXT NOT NULL,
    fencing_token INTEGER,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS attempts_work_item_idx ON attempts(work_item_id);
CREATE TABLE IF NOT EXISTS leases (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    work_item_id TEXT NOT NULL REFERENCES work_items(entity_id),
    attempt_id TEXT NOT NULL REFERENCES attempts(entity_id),
    context_bundle_id TEXT NOT NULL REFERENCES context_bundles(entity_id),
    holder TEXT NOT NULL,
    status TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    fencing_token INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS leases_one_active_per_work_item
    ON leases(work_item_id) WHERE status = 'active';
CREATE TABLE IF NOT EXISTS artifacts (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS artifacts_hash_idx ON artifacts(content_hash);
CREATE TABLE IF NOT EXISTS handoffs (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    attempt_id TEXT NOT NULL REFERENCES attempts(entity_id),
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS handoffs_attempt_idx
    ON handoffs(attempt_id, entity_id);
CREATE TABLE IF NOT EXISTS integration_results (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    repository_id TEXT NOT NULL REFERENCES repositories(entity_id),
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS integration_results_status_idx ON integration_results(status);
CREATE INDEX IF NOT EXISTS integration_results_repository_idx ON integration_results(repository_id);
CREATE TABLE IF NOT EXISTS experiments (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS learning_proposals (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    owner_scope TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS learning_proposals_owner_idx ON learning_proposals(owner_scope, owner_id);
CREATE TABLE IF NOT EXISTS approval_requests (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    repository_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approval_grants (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    repository_id TEXT NOT NULL,
    status TEXT NOT NULL,
    fencing_token INTEGER,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daemon_instances (
    activation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id TEXT NOT NULL,
    epoch TEXT NOT NULL,
    fencing_token INTEGER NOT NULL UNIQUE,
    active INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(instance_id, epoch)
);
CREATE UNIQUE INDEX IF NOT EXISTS daemon_one_active ON daemon_instances(active) WHERE active = 1;
CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    entity_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_entity_idx ON events(entity_id, sequence);
CREATE TABLE IF NOT EXISTS idempotent_commands (
    command_id TEXT PRIMARY KEY,
    payload_digest TEXT NOT NULL,
    result_type TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

MIGRATION_2 = """
-- U7 durable integration, experiment and learning projections are created in
-- MIGRATION_1 for fresh databases; this marker makes the schema evolution
-- explicit for databases created before U7.
CREATE TABLE IF NOT EXISTS integration_results (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    repository_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS experiments (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS learning_proposals (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    owner_scope TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS integration_results_status_idx ON integration_results(status);
CREATE INDEX IF NOT EXISTS learning_proposals_owner_idx ON learning_proposals(owner_scope, owner_id);
"""

MIGRATION_3 = """
CREATE TABLE IF NOT EXISTS project_capsules (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(entity_id),
    repository_id TEXT NOT NULL REFERENCES repositories(entity_id),
    capsule_digest TEXT,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS project_capsules_identity_idx
    ON project_capsules(
        project_id, repository_id, revision, capsule_digest, entity_id
    );
"""

MIGRATION_4 = """
CREATE TABLE IF NOT EXISTS provider_execution_identities (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(entity_id),
    provider_name TEXT NOT NULL,
    daemon_epoch TEXT NOT NULL,
    fencing_token INTEGER NOT NULL,
    provider_state TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS provider_execution_attempt_idx
    ON provider_execution_identities(attempt_id);
CREATE INDEX IF NOT EXISTS provider_execution_state_idx
    ON provider_execution_identities(provider_state);
"""

# The original U7 migration created ``integration_results`` without a
# repository foreign key for databases that had already passed schema version
# 1.  Keep the marker separate so the Python migration step can rebuild that
# table safely (SQLite cannot add a foreign key with ALTER TABLE).
MIGRATION_5 = ""

MIGRATION_6 = """
CREATE TABLE IF NOT EXISTS integration_result_quarantine (
    entity_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    repository_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    quarantine_reason TEXT NOT NULL,
    quarantined_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS integration_result_quarantine_reason_idx
    ON integration_result_quarantine(quarantine_reason);
"""

# Normalized projections used by bounded recovery and canonical-context reads.
# Columns are added conditionally in Python so fresh databases, which already
# receive them in MIGRATION_1/MIGRATION_3, share the same version marker.
MIGRATION_7 = ""

# Cover stable entity ordering for bounded collection pages.
MIGRATION_8 = ""
MIGRATION_9 = ""

MIGRATIONS = (
    (1, MIGRATION_1),
    (2, MIGRATION_2),
    (3, MIGRATION_3),
    (4, MIGRATION_4),
    (5, MIGRATION_5),
    (6, MIGRATION_6),
    (7, MIGRATION_7),
    (8, MIGRATION_8),
    (9, MIGRATION_9),
)
CURRENT_SCHEMA_VERSION = MIGRATIONS[-1][0]


def configure_connection(connection: sqlite3.Connection, *, busy_timeout_ms: int) -> None:
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    # WAL plus FULL synchronous is the safest practical local SQLite profile:
    # a committed transaction is not acknowledged until its WAL frames are
    # flushed. Deployments on network filesystems are rejected separately;
    # this setting cannot repair weak remote fsync semantics.
    connection.execute("PRAGMA synchronous = FULL")
    connection.execute(f"PRAGMA busy_timeout = {max(1, int(busy_timeout_ms))}")


def apply_migrations(
    connection: sqlite3.Connection,
    *,
    legacy_project_id: str | None = None,
) -> None:
    owns_transaction = not connection.in_transaction
    savepoint = "control_plane_schema_migrations"
    savepoint_started = False
    try:
        if owns_transaction:
            connection.execute("BEGIN IMMEDIATE")
        else:
            connection.execute(f"SAVEPOINT {savepoint}")
            savepoint_started = True
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )
        for version, migration in MIGRATIONS:
            applied = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?", (version,)
            ).fetchone()
            if applied is not None:
                continue
            for statement in _migration_statements(migration):
                connection.execute(statement)
            if version == 7:
                _ensure_query_projections(connection)
            if version == 8:
                _ensure_pagination_indexes(connection)
            if version == 9:
                _ensure_dag_indexes(connection)
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, utc_now().isoformat()),
            )
        _ensure_integration_result_foreign_key(connection)
        _sync_legacy_projects(connection, project_id=legacy_project_id)
        _sanitize_repository_locators(connection)
        if owns_transaction:
            connection.commit()
        else:
            connection.execute(f"RELEASE SAVEPOINT {savepoint}")
    except BaseException:
        if owns_transaction:
            if connection.in_transaction:
                connection.rollback()
        elif savepoint_started:
            connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            connection.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def _migration_statements(script: str) -> tuple[str, ...]:
    statements: list[str] = []
    pending: list[str] = []
    for character in script:
        pending.append(character)
        candidate = "".join(pending).strip()
        if character == ";" and candidate and sqlite3.complete_statement(candidate):
            statements.append(candidate)
            pending.clear()
    if "".join(pending).strip():
        raise ValueError("migration contains an incomplete SQL statement")
    return tuple(statements)


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def _column_exists(
    connection: sqlite3.Connection, table: str, column: str
) -> bool:
    return any(
        str(row[1]) == column
        for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
    )


def _ensure_query_projections(connection: sqlite3.Connection) -> None:
    if _table_exists(connection, "checkouts"):
        if not _column_exists(connection, "checkouts", "work_item_id"):
            connection.execute(
                "ALTER TABLE checkouts ADD COLUMN work_item_id TEXT"
            )
        connection.execute(
            """
            UPDATE checkouts
            SET work_item_id = json_extract(payload_json, '$.work_item_id')
            WHERE work_item_id IS NULL
              AND CASE WHEN json_valid(payload_json)
                  THEN json_type(payload_json, '$.work_item_id')
                  ELSE NULL
              END = 'text'
            """
        )
        connection.execute("DROP INDEX IF EXISTS checkouts_work_item_idx")
        connection.execute(
            "CREATE INDEX checkouts_work_item_idx "
            "ON checkouts(work_item_id, entity_id)"
        )
    if _table_exists(connection, "project_capsules"):
        if not _column_exists(connection, "project_capsules", "capsule_digest"):
            connection.execute(
                "ALTER TABLE project_capsules ADD COLUMN capsule_digest TEXT"
            )
        connection.execute(
            """
            UPDATE project_capsules
            SET capsule_digest = json_extract(payload_json, '$.digest')
            WHERE capsule_digest IS NULL
              AND CASE WHEN json_valid(payload_json)
                  THEN json_type(payload_json, '$.digest')
                  ELSE NULL
              END = 'text'
            """
        )
        connection.execute("DROP INDEX IF EXISTS project_capsules_project_idx")
        connection.execute("DROP INDEX IF EXISTS project_capsules_identity_idx")
        connection.execute(
            "CREATE INDEX project_capsules_identity_idx ON project_capsules("
            "project_id, repository_id, revision, capsule_digest, entity_id)"
        )


def _ensure_pagination_indexes(connection: sqlite3.Connection) -> None:
    if _table_exists(connection, "work_items"):
        connection.execute("DROP INDEX IF EXISTS work_items_run_idx")
        connection.execute(
            "CREATE INDEX work_items_run_idx ON work_items(run_id, entity_id)"
        )
    if _table_exists(connection, "handoffs"):
        connection.execute("DROP INDEX IF EXISTS handoffs_attempt_idx")
        connection.execute(
            "CREATE INDEX handoffs_attempt_idx ON handoffs(attempt_id, entity_id)"
        )


def _ensure_dag_indexes(connection: sqlite3.Connection) -> None:
    if _table_exists(connection, "work_items"):
        connection.execute("DROP INDEX IF EXISTS work_items_run_status_idx")
        connection.execute(
            "CREATE INDEX work_items_run_status_idx "
            "ON work_items(run_id, status, entity_id)"
        )


def _ensure_integration_result_foreign_key(connection: sqlite3.Connection) -> None:
    """Make fresh and pre-U8 schemas enforce repository ownership equally."""
    if not _table_exists(connection, "integration_results"):
        return
    foreign_keys = connection.execute("PRAGMA foreign_key_list(integration_results)").fetchall()
    if any(str(row[2]) == "repositories" and str(row[3]) == "repository_id" for row in foreign_keys):
        return
    connection.execute("ALTER TABLE integration_results RENAME TO integration_results_legacy")
    connection.execute(
        """
        CREATE TABLE integration_results (
            entity_id TEXT PRIMARY KEY,
            revision INTEGER NOT NULL,
            repository_id TEXT NOT NULL REFERENCES repositories(entity_id),
            status TEXT NOT NULL,
            payload_json TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        INSERT INTO integration_results (entity_id, revision, repository_id, status, payload_json)
        SELECT legacy.entity_id, legacy.revision, legacy.repository_id, legacy.status, legacy.payload_json
        FROM integration_results_legacy AS legacy
        INNER JOIN repositories AS repository
            ON repository.entity_id = legacy.repository_id
        """
    )
    connection.execute(
        """
        INSERT INTO integration_result_quarantine (
            entity_id, revision, repository_id, status, payload_json,
            quarantine_reason, quarantined_at
        )
        SELECT legacy.entity_id, legacy.revision, legacy.repository_id,
               legacy.status, legacy.payload_json, 'missing_repository', ?
        FROM integration_results_legacy AS legacy
        LEFT JOIN repositories AS repository
            ON repository.entity_id = legacy.repository_id
        WHERE repository.entity_id IS NULL
        """,
        (utc_now().isoformat(),),
    )
    connection.execute("DROP TABLE integration_results_legacy")
    connection.execute("CREATE INDEX IF NOT EXISTS integration_results_status_idx ON integration_results(status)")
    connection.execute("CREATE INDEX IF NOT EXISTS integration_results_repository_idx ON integration_results(repository_id)")


def _sync_legacy_projects(
    connection: sqlite3.Connection,
    *,
    project_id: str | None = None,
) -> None:
    """Backfill each legacy Project into a distinct unresolved repository graph."""

    if not _table_exists(connection, "entities"):
        return
    if project_id is None:
        rows = connection.execute(
            "SELECT entity_id, payload FROM entities WHERE kind = 'project' ORDER BY entity_id"
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT entity_id, payload FROM entities WHERE kind = 'project' AND entity_id = ?",
            (project_id,),
        ).fetchall()
    now = utc_now()
    for project_id, raw_payload in rows:
        payload = json.loads(raw_payload)
        suffix = hashlib.sha256(str(project_id).encode("utf-8")).hexdigest()[:16]
        repository_id = f"legacy_repo_{suffix}"
        binding_id = f"legacy_binding_{suffix}"
        name = str(payload.get("name") or project_id)
        repository = Repository(
            name=name,
            locator=_legacy_remote_hint(payload.get("repo_url")),
            repository_id=repository_id,
            default_branch=str(payload.get("default_branch") or "main"),
            created_at=now,
        )
        project = Project(
            repository_id=repository_id,
            name=name,
            relative_root=".",
            project_id=str(project_id),
        )
        unresolved = {
            "binding_id": binding_id,
            "workspace_id": None,
            "project_id": project_id,
            "repository_id": repository_id,
            "absolute_path": None,
            "status": "unresolved",
            "revision": 0,
        }
        connection.execute(
            "INSERT OR IGNORE INTO repositories (entity_id, revision, payload_json) VALUES (?, 0, ?)",
            (repository_id, json.dumps(repository.to_dict(), sort_keys=True)),
        )
        connection.execute(
            "INSERT OR IGNORE INTO projects (entity_id, revision, repository_id, payload_json) VALUES (?, 0, ?, ?)",
            (project_id, repository_id, json.dumps(project.to_dict(), sort_keys=True)),
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO legacy_project_bindings
                (entity_id, revision, project_id, repository_id, status, payload_json)
            VALUES (?, 0, ?, ?, 'unresolved', ?)
            """,
            (binding_id, project_id, repository_id, json.dumps(unresolved, sort_keys=True)),
        )


def _legacy_remote_hint(value: object) -> str:
    raw = str(value or "").strip()
    return sanitize_repository_locator(raw) or "legacy:unresolved"


def _sanitize_repository_locators(connection: sqlite3.Connection) -> None:
    if not _table_exists(connection, "repositories"):
        return
    rows = connection.execute(
        "SELECT entity_id, payload_json FROM repositories ORDER BY entity_id"
    ).fetchall()
    for entity_id, raw_payload in rows:
        payload = json.loads(raw_payload)
        current = str(payload.get("locator") or "")
        sanitized = sanitize_repository_locator(current) or "legacy:unresolved"
        if sanitized == current:
            continue
        payload["locator"] = sanitized
        connection.execute(
            "UPDATE repositories SET payload_json = ? WHERE entity_id = ?",
            (json.dumps(payload, sort_keys=True, separators=(",", ":")), entity_id),
        )


__all__ = ["CURRENT_SCHEMA_VERSION", "apply_migrations", "configure_connection"]
