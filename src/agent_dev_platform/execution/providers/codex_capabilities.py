"""Capability preflight for the stable Codex App Server protocol surface."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import selectors
import shutil
import subprocess
import tempfile
import time
import re
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence


REQUIRED_METHODS = (
    "initialize",
    "thread/start",
    "thread/resume",
    "turn/start",
    "turn/interrupt",
    "turn/completed",
)
REQUIRED_FIELDS = (
    "approvalPolicy",
    "instructionSources",
    "networkAccess",
    "outputSchema",
    "sandboxPolicy",
    "writableRoots",
)
REQUIRED_LITERALS = ("never", "readOnly", "workspaceWrite")

REPORT_VERSION = 1
SUPPORTED_CODEX_MAJOR = 0
MAX_PROBE_OUTPUT_BYTES = 256 * 1024

_METHOD_FILE_NAMES = {
    "thread/start": "ThreadStartParams.json",
    "thread/resume": "ThreadResumeParams.json",
    "turn/start": "TurnStartParams.json",
    "turn/interrupt": "TurnInterruptParams.json",
    "turn/completed": "TurnCompletedNotification.json",
}


class CapabilityStatus(StrEnum):
    SUPPORTED = "supported"
    BLOCKED = "blocked"
    ERROR = "error"


class _ProbeOutputLimitError(RuntimeError):
    """A metadata probe exceeded the bounded diagnostic output budget."""


@dataclass(frozen=True)
class SchemaInspection:
    status: CapabilityStatus
    schema_version: str | None
    schema_digest: str | None
    methods: tuple[str, ...]
    fields: tuple[str, ...]
    literals: tuple[str, ...]
    network_restricted_by_default: bool
    blockers: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProcessTerminationResult:
    terminated: bool
    forced: bool
    returncode: int | None
    elapsed_seconds: float
    detail: str


@dataclass(frozen=True)
class StdioProbeResult:
    initialized: bool
    termination: ProcessTerminationResult
    detail: str


@dataclass(frozen=True)
class CapabilityReport:
    report_version: int
    status: CapabilityStatus
    supported: bool
    codex_version: str | None
    schema_version: str | None
    schema_digest: str | None
    methods: tuple[str, ...]
    capabilities: Mapping[str, bool]
    blockers: tuple[str, ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value
        payload["methods"] = list(self.methods)
        payload["blockers"] = list(self.blockers)
        payload["warnings"] = list(self.warnings)
        payload["capabilities"] = dict(sorted(self.capabilities.items()))
        return payload


def persist_capability_report(report: CapabilityReport, path: str | Path) -> None:
    """Atomically persist a redacted capability report for diagnostics.

    The report is deliberately a cache/diagnostic artifact, never the source
    of execution authorization.  A fresh preflight remains mandatory for a
    Provider instance; this file only makes version/schema drift observable
    across daemon restarts.
    """

    destination = Path(path).expanduser().resolve(strict=False)
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent,
            prefix=f".{destination.name}.", suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            os.chmod(handle.name, 0o600)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        temporary = None
        directory_fd = os.open(destination.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


__all__ = [
    "CapabilityReport",
    "CapabilityStatus",
    "ProcessTerminationResult",
    "SchemaInspection",
    "StdioProbeResult",
    "build_capability_report",
    "inspect_schema_bundle",
    "persist_capability_report",
    "probe_stdio",
    "run_preflight",
    "terminate_process_bounded",
]


def _walk_json(value: Any) -> Iterable[Any]:
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_json(child)


def _collect_property_names(value: Any) -> set[str]:
    names: set[str] = set()
    for node in _walk_json(value):
        if isinstance(node, dict):
            properties = node.get("properties")
            if isinstance(properties, dict):
                names.update(str(name) for name in properties)
    return names


def _collect_strings(value: Any) -> set[str]:
    return {node for node in _walk_json(value) if isinstance(node, str)}


def _has_restricted_network_default(value: Any) -> bool:
    for node in _walk_json(value):
        if not isinstance(node, dict):
            continue
        properties = node.get("properties")
        if not isinstance(properties, dict):
            continue
        network_access = properties.get("networkAccess")
        if not isinstance(network_access, dict):
            continue
        if network_access.get("default") in (False, "restricted"):
            return True
    return False


def _ordered_present(required: Sequence[str], present: set[str]) -> tuple[str, ...]:
    return tuple(item for item in required if item in present)


def inspect_schema_bundle(schema_root: Path) -> SchemaInspection:
    """Inspect a generated non-experimental schema bundle without retaining paths."""

    root = Path(schema_root)
    if not root.is_dir():
        return SchemaInspection(
            status=CapabilityStatus.ERROR,
            schema_version=None,
            schema_digest=None,
            methods=(),
            fields=(),
            literals=(),
            network_restricted_by_default=False,
            blockers=("schema bundle directory is missing",),
        )

    monolith = root / "codex_app_server_protocol.v2.schemas.json"
    selected = [monolith] if monolith.is_file() else []
    v2 = root / "v2"
    for filename in sorted(set(_METHOD_FILE_NAMES.values()) | {"ThreadStartResponse.json", "ThreadResumeResponse.json"}):
        candidate = v2 / filename
        if candidate.is_file():
            selected.append(candidate)

    if not selected:
        return SchemaInspection(
            status=CapabilityStatus.ERROR,
            schema_version=None,
            schema_digest=None,
            methods=(),
            fields=(),
            literals=(),
            network_restricted_by_default=False,
            blockers=("generated v2 schema files are missing",),
        )

    documents: dict[str, Any] = {}
    digest = hashlib.sha256()
    try:
        for path in selected:
            raw = path.read_bytes()
            digest.update(path.name.encode("utf-8"))
            digest.update(raw)
            documents[path.name] = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return SchemaInspection(
            status=CapabilityStatus.ERROR,
            schema_version="v2",
            schema_digest=None,
            methods=(),
            fields=(),
            literals=(),
            network_restricted_by_default=False,
            blockers=(f"generated schema JSON is unreadable: {type(exc).__name__}",),
        )

    monolith_strings = _collect_strings(documents.get(monolith.name, {}))
    document_fields = {
        name: _collect_property_names(document) for name, document in documents.items()
    }
    document_strings = {
        name: _collect_strings(document) for name, document in documents.items()
    }
    field_sources = {
        "approvalPolicy": ("ThreadStartParams.json",),
        "instructionSources": ("ThreadStartResponse.json", "ThreadResumeResponse.json"),
        "networkAccess": ("TurnStartParams.json",),
        "outputSchema": ("TurnStartParams.json",),
        "sandboxPolicy": ("TurnStartParams.json",),
        "writableRoots": ("TurnStartParams.json",),
    }
    literal_sources = {
        "never": ("ThreadStartParams.json",),
        "readOnly": ("TurnStartParams.json",),
        "workspaceWrite": ("TurnStartParams.json",),
    }

    methods = {method for method in REQUIRED_METHODS if method in monolith_strings}
    fields = {
        field
        for field, source_names in field_sources.items()
        if all(field in document_fields.get(source_name, set()) for source_name in source_names)
    }
    literals = {
        literal
        for literal, source_names in literal_sources.items()
        if all(literal in document_strings.get(source_name, set()) for source_name in source_names)
    }
    turn_start = documents.get("TurnStartParams.json", {})
    network_restricted_by_default = _has_restricted_network_default(turn_start)

    missing_methods = [method for method in REQUIRED_METHODS if method not in methods]
    missing_fields = [field for field in REQUIRED_FIELDS if field not in fields]
    missing_literals = [literal for literal in REQUIRED_LITERALS if literal not in literals]
    blockers = tuple(
        [*(f"missing method: {item}" for item in missing_methods)]
        + [*(f"missing field: {item}" for item in missing_fields)]
        + [*(f"missing policy value: {item}" for item in missing_literals)]
        + ([] if network_restricted_by_default else ["network access is not restricted by default"])
    )

    return SchemaInspection(
        status=CapabilityStatus.SUPPORTED if not blockers else CapabilityStatus.BLOCKED,
        schema_version="v2",
        schema_digest=digest.hexdigest(),
        methods=_ordered_present(REQUIRED_METHODS, methods),
        fields=_ordered_present(REQUIRED_FIELDS, fields),
        literals=_ordered_present(REQUIRED_LITERALS, literals),
        network_restricted_by_default=network_restricted_by_default,
        blockers=blockers,
    )


def terminate_process_bounded(
    process: subprocess.Popen[Any],
    *,
    grace_seconds: float = 1.0,
    expected_pid: int | None = None,
) -> ProcessTerminationResult:
    """Stop one known child process and record whether force was required."""

    if not math.isfinite(float(grace_seconds)) or grace_seconds <= 0:
        raise ValueError("grace_seconds must be finite and positive")

    started = time.monotonic()
    if expected_pid is not None and process.pid != expected_pid:
        return ProcessTerminationResult(
            terminated=False,
            forced=False,
            returncode=process.poll(),
            elapsed_seconds=time.monotonic() - started,
            detail="process identity did not match the expected pid",
        )
    if process.poll() is not None:
        return ProcessTerminationResult(
            terminated=True,
            forced=False,
            returncode=process.returncode,
            elapsed_seconds=time.monotonic() - started,
            detail="process had already exited",
        )

    forced = False
    process.terminate()
    try:
        process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        forced = True
        process.kill()
        process.wait(timeout=max(grace_seconds, 1.0))

    return ProcessTerminationResult(
        terminated=process.poll() is not None,
        forced=forced,
        returncode=process.returncode,
        elapsed_seconds=time.monotonic() - started,
        detail="process was force-killed" if forced else "process terminated gracefully",
    )


def probe_stdio(codex_executable: str, *, timeout_seconds: float = 5.0) -> StdioProbeResult:
    """Perform initialize over JSONL stdio without starting a model turn."""

    if not math.isfinite(float(timeout_seconds)) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be finite and positive")

    process = subprocess.Popen(
        [codex_executable, "app-server", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=False,
        bufsize=0,
    )
    initialized = False
    detail = "initialize response was not observed"
    selector: selectors.BaseSelector | None = None
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        initialize = {
            "method": "initialize",
            "id": 1,
            "params": {
                "clientInfo": {"name": "agent-dev-platform-preflight", "version": "0.1.0"},
                "capabilities": {},
            },
        }
        process.stdin.write((json.dumps(initialize, separators=(",", ":")) + "\n").encode("utf-8"))
        process.stdin.flush()

        selector = selectors.DefaultSelector()
        stdout_fd = process.stdout.fileno()
        os.set_blocking(stdout_fd, False)
        selector.register(stdout_fd, selectors.EVENT_READ)
        read_buffer = b""
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            events = selector.select(timeout=max(0.0, deadline - time.monotonic()))
            if not events:
                break
            try:
                chunk = os.read(stdout_fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                detail = "app server reached EOF before initialize completed"
                break
            read_buffer += chunk
            if len(read_buffer) > MAX_PROBE_OUTPUT_BYTES:
                detail = "app server probe output exceeded safety limit"
                break
            lines = read_buffer.split(b"\n")
            read_buffer = lines.pop() or b""
            for raw_line in lines:
                if not raw_line:
                    continue
                try:
                    message = json.loads(raw_line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    detail = "app server emitted invalid JSONL"
                    break
                if message.get("id") == 1 and isinstance(message.get("result"), dict):
                    initialized_notification = {"method": "initialized", "params": {}}
                    process.stdin.write((json.dumps(initialized_notification, separators=(",", ":")) + "\n").encode("utf-8"))
                    process.stdin.flush()
                    initialized = True
                    detail = "initialize completed over JSONL stdio"
                    break
                if message.get("id") == 1 and "error" in message:
                    detail = "app server rejected initialize"
                    break
            if initialized or detail != "initialize response was not observed":
                break
        if not initialized and detail == "initialize response was not observed":
            detail = "app server initialize handshake timed out"
    finally:
        if selector is not None:
            selector.close()
        termination = terminate_process_bounded(
            process,
            grace_seconds=min(timeout_seconds, 1.0),
            expected_pid=process.pid,
        )
        if process.stdin is not None:
            process.stdin.close()
        if process.stdout is not None:
            process.stdout.close()

    return StdioProbeResult(initialized=initialized, termination=termination, detail=detail)


def build_capability_report(
    *,
    version: str | None,
    schema: SchemaInspection,
    handshake_ok: bool,
    termination_ok: bool,
    cli_help: str = "",
    additional_blockers: Sequence[str] = (),
) -> CapabilityReport:
    blockers = list(schema.blockers)
    blockers.extend(additional_blockers)
    if not version:
        blockers.append("codex version could not be determined")
    elif not _supported_codex_version(version):
        blockers.append(f"codex version is outside the validated canary range: {version}")
    if not handshake_ok:
        blockers.append("JSONL stdio initialize handshake failed")
    if not termination_ok:
        blockers.append("app server process could not be reaped safely")

    warnings: list[str] = []
    if "[experimental]" in cli_help:
        warnings.append(
            "the CLI labels app-server tooling experimental; only the non-experimental generated schema was inspected"
        )

    status = CapabilityStatus.SUPPORTED if not blockers else (
        CapabilityStatus.ERROR if schema.status is CapabilityStatus.ERROR else CapabilityStatus.BLOCKED
    )
    capabilities = {
        "approval_policy_never": "never" in schema.literals,
        "bounded_process_recovery": termination_ok,
        "instruction_sources": "instructionSources" in schema.fields,
        "jsonl_stdio_initialize": handshake_ok,
        "network_default_restriction": schema.network_restricted_by_default,
        "output_schema": "outputSchema" in schema.fields,
        "read_only_sandbox": "readOnly" in schema.literals,
        "resume": "thread/resume" in schema.methods,
        "terminal_notification": "turn/completed" in schema.methods,
        "turn_interrupt": "turn/interrupt" in schema.methods,
        "writable_roots": "writableRoots" in schema.fields and "workspaceWrite" in schema.literals,
    }
    return CapabilityReport(
        report_version=REPORT_VERSION,
        status=status,
        supported=status is CapabilityStatus.SUPPORTED,
        codex_version=version,
        schema_version=schema.schema_version,
        schema_digest=schema.schema_digest,
        methods=schema.methods,
        capabilities=capabilities,
        blockers=tuple(blockers),
        warnings=tuple(warnings),
    )


def _supported_codex_version(version: str) -> bool:
    match = re.search(r"(?<!\d)(\d+)\.\d+(?:\.\d+)?", str(version))
    if match is None:
        return False
    return int(match.group(1)) == SUPPORTED_CODEX_MAJOR


def _run_text(command: Sequence[str], *, timeout_seconds: float) -> subprocess.CompletedProcess[str]:
    if not math.isfinite(float(timeout_seconds)) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be finite and positive")
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=False, bufsize=0)
    assert process.stdout is not None and process.stderr is not None
    selector = selectors.DefaultSelector()
    stdout_fd = process.stdout.fileno()
    stderr_fd = process.stderr.fileno()
    streams = {stdout_fd: process.stdout, stderr_fd: process.stderr}
    for descriptor in streams:
        os.set_blocking(descriptor, False)
        selector.register(descriptor, selectors.EVENT_READ)
    output = {descriptor: bytearray() for descriptor in streams}
    started = time.monotonic()
    timed_out = False
    try:
        while selector.get_map():
            remaining = timeout_seconds - (time.monotonic() - started)
            if remaining <= 0:
                timed_out = True
                break
            for key, _ in selector.select(timeout=remaining):
                try:
                    chunk = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fd)
                    continue
                output[key.fd].extend(chunk)
                if sum(len(value) for value in output.values()) > MAX_PROBE_OUTPUT_BYTES:
                    raise _ProbeOutputLimitError("codex metadata probe output exceeded safety limit")
            if process.poll() is not None and not selector.get_map():
                break
        if timed_out:
            terminate_process_bounded(process, grace_seconds=1.0, expected_pid=process.pid)
            raise subprocess.TimeoutExpired(command, timeout_seconds)
        returncode = process.wait(timeout=1.0)
    except Exception:
        if process.poll() is None:
            terminate_process_bounded(process, grace_seconds=0.2, expected_pid=process.pid)
        raise
    finally:
        selector.close()
        process.stdout.close()
        process.stderr.close()
    return subprocess.CompletedProcess(
        command,
        returncode,
        stdout=bytes(output[stdout_fd]).decode("utf-8", "replace"),
        stderr=bytes(output[stderr_fd]).decode("utf-8", "replace"),
    )


def run_preflight(
    *, codex_executable: str = "codex", schema_root: Path | None = None, timeout_seconds: float = 10.0
) -> CapabilityReport:
    if not math.isfinite(float(timeout_seconds)) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be finite and positive")
    resolved = shutil.which(codex_executable)
    if not resolved:
        schema = SchemaInspection(
            status=CapabilityStatus.ERROR,
            schema_version=None,
            schema_digest=None,
            methods=(),
            fields=(),
            literals=(),
            network_restricted_by_default=False,
            blockers=("codex executable was not found",),
        )
        return build_capability_report(
            version=None,
            schema=schema,
            handshake_ok=False,
            termination_ok=False,
        )

    try:
        version_result = _run_text([resolved, "--version"], timeout_seconds=timeout_seconds)
        help_result = _run_text([resolved, "app-server", "--help"], timeout_seconds=timeout_seconds)
    except (subprocess.TimeoutExpired, _ProbeOutputLimitError) as exc:
        schema = SchemaInspection(
            status=CapabilityStatus.ERROR,
            schema_version=None,
            schema_digest=None,
            methods=(),
            fields=(),
            literals=(),
            network_restricted_by_default=False,
            blockers=(
                "codex metadata probe timed out"
                if isinstance(exc, subprocess.TimeoutExpired)
                else "codex metadata probe output exceeded safety limit",
            ),
        )
        return build_capability_report(
            version=None,
            schema=schema,
            handshake_ok=False,
            termination_ok=False,
        )

    version = version_result.stdout.strip() if version_result.returncode == 0 else None
    cli_help = help_result.stdout + help_result.stderr
    generation_blockers: list[str] = []

    if schema_root is None:
        with tempfile.TemporaryDirectory(prefix="agent-dev-codex-schema-") as tmp:
            generated = Path(tmp)
            try:
                generation = _run_text(
                    [resolved, "app-server", "generate-json-schema", "--out", str(generated)],
                    timeout_seconds=timeout_seconds,
                )
            except (subprocess.TimeoutExpired, _ProbeOutputLimitError) as exc:
                generation = None
                generation_blockers.append(
                    "schema generation timed out"
                    if isinstance(exc, subprocess.TimeoutExpired)
                    else "schema generation output exceeded safety limit"
                )
            if generation is not None and generation.returncode != 0:
                generation_blockers.append("non-experimental schema generation failed")
            schema = inspect_schema_bundle(generated)
    else:
        schema = inspect_schema_bundle(schema_root)

    try:
        stdio = probe_stdio(resolved, timeout_seconds=min(timeout_seconds, 5.0))
    except (OSError, subprocess.SubprocessError) as exc:
        stdio = StdioProbeResult(
            initialized=False,
            termination=ProcessTerminationResult(
                terminated=False,
                forced=False,
                returncode=None,
                elapsed_seconds=0.0,
                detail=f"stdio process probe failed: {type(exc).__name__}",
            ),
            detail="stdio process could not be started",
        )

    return build_capability_report(
        version=version,
        schema=schema,
        handshake_ok=stdio.initialized,
        termination_ok=stdio.termination.terminated,
        cli_help=cli_help,
        additional_blockers=generation_blockers,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="exit non-zero when required capabilities are blocked")
    parser.add_argument("--codex", default="codex", help="Codex executable name or path")
    parser.add_argument("--schema-dir", type=Path, help="inspect an existing generated schema directory")
    args = parser.parse_args(argv)

    report = run_preflight(codex_executable=args.codex, schema_root=args.schema_dir)
    print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    if args.check and not report.supported:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
