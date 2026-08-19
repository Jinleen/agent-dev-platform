"""有界、跨进程的文件锁工具。

所有会影响控制面可用性的本地文件锁都通过这里获取。Linux 是第一版
正式支持平台；非阻塞轮询让持锁进程异常挂起时调用方仍能回到结构化的
超时错误，而不是永久阻塞请求线程或 daemon 维护线程。
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import fcntl
import time
from typing import Iterator


class FileLockTimeout(TimeoutError):
    """文件锁在约定的 SLA 内无法取得。"""

    def __init__(self, resource: str, timeout_seconds: float) -> None:
        self.resource = resource
        self.timeout_seconds = float(timeout_seconds)
        super().__init__(
            f"file lock timed out after {self.timeout_seconds:.3f}s: {resource}"
        )


@contextmanager
def bounded_flock(
    descriptor: int,
    *,
    timeout_seconds: float,
    resource: str,
    poll_seconds: float = 0.05,
) -> Iterator[None]:
    """在有限时间内取得独占 flock，并在退出时释放。

    ``LOCK_NB`` 只改变等待方式，不改变跨进程互斥语义。EINTR 会重试，
    EACCES/EAGAIN 表示仍被其他进程持有；其他错误原样传播，避免把文件
    系统损坏误报成普通竞争。
    """
    timeout = float(timeout_seconds)
    if timeout <= 0:
        raise ValueError("timeout_seconds must be positive")
    poll = max(0.001, float(poll_seconds))
    deadline = time.monotonic() + timeout
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except InterruptedError:
                continue
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FileLockTimeout(resource, timeout) from exc
                time.sleep(min(poll, remaining))
        yield
    finally:
        if acquired:
            fcntl.flock(descriptor, fcntl.LOCK_UN)


__all__ = ["FileLockTimeout", "bounded_flock"]
