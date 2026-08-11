import json
import unittest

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
        protocol = RemoteRunnerProtocol("scripts/remote")
        invocation = protocol.build_invocation(self.make_job(), "/tmp/job.json")

        self.assertEqual(invocation.argv, ["/bin/bash", "scripts/remote/run_unit_tests.sh", "/tmp/job.json"])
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


if __name__ == "__main__":
    unittest.main()
