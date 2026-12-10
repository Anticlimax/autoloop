"""Compatibility entry point for the original release module."""

import sys

from .hosts.t3 import t3_server as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main())

sys.modules[__name__] = _implementation
