#!/usr/bin/env python3
"""Pytest configuration ensuring default telemetry never writes to production paths."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_default_telemetry_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect default telemetry directory to tmp_path unless explicitly overridden."""
    if not os.environ.get("AGY_BRIDGE_TELEMETRY_DIR", "").strip():
        monkeypatch.setenv(
            "AGY_BRIDGE_DEFAULT_TELEMETRY_DIR",
            str(tmp_path / "_pytest_telemetry"),
        )
