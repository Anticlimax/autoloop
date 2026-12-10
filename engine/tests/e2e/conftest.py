"""Reuse the existing isolated engine fixtures and register the T2 marker locally."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def pytest_configure(config):
    config.addinivalue_line("markers", "slow: representative end-to-end release gate")
