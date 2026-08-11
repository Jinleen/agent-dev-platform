import unittest

from agent_dev_platform.config import load_settings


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


if __name__ == "__main__":
    unittest.main()
