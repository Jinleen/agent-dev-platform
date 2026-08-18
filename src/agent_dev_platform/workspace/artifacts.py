"""内容寻址、不可变且可校验的本地 Artifact Store。"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager, nullcontext
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from agent_dev_platform.control_plane.models import Artifact
from agent_dev_platform.workspace.locks import FileLockTimeout, bounded_flock
from agent_dev_platform.workspace.fs_guard import ensure_local_filesystem


class ArtifactIntegrityError(RuntimeError):
    """Artifact URI、元数据或内容校验失败。"""


class ArtifactLockTimeout(ArtifactIntegrityError):
    """Artifact digest 锁在维护 SLA 内无法取得。"""


class ArtifactStore:
    def __init__(
        self,
        root: str | Path,
        store: Any,
        *,
        fencing_token: int | None = None,
        lock_timeout_seconds: float = 30.0,
        strict_local: bool = True,
    ) -> None:
        self.root = Path(root).expanduser().resolve(strict=False)
        self.root.mkdir(parents=True, exist_ok=True)
        self.filesystem = ensure_local_filesystem(self.root, label="artifact store", strict=strict_local)
        self.store = store
        self.fencing_token = fencing_token
        if lock_timeout_seconds <= 0:
            raise ValueError("lock_timeout_seconds must be positive")
        self.lock_timeout_seconds = float(lock_timeout_seconds)
        self._hash_pattern = re.compile(r"^[0-9a-f]{64}$")

    def _validate_hash(self, value: str) -> str:
        if not isinstance(value, str) or not self._hash_pattern.fullmatch(value):
            raise ArtifactIntegrityError("artifact hash must be a lowercase SHA-256 digest")
        return value

    def _path_for_hash(self, digest: str) -> Path:
        digest = self._validate_hash(digest)
        return self.root / "sha256" / digest

    @contextmanager
    def _digest_lock(self, digest: str):
        """Serialize publication and rollback for one content digest.

        The lock is deliberately per digest, not global, so unrelated
        artifacts can still publish concurrently. Linux is the supported
        first-release platform, and ``flock`` also works across processes.
        """
        lock_dir = self.root / "locks"
        lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Use the complete digest so publication and GC for unrelated content
        # never contend on the same lock. Lock files are small, durable
        # bookkeeping entries; the store's content files are already
        # unbounded, so precision is preferable to an artificial 256-bucket
        # ceiling. The first release officially supports Linux, where
        # ``flock`` provides process-safe coordination.
        lock_path = lock_dir / digest
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                with bounded_flock(
                    descriptor,
                    timeout_seconds=self.lock_timeout_seconds,
                    resource=str(lock_path),
                ):
                    yield
            except FileLockTimeout as exc:
                raise ArtifactLockTimeout(str(exc)) from exc
        finally:
            os.close(descriptor)

    def digest_lock(self, digest: str):
        """Hold the publication/GC lock across an enclosing durable transaction."""
        return self._digest_lock(self._validate_hash(digest))

    def _has_registered_digest(self, digest: str) -> bool | None:
        """Return whether metadata protects a published digest.

        ``None`` means the store cannot answer the query. Garbage collection
        must treat that state as protected rather than guessing that a file is
        orphaned.
        """
        query = getattr(self.store, "query", None)
        if not callable(query):
            return None
        try:
            return bool(query(Artifact, filters={"hash": digest}))
        except Exception:
            # A metadata read failure is not proof of orphanhood. Keep the
            # file and let a later explicit GC retry after the store recovers.
            return True

    def reclaim_unreferenced(self, *, max_items: int | None = None) -> int:
        """Reclaim verified content files that have no durable metadata.

        Publication is durable-first: a failed metadata write leaves content
        in place so a concurrent or retried writer cannot observe a missing
        file. Reclamation is explicit, bounded and serialized per digest.
        Stores without a query API are not eligible for deletion.
        """
        if max_items is not None and max_items < 0:
            raise ValueError("max_items must be non-negative")
        content_root = self.root / "sha256"
        if not content_root.is_dir():
            return 0
        reclaimed = 0
        for candidate in sorted(content_root.iterdir(), key=lambda item: item.name):
            if max_items is not None and reclaimed >= max_items:
                break
            if candidate.is_symlink() or not candidate.is_file() or not self._hash_pattern.fullmatch(candidate.name):
                continue
            digest = candidate.name
            with self._digest_lock(digest):
                registered = self._has_registered_digest(digest)
                if (
                    not candidate.is_file()
                    or candidate.is_symlink()
                    or registered is None
                    or registered
                ):
                    continue
                try:
                    if hashlib.sha256(candidate.read_bytes()).hexdigest() != digest:
                        continue
                except OSError:
                    continue
                candidate.unlink(missing_ok=True)
                reclaimed += 1
        return reclaimed

    def path_for(self, artifact: Artifact) -> Path:
        digest = self._validate_hash(artifact.hash)
        expected_uri = f"artifact://sha256/{digest}"
        if artifact.uri != expected_uri:
            raise ArtifactIntegrityError("artifact URI does not match content hash")
        path = self._path_for_hash(digest)
        if not path.resolve(strict=False).is_relative_to(self.root):
            raise ArtifactIntegrityError("artifact path escapes store root")
        return path

    def put_bytes(
        self,
        *,
        kind: str,
        content: bytes,
        media_type: str | None = None,
        producer_attempt_id: str | None = None,
        base_sha: str | None = None,
        metadata: dict[str, Any] | None = None,
        fencing_token: int | None = None,
    ) -> Artifact:
        if not isinstance(content, bytes):
            raise TypeError("artifact content must be bytes")
        digest = hashlib.sha256(content).hexdigest()
        artifact = Artifact(
            kind=kind,
            hash=digest,
            uri=f"artifact://sha256/{digest}",
            size_bytes=len(content),
            media_type=media_type,
            producer_attempt_id=producer_attempt_id,
            base_sha=base_sha,
            metadata=metadata or {},
        )
        return self._put_verified(artifact, content, digest, fencing_token=self.fencing_token if fencing_token is None else fencing_token)

    def put(self, artifact: Artifact, content: bytes, *, fencing_token: int | None = None) -> Artifact:
        if not isinstance(content, bytes):
            raise TypeError("artifact content must be bytes")
        digest = hashlib.sha256(content).hexdigest()
        return self._put_verified(artifact, content, digest, fencing_token=self.fencing_token if fencing_token is None else fencing_token)

    def register(
        self,
        artifact: Artifact,
        *,
        lock_held: bool = False,
        fencing_token: int | None = None,
    ) -> Artifact:
        """Register metadata for an already-published content-addressed file.

        Coordinator paths may receive an Artifact that was published by a
        provider before the domain transition is persisted.  Re-checking the
        file while holding the same digest lock used by publication and GC
        keeps metadata registration from racing explicit reclamation.
        """
        digest = self._validate_hash(artifact.hash)
        effective_fencing_token = self.fencing_token if fencing_token is None else fencing_token
        lock = self._digest_lock(digest)
        with lock if not lock_held else nullcontext():
            path = self.path_for(artifact)
            try:
                content = path.read_bytes()
            except FileNotFoundError as exc:
                raise ArtifactIntegrityError("artifact content is missing") from exc
            if hashlib.sha256(content).hexdigest() != digest:
                raise ArtifactIntegrityError("existing artifact content has been modified")
            if artifact.size_bytes is not None and artifact.size_bytes != len(content):
                raise ArtifactIntegrityError("artifact metadata size does not match content")
            if effective_fencing_token is None:
                self.store.save(artifact)
            else:
                # Registration is a durable metadata write just like the
                # publication path.  Keep stale daemon generations from
                # attaching an already-published file to a new attempt.
                self.store.save_new_fenced(artifact, fencing_token=effective_fencing_token)
            return artifact

    def _put_verified(self, artifact: Artifact, content: bytes, digest: str, *, fencing_token: int | None = None) -> Artifact:
        if artifact.hash != digest:
            raise ArtifactIntegrityError("artifact metadata hash does not match content")
        if artifact.size_bytes is not None and artifact.size_bytes != len(content):
            raise ArtifactIntegrityError("artifact metadata size does not match content")
        with self._digest_lock(digest):
            target = self.path_for(artifact)
            target.parent.mkdir(parents=True, exist_ok=True)
            temp_path: Path | None = None
            try:
                if target.exists():
                    if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                        raise ArtifactIntegrityError("existing artifact content has been modified")
                else:
                    with tempfile.NamedTemporaryFile(
                        mode="wb", prefix=f".{digest}.", suffix=".tmp", dir=target.parent, delete=False
                    ) as handle:
                        temp_path = Path(handle.name)
                        os.chmod(handle.name, 0o600)
                        handle.write(content)
                        handle.flush()
                        os.fsync(handle.fileno())
                    try:
                        # Publish without replacing a file another process may
                        # have installed for the same digest. ``link`` is an
                        # atomic create-if-absent on the local filesystem.
                        os.link(temp_path, target)
                        # Persist the directory entry as well as file bytes;
                        # otherwise a power loss can leave a durable temp
                        # inode but lose the content-addressed name.
                        directory_fd = os.open(target.parent, os.O_RDONLY)
                        try:
                            os.fsync(directory_fd)
                        finally:
                            os.close(directory_fd)
                    except FileExistsError:
                        pass
                    finally:
                        temp_path.unlink(missing_ok=True)
                        temp_path = None
                    if not target.exists():
                        raise ArtifactIntegrityError("artifact publish failed")
                # Re-check after a racing publisher wins the create-if-absent
                # operation. Never register metadata for a missing or
                # tampered content-addressed file.
                if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                    raise ArtifactIntegrityError("existing artifact content has been modified")
                if fencing_token is None:
                    self.store.save(artifact)
                else:
                    self.store.save_new_fenced(artifact, fencing_token=fencing_token)
                return artifact
            except Exception:
                if temp_path is not None:
                    temp_path.unlink(missing_ok=True)
                # Durable-first publication: retain a verified digest file on
                # every metadata failure. Explicit ``reclaim_unreferenced``
                # performs bounded, locked cleanup after the store is stable.
                raise

    def get(self, artifact: Artifact) -> bytes:
        path = self.path_for(artifact)
        try:
            content = path.read_bytes()
        except FileNotFoundError as exc:
            raise ArtifactIntegrityError("artifact content is missing") from exc
        if hashlib.sha256(content).hexdigest() != artifact.hash:
            raise ArtifactIntegrityError("artifact content hash does not match metadata")
        if artifact.size_bytes is not None and len(content) != artifact.size_bytes:
            raise ArtifactIntegrityError("artifact content size does not match metadata")
        return content


__all__ = ["ArtifactIntegrityError", "ArtifactLockTimeout", "ArtifactStore"]
