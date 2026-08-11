import io
import unittest
from contextlib import redirect_stdout

from agent_dev_platform.demo import run_demo


class DemoTests(unittest.TestCase):
    def test_demo_runs_mvp_flow(self) -> None:
        output = io.StringIO()

        with redirect_stdout(output):
            run_demo()

        text = output.getvalue()
        self.assertIn("task_status=passed", text)
        self.assertIn("runner_command=/bin/bash scripts/remote/run_integration_tests.sh", text)
        self.assertIn("feishu_cards=2", text)


if __name__ == "__main__":
    unittest.main()
