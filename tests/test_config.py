import tempfile
import unittest
from pathlib import Path

from agent_dev_platform.config import Settings, load_settings


class ConfigTests(unittest.TestCase):
    def test_load_settings_uses_defaults_and_env_overrides(self) -> None:
        settings = load_settings(
            {
                "AGENT_DEV_DB_PATH": "/tmp/state.sqlite",
                "AGENT_DEV_HTTP_HOST": "127.0.0.1",
                "AGENT_DEV_HTTP_PORT": "9000",
                "AGENT_DEV_SCRIPTS_DIR": "/opt/runner",
            }
        )

        self.assertEqual(settings.db_path, "/tmp/state.sqlite")
        self.assertEqual(settings.http_host, "127.0.0.1")
        self.assertEqual(settings.http_port, 9000)
        self.assertEqual(settings.scripts_dir, "/opt/runner")
        self.assertTrue(settings.data_dir)
        self.assertTrue(settings.token_path)
        self.assertTrue(settings.checkout_root)
        self.assertTrue(settings.artifact_root)
        self.assertEqual(settings.maintenance_interval_seconds, 1.0)
        self.assertEqual(settings.db_path, "/tmp/state.sqlite")

    def test_load_settings_reads_maintenance_safety_limits(self) -> None:
        settings = load_settings({
            "AGENT_DEV_MAINTENANCE_INTERVAL_SECONDS": "0.25",
            "AGENT_DEV_INTEGRATION_LOCK_TIMEOUT_SECONDS": "7.5",
            "AGENT_DEV_ARTIFACT_LOCK_TIMEOUT_SECONDS": "8.5",
            "AGENT_DEV_MAINTENANCE_STOP_TIMEOUT_SECONDS": "2.5",
        })
        self.assertEqual(settings.maintenance_interval_seconds, 0.25)
        self.assertEqual(settings.integration_lock_timeout_seconds, 7.5)
        self.assertEqual(settings.artifact_lock_timeout_seconds, 8.5)
        self.assertEqual(settings.maintenance_stop_timeout_seconds, 2.5)

    def test_load_settings_wires_directory_discovery_budgets(self) -> None:
        settings = load_settings({
            "AGENT_DEV_DISCOVERY_MAX_DIRECTORIES": "321",
            "AGENT_DEV_DISCOVERY_MAX_ENTRIES": "654",
        })

        self.assertEqual(settings.discovery_max_directories, 321)
        self.assertEqual(settings.discovery_max_entries, 654)

    def test_default_database_path_is_expanded_under_configured_data_dir(self) -> None:
        settings = load_settings({"AGENT_DEV_DATA_DIR": "/tmp/agent-dev-data"})
        self.assertEqual(settings.db_path, "/tmp/agent-dev-data/state.sqlite")

    def test_invalid_maintenance_safety_limits_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "finite positive"):
            load_settings({"AGENT_DEV_MAINTENANCE_INTERVAL_SECONDS": "inf"})

    def test_trusted_operators_are_parsed_without_empty_principals(self) -> None:
        settings = load_settings({"AGENT_DEV_TRUSTED_OPERATORS": " alice, ,bob "})
        self.assertEqual(settings.trusted_operators, ("alice", "bob"))

    def test_direct_settings_construction_normalizes_all_persisted_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            settings = Settings(
                db_path="~/.agent-dev-platform/state.sqlite",
                scripts_dir="scripts/remote",
                http_host="127.0.0.1",
                http_port=8080,
                data_dir=str(data_dir),
                token_path="~/.agent-dev-platform/token",
                endpoint_path="~/.agent-dev-platform/endpoint.json",
                daemon_lock_path="~/.agent-dev-platform/daemon.lock",
                checkout_root="~/.agent-dev-platform/checkouts",
                artifact_root="~/.agent-dev-platform/artifacts",
                capability_report_path="~/.agent-dev-platform/codex-capabilities.json",
            )
            self.assertEqual(settings.db_path, str(data_dir / "state.sqlite"))
            self.assertEqual(settings.token_path, str(data_dir / "token"))
            self.assertEqual(settings.endpoint_path, str(data_dir / "endpoint.json"))
            self.assertEqual(settings.capability_report_path, str(data_dir / "codex-capabilities.json"))

    def test_direct_settings_preserves_sqlite_memory_uris(self) -> None:
        settings = Settings(
            db_path=":memory:", scripts_dir="scripts/remote", http_host="127.0.0.1", http_port=8080,
        )
        self.assertEqual(settings.db_path, ":memory:")

    def test_codex_transport_limits_are_configurable_and_bounded(self) -> None:
        settings = load_settings({
            "AGENT_DEV_CODEX_TRANSPORT_TIMEOUT_SECONDS": "7.5",
            "AGENT_DEV_CODEX_MAX_LINE_BYTES": "4096",
            "AGENT_DEV_CODEX_MAX_BUFFER_BYTES": "8192",
        })
        self.assertEqual(settings.codex_transport_timeout_seconds, 7.5)
        self.assertEqual(settings.codex_max_line_bytes, 4096)
        self.assertEqual(settings.codex_max_buffer_bytes, 8192)
        with self.assertRaisesRegex(ValueError, "at least"):
                load_settings({
                "AGENT_DEV_CODEX_MAX_LINE_BYTES": "8192",
                "AGENT_DEV_CODEX_MAX_BUFFER_BYTES": "4096",
                })

    def test_strict_local_and_http_limits_are_configurable(self) -> None:
        settings = load_settings({
            "AGENT_DEV_SECURITY_MODE": "compatible",
            "AGENT_DEV_HTTP_MAX_BODY_BYTES": "1234",
            "AGENT_DEV_HTTP_MAX_CONCURRENCY": "4",
            "AGENT_DEV_PROVIDER_MAX_RUNTIME_SECONDS": "12.5",
        })
        self.assertEqual(settings.security_mode, "compatible")
        self.assertEqual(settings.http_max_body_bytes, 1234)
        self.assertEqual(settings.http_max_concurrency, 4)
        self.assertEqual(settings.provider_max_runtime_seconds, 12.5)


if __name__ == "__main__":
    unittest.main()
