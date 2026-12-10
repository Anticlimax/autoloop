"""Run host checks in a process group that a workspace emergency stop can cancel."""

import os
import signal
import subprocess
from contextvars import ContextVar
from time import monotonic

cancel_check = ContextVar("cancel_workspace_check", default=None)


def run(argv, *, timeout, **kwargs):
    cancelled = cancel_check.get()
    if cancelled is None:
        return subprocess.run(argv, timeout=timeout, **kwargs)
    with subprocess.Popen(argv, start_new_session=True, **kwargs) as process:
        deadline = monotonic() + timeout
        last_timeout = None
        try:
            while not cancelled():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(
                        argv, timeout,
                        output=last_timeout.output if last_timeout else None,
                        stderr=last_timeout.stderr if last_timeout else None,
                    )
                try:
                    stdout, stderr = process.communicate(timeout=min(remaining, 0.25))
                    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
                except subprocess.TimeoutExpired as exc:
                    last_timeout = exc
            raise InterruptedError("workspace host check stopped")
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise
