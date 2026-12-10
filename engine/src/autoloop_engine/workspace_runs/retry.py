"""Retry timing shared by workspace verification and release readback."""

import errno
import subprocess
from datetime import timedelta
from http.client import RemoteDisconnected
from socket import EAI_AGAIN, gaierror
from urllib.error import HTTPError, URLError

from ..db.ledger import _timestamp
from ..merge.worktree import DetachedCheckoutError

EVIDENCE_POLL = timedelta(minutes=5)

_TRANSIENT = {
    errno.EAGAIN, errno.EBUSY, errno.ECONNABORTED, errno.ECONNREFUSED,
    errno.ECONNRESET, errno.EHOSTUNREACH, errno.ENETDOWN, errno.ENETUNREACH,
    errno.ETIMEDOUT, errno.EPIPE,
}


def transient_error(error):
    if isinstance(error, DetachedCheckoutError):
        error = error.__cause__
    if isinstance(error, HTTPError):
        return error.code in {408, 429, 502, 503, 504}
    if isinstance(error, URLError):
        error = error.reason
    return (
        isinstance(error, (TimeoutError, subprocess.TimeoutExpired, RemoteDisconnected))
        or isinstance(error, gaierror) and error.errno == EAI_AGAIN
        or isinstance(error, OSError) and error.errno in _TRANSIENT
    )


def retry_at(now, failures):
    return _timestamp(now + timedelta(seconds=min(15 * 2 ** min(failures - 1, 5), 300)))
