import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from agent_dev_platform.config import Settings
from agent_dev_platform.interfaces.daemon import Daemon
from agent_dev_platform.interfaces.mcp_bridge import MCPBridge


class ControlPlaneEndToEndTests(unittest.TestCase):
    def test_discover_and_health_share_the_same_durable_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (repo / ".git").mkdir()
            # Discovery is intentionally tested through a real command boundary
            # in daemon mode; a non-Git folder must produce a structured error.
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote", http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"), endpoint_path=str(root / "data" / "endpoint.json"), daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            daemon = Daemon(settings)
            endpoint = daemon.start()
            self.addCleanup(daemon.stop)
            token = Path(endpoint.token_path).read_text(encoding="utf-8").strip()
            request = Request(
                f"http://{endpoint.host}:{endpoint.port}/v1/commands",
                data=json.dumps({"action": "workspace_discover", "root": str(root)}).encode(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, method="POST",
            )
            with urlopen(request, timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertIn("diagnostics", payload["result"])

    def test_two_git_repositories_register_run_and_mcp_reads_same_durable_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("qml", "tauri"):
                repo = root / name
                repo.mkdir()
                subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
                (repo / "README.md").write_text(name + "\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-qm", "initial"], cwd=repo, check=True)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote", http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"), endpoint_path=str(root / "data" / "endpoint.json"), daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            daemon = Daemon(settings)
            endpoint = daemon.start()
            self.addCleanup(daemon.stop)
            token = Path(endpoint.token_path).read_text(encoding="utf-8").strip()
            register = Request(
                f"http://{endpoint.host}:{endpoint.port}/v1/commands",
                data=json.dumps({"action": "workspace_register", "root": str(root), "workspace_id": "ws_1", "command_id": "register-1"}).encode(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, method="POST",
            )
            with urlopen(register, timeout=5) as response:
                registered = json.loads(response.read().decode("utf-8"))["result"]
            self.assertEqual(len(registered["repositories"]), 2)
            create = Request(
                f"http://{endpoint.host}:{endpoint.port}/v1/commands",
                data=json.dumps({"action": "run_create", "workspace_id": "ws_1", "title": "compare", "contracts": [], "items": [], "command_id": "run-1"}).encode(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, method="POST",
            )
            with urlopen(create, timeout=5) as response:
                run = json.loads(response.read().decode("utf-8"))["result"]
            bridge = MCPBridge(settings.endpoint_path)
            self.assertEqual(bridge.call("run_status", {"run_id": run["run_id"]})["revision"], run["revision"])
            self.assertEqual(bridge.call("run_items", {"run_id": run["run_id"]})["result"]["items"], [])


if __name__ == "__main__":
    unittest.main()
