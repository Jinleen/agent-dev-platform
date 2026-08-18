import unittest

from agent_dev_platform.control_plane.models import Artifact, ContextBundle, ContextSource, InstructionManifest, TrustLevel
from agent_dev_platform.execution.providers.base import ProviderEventType, ProviderResultStatus, WorkerRequest, WorkerSandbox
from agent_dev_platform.execution.providers.fake import FakeWorkerProvider, FakeWorkerScenario


class FakeWorkerProviderTests(unittest.TestCase):
    def _request(self) -> WorkerRequest:
        bundle = ContextBundle(
            sources=(ContextSource(source_id="repo", revision="r1", hash="source", trust=TrustLevel.TRUSTED),),
            instruction_manifest=InstructionManifest(entries=("AGENTS.md",), manifest_hash="manifest"),
            input_artifacts=(Artifact(kind="input", hash="input", uri="memory://input"),),
        )
        return WorkerRequest(
            attempt_id="attempt_1", work_item_id="work_1", base_sha="a" * 40,
            context_bundle=bundle, instruction_manifest=bundle.instruction_manifest,
            output_schema={"type": "object", "required": ["patch", "verification"]},
            sandbox=WorkerSandbox(checkout_root="/tmp/checkout", read_roots=("/tmp/checkout",), writable_roots=("/tmp/checkout/src",)),
            fencing_token=3,
        )

    def test_success_emits_structured_output_and_handoff(self) -> None:
        provider = FakeWorkerProvider(
            scenarios={"attempt_1": FakeWorkerScenario.success(patch=b"diff --git a/src/a b/src/a\n")}
        )
        handle = provider.start(self._request())
        events = provider.events(handle)
        result = provider.reconcile(handle)
        events = provider.events(handle)
        self.assertEqual(result.status, ProviderResultStatus.COMPLETED)
        self.assertTrue(result.handoff.is_integrable)
        self.assertEqual(result.artifacts[0].producer_attempt_id, "attempt_1")
        self.assertIn(ProviderEventType.OUTPUT_ACCEPTED, [event.event_type for event in events])

        again = provider.reconcile(handle)
        self.assertIs(again, result)
        self.assertEqual(again.events, result.events)

    def test_timeout_and_interrupt_are_deterministic_and_idempotent(self) -> None:
        provider = FakeWorkerProvider(scenarios={"attempt_1": FakeWorkerScenario.timeout()})
        handle = provider.start(self._request())
        self.assertEqual(provider.reconcile(handle).status, ProviderResultStatus.TIMED_OUT)
        provider.interrupt(handle)
        self.assertEqual(provider.reconcile(handle).status, ProviderResultStatus.TIMED_OUT)
        self.assertEqual(provider.events(handle)[-1].event_type, ProviderEventType.TIMED_OUT)

    def test_fencing_token_rejects_late_handle(self) -> None:
        provider = FakeWorkerProvider(scenarios={"attempt_1": FakeWorkerScenario.success(patch=b"p")})
        handle = provider.start(self._request())
        provider.fence(99)
        with self.assertRaises(PermissionError):
            provider.reconcile(handle)


if __name__ == "__main__":
    unittest.main()
