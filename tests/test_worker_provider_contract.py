import unittest
from datetime import datetime, timezone

from agent_dev_platform.control_plane.models import Artifact, ContextBundle, ContextSource, InstructionManifest, TrustLevel
from agent_dev_platform.execution.providers.base import (
    ProviderCapabilities,
    ProviderEventType,
    ProviderResultStatus,
    WorkerRequest,
    WorkerSandbox,
)


class WorkerProviderContractTests(unittest.TestCase):
    def _bundle(self) -> ContextBundle:
        return ContextBundle(
            sources=(ContextSource(source_id="repo", revision="r1", hash="source", trust=TrustLevel.TRUSTED),),
            instruction_manifest=InstructionManifest(entries=("AGENTS.md",), manifest_hash="manifest"),
            input_artifacts=(Artifact(kind="input", hash="input", uri="memory://input"),),
        )

    def test_request_and_sandbox_are_immutable_and_minimal(self) -> None:
        sandbox = WorkerSandbox(
            checkout_root="/tmp/checkout",
            read_roots=("/tmp/checkout",),
            writable_roots=("/tmp/checkout/src",),
        )
        bundle = self._bundle()
        request = WorkerRequest(
            attempt_id="attempt_1",
            work_item_id="work_1",
            base_sha="a" * 40,
            context_bundle=bundle,
            output_schema={"type": "object", "required": ["patch"]},
            sandbox=sandbox,
            instruction_manifest=bundle.instruction_manifest,
            fencing_token=7,
        )
        request.validate()
        self.assertEqual(sandbox.approval_policy, "never")
        self.assertFalse(sandbox.network_access)
        with self.assertRaises(TypeError):
            request.output_schema["type"] = "array"  # type: ignore[index]

    def test_sandbox_rejects_sibling_prefix_escape(self) -> None:
        bundle = self._bundle()
        sandbox = WorkerSandbox(
            checkout_root="/tmp/checkout",
            read_roots=("/tmp/checkout",),
            writable_roots=("/tmp/checkout-escape",),
        )
        request = WorkerRequest(
            attempt_id="attempt_1", work_item_id="work_1", base_sha="a" * 40,
            context_bundle=bundle, output_schema={"type": "object"},
            sandbox=sandbox, instruction_manifest=bundle.instruction_manifest,
            fencing_token=7,
        )
        with self.assertRaises(ValueError):
            request.validate()

    def test_sandbox_rejects_dot_dot_escape(self) -> None:
        bundle = self._bundle()
        request = WorkerRequest(
            attempt_id="attempt_1", work_item_id="work_1", base_sha="a" * 40,
            context_bundle=bundle, output_schema={"type": "object"},
            sandbox=WorkerSandbox(checkout_root="/tmp/checkout", read_roots=("/tmp/checkout",), writable_roots=("/tmp/checkout/../escape",)),
            instruction_manifest=bundle.instruction_manifest, fencing_token=7,
        )
        with self.assertRaises(ValueError):
            request.validate()

    def test_capability_and_event_values_are_stable(self) -> None:
        capabilities = ProviderCapabilities(
            provider_name="fake",
            methods=("start", "interrupt", "reconcile"),
            supports_resume=True,
            supports_output_schema=True,
        )
        self.assertTrue(capabilities.supports_resume)
        self.assertEqual(ProviderEventType.OUTPUT_ACCEPTED.value, "output_accepted")
        self.assertEqual(ProviderResultStatus.TIMED_OUT.value, "timed_out")


if __name__ == "__main__":
    unittest.main()
