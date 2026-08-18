import json
import unittest
from pathlib import Path


class PluginBundleTests(unittest.TestCase):
    def test_manifest_companion_and_skill_are_portable(self) -> None:
        root = Path(__file__).parents[1]
        manifest = json.loads((root / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "agent-dev-platform")
        self.assertTrue((root / manifest["skills"] / "control-plane" / "SKILL.md").is_file())
        self.assertTrue((root / ".mcp.json").is_file())
        self.assertNotIn("token", json.dumps(manifest).lower())


if __name__ == "__main__":
    unittest.main()
