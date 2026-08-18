import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from agent_dev_platform.models import TestJob
from agent_dev_platform.remote_runner import RemoteRunnerError, RemoteRunnerProtocol


class RemoteRunnerProtocolTests(unittest.TestCase):
    def make_job(self, command_id: str = "run_unit_tests", timeout_seconds: int = 1800) -> TestJob:
        return TestJob(
            project_id="project_1",
            task_id="task_1",
            repo_url="git@example.com:team/app.git",
            branch="agent/task-1",
            commit_sha="abc123",
            test_profile="unit",
            command_id=command_id,
            timeout_seconds=timeout_seconds,
            artifacts=["test-results/junit.xml", "logs/test.log"],
        )

    def test_build_invocation_uses_whitelisted_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scripts = Path(tmp) / "scripts"
            payload_dir = Path(tmp) / "payload"
            scripts.mkdir(mode=0o700)
            payload_dir.mkdir(mode=0o700)
            script = scripts / "run_unit_tests.sh"
            script.write_text("#!/bin/bash\n", encoding="utf-8")
            os.chmod(script, 0o700)
            protocol = RemoteRunnerProtocol(scripts, payload_dir=payload_dir)
            invocation = protocol.build_invocation(self.make_job(), str(payload_dir / "job.json"))

        self.assertEqual(invocation.argv, ["/bin/bash", str(script.resolve()), str((payload_dir / "job.json").resolve())])
        payload = json.loads(invocation.payload_json)
        self.assertEqual(payload["commit_sha"], "abc123")
        self.assertEqual(payload["command_id"], "run_unit_tests")

    def test_rejects_unknown_command_id(self) -> None:
        protocol = RemoteRunnerProtocol("scripts/remote")

        with self.assertRaisesRegex(RemoteRunnerError, "not allowed"):
            protocol.validate_job(self.make_job(command_id="rm_everything"))

    def test_rejects_timeout_above_cap(self) -> None:
        protocol = RemoteRunnerProtocol("scripts/remote", max_timeout_seconds=60)

        with self.assertRaisesRegex(RemoteRunnerError, "exceeds maximum"):
            protocol.validate_job(self.make_job(timeout_seconds=120))

    def test_rejects_group_writable_script_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scripts = Path(tmp) / "scripts"
            payload = Path(tmp) / "payload"
            scripts.mkdir(mode=0o700)
            payload.mkdir(mode=0o700)
            script = scripts / "run_unit_tests.sh"
            script.write_text("#!/bin/bash\n", encoding="utf-8")
            os.chmod(script, 0o700)
            os.chmod(scripts, stat.S_IRWXU | stat.S_IWGRP)
            with self.assertRaisesRegex(RemoteRunnerError, "scripts directory"):
                RemoteRunnerProtocol(scripts, payload_dir=payload).build_invocation(self.make_job(), str(payload / "job.json"))

    def test_rejects_symlink_script_and_payload_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts = root / "scripts"
            payload = root / "payload"
            scripts.mkdir(mode=0o700)
            payload.mkdir(mode=0o700)
            target = root / "target.sh"
            target.write_text("#!/bin/bash\n", encoding="utf-8")
            os.chmod(target, 0o700)
            (scripts / "run_unit_tests.sh").symlink_to(target)
            protocol = RemoteRunnerProtocol(scripts, payload_dir=payload)
            with self.assertRaisesRegex(RemoteRunnerError, "symlink"):
                protocol.build_invocation(self.make_job(), str(payload / "job.json"))

            good = scripts / "run_unit_tests.sh"
            good.unlink()
            good.write_text("#!/bin/bash\n", encoding="utf-8")
            os.chmod(good, 0o700)
            with self.assertRaisesRegex(RemoteRunnerError, "payload"):
                protocol.build_invocation(self.make_job(), str(root / "outside" / "job.json"))


if __name__ == "__main__":
    unittest.main()
