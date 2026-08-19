import os
import json
import signal
import subprocess
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

from agent_dev_platform.control_plane.models import (
    Artifact,
    ContextBundle,
    ContextSource,
    InstructionManifest,
    TrustLevel,
)
from agent_dev_platform.execution.providers.base import ProviderHandle, WorkerRequest, WorkerSandbox
from agent_dev_platform.execution.providers.codex_app_server import CodexAppServerProvider, SubprocessCodexTransport
from agent_dev_platform.execution.providers.codex_capabilities import run_preflight


class CodexCompatSmokeTests(unittest.TestCase):
    def test_real_codex_smoke_is_opt_in(self) -> None:
        if os.environ.get("AGENT_DEV_ENABLE_CODEX_SMOKE") != "1" and os.environ.get("AGENT_DEV_RUN_CODEX_SMOKE") != "1":
            self.skipTest("set AGENT_DEV_RUN_CODEX_SMOKE=1 to enable local Codex compatibility smoke")

    def test_real_inflight_turn_is_resumed_as_interrupted_after_process_kill(self) -> None:
        if os.environ.get("AGENT_DEV_RUN_CODEX_SMOKE") != "1" and os.environ.get("AGENT_DEV_ENABLE_CODEX_SMOKE") != "1":
            self.skipTest("set AGENT_DEV_RUN_CODEX_SMOKE=1 to enable local Codex compatibility smoke")
        report = run_preflight(codex_executable="codex", timeout_seconds=5.0)
        self.assertTrue(report.supported, report.to_dict())
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "smoke@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "smoke"], cwd=repo, check=True)
            (repo / "README.md").write_text("smoke\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "smoke"], cwd=repo, check=True)
            bundle = ContextBundle(
                sources=(ContextSource(source_id="repo", revision="smoke", hash="smoke", trust=TrustLevel.TRUSTED),),
                instruction_manifest=InstructionManifest(entries=("AGENTS.md",), manifest_hash="smoke"),
                input_artifacts=(Artifact(kind="input", hash="smoke-input", uri="memory://smoke-input"),),
            )
            request = WorkerRequest(
                attempt_id="smoke-attempt",
                work_item_id="smoke-work",
                base_sha=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip(),
                context_bundle=bundle,
                instruction_manifest=bundle.instruction_manifest,
                output_schema={"type": "object", "required": ["patch"], "properties": {"patch": {"type": "string"}}},
                sandbox=WorkerSandbox(checkout_root=str(repo), read_roots=(str(repo),), writable_roots=(str(repo),)),
                fencing_token=1,
            )
            transports: list[SubprocessCodexTransport] = []
            provider_one = CodexAppServerProvider(
                transport_factory=lambda req: transports.append(SubprocessCodexTransport(timeout_seconds=30.0)) or transports[-1],
                capabilities=report,
            )
            old_handle = provider_one.start(request)
            old_transport = transports[-1]
            provider_two_transports: list[SubprocessCodexTransport] = []
            try:
                # Give the App Server time to persist the in-flight rollout
                # before injecting the process crash.  Killing immediately
                # after ``turn/start`` can legitimately race that persistence
                # boundary and produce ``no rollout found``.
                time.sleep(2.0)
                os.killpg(old_transport.process.pid, signal.SIGKILL)
                old_transport.process.wait(timeout=5)
                provider_two = CodexAppServerProvider(
                    transport_factory=lambda req: provider_two_transports.append(SubprocessCodexTransport(timeout_seconds=30.0)) or provider_two_transports[-1],
                    capabilities=report,
                )
                persisted = ProviderHandle(
                    attempt_id=old_handle.attempt_id,
                    provider_name=old_handle.provider_name,
                    opaque_id=old_handle.opaque_id,
                    fencing_token=2,
                    metadata=old_handle.metadata,
                )
                resumed = provider_two.resume(replace(request, fencing_token=2), persisted)
                result = provider_two.reconcile(resumed)
                self.assertEqual(result.status.value, "interrupted")
                self.assertIs(provider_two.reconcile(resumed), result)
            finally:
                for transport in transports + provider_two_transports:
                    transport.close()


if __name__ == "__main__":
    unittest.main()
