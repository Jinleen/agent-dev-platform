from __future__ import annotations

from dataclasses import dataclass

from agent_dev_platform.models import DevelopmentTask, TestResult, TestResultStatus


@dataclass(frozen=True)
class PlanOutput:
    steps: list[str]
    acceptance_criteria: list[str]


class PlannerAgentStub:
    def plan(self, task: DevelopmentTask) -> PlanOutput:
        return PlanOutput(
            steps=[
                f"Clarify scope for: {task.title}",
                "Identify files and tests affected by the request",
                "Implement the smallest change that satisfies the acceptance criteria",
                "Run remote tests against the exact commit SHA",
            ],
            acceptance_criteria=[
                "Implementation is committed to a task branch",
                "Remote runner reports a structured test result",
                "Feishu receives a status card with the latest outcome",
            ],
        )


class TesterAgentStub:
    def choose_profile(self, task: DevelopmentTask) -> str:
        text = f"{task.title} {task.description}".lower()
        if "e2e" in text or "browser" in text:
            return "e2e"
        if "integration" in text or "api" in text:
            return "integration"
        return "unit"

    def command_for_profile(self, profile: str) -> str:
        commands = {
            "unit": "run_unit_tests",
            "integration": "run_integration_tests",
            "e2e": "run_e2e_tests",
        }
        try:
            return commands[profile]
        except KeyError as exc:
            raise ValueError(f"unsupported test profile: {profile}") from exc

    def summarize(self, result: TestResult) -> str:
        if result.status == TestResultStatus.PASSED:
            return f"Remote tests passed: {result.summary}"
        failure_text = "; ".join(result.failures) if result.failures else "no failure details provided"
        return f"Remote tests failed: {result.summary}. Failures: {failure_text}"


class ReviewerAgentStub:
    def card_body(self, task: DevelopmentTask, result: TestResult | None = None) -> str:
        lines = [
            f"Task: {task.title}",
            f"Status: {task.status.value}",
        ]
        if task.commit_sha:
            lines.append(f"Commit: {task.commit_sha}")
        if result:
            lines.append(f"Test summary: {result.summary}")
            if result.log_path:
                lines.append(f"Logs: {result.log_path}")
        return "\n".join(lines)
