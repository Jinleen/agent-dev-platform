import json
import tempfile
import unittest
from pathlib import Path

from agent_dev_platform.plugin import PluginBundleError, validate_plugin_bundle


class PluginBundleTests(unittest.TestCase):
    def test_manifest_companion_and_skill_are_portable(self) -> None:
        root = Path(__file__).parents[1]
        manifest = json.loads((root / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "agent-dev-platform")
        self.assertTrue((root / manifest["skills"] / "control-plane" / "SKILL.md").is_file())
        self.assertTrue((root / ".mcp.json").is_file())
        self.assertNotIn("token", json.dumps(manifest).lower())

    def test_bundle_requires_daemon_discovery_environment_forwarding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".codex-plugin").mkdir()
            (root / ".codex-plugin" / "plugin.json").write_text(
                json.dumps({"name": "agent-dev-platform", "version": "0.1.0", "skills": "./skills/"}),
                encoding="utf-8",
            )
            (root / "skills" / "control-plane").mkdir(parents=True)
            (root / "skills" / "control-plane" / "SKILL.md").write_text("# Control plane\n", encoding="utf-8")
            (root / ".mcp.json").write_text(
                json.dumps({"mcpServers": {"agent-dev-platform": {"command": "agent-dev-mcp"}}}),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(PluginBundleError, "daemon discovery environment"):
                validate_plugin_bundle(root)


if __name__ == "__main__":
    unittest.main()
