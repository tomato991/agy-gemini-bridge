#!/usr/bin/env python3
"""Regression tests for the three critical bridge/autopilot/sync-queue fixes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_BRIDGE_DIR = str(Path(__file__).resolve().parent)
if _BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _BRIDGE_DIR)

import autopilot  # noqa: E402
import bridge  # noqa: E402


def _mk_tmp(prefix: str) -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix=prefix)


# --------------------------------------------------------------------------- #
# B1: _effective_synthetic must be side-effect free
# --------------------------------------------------------------------------- #
class EffectiveSyntheticPureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = os.environ.get("AGY_BRIDGE_SYNTHETIC")

    def tearDown(self) -> None:
        if self._saved is None:
            os.environ.pop("AGY_BRIDGE_SYNTHETIC", None)
        else:
            os.environ["AGY_BRIDGE_SYNTHETIC"] = self._saved

    def test_truth_table(self) -> None:
        # env unset
        os.environ.pop("AGY_BRIDGE_SYNTHETIC", None)
        self.assertTrue(bridge._effective_synthetic(True))
        self.assertFalse(bridge._effective_synthetic(False))
        # env "0"
        os.environ["AGY_BRIDGE_SYNTHETIC"] = "0"
        self.assertTrue(bridge._effective_synthetic(True))
        self.assertFalse(bridge._effective_synthetic(False))
        # env "1"
        os.environ["AGY_BRIDGE_SYNTHETIC"] = "1"
        self.assertTrue(bridge._effective_synthetic(True))
        self.assertTrue(bridge._effective_synthetic(False))
        # flag wins over env in all cases
        os.environ["AGY_BRIDGE_SYNTHETIC"] = "0"
        self.assertTrue(bridge._effective_synthetic(True))

    def test_alternating_calls_do_not_pollute_env(self) -> None:
        os.environ.pop("AGY_BRIDGE_SYNTHETIC", None)
        env_before = dict(os.environ)
        results = [
            bridge._effective_synthetic(True),   # synthetic
            bridge._effective_synthetic(False),  # real
            bridge._effective_synthetic(True),   # synthetic
            bridge._effective_synthetic(False),  # real
        ]
        self.assertEqual(results, [True, False, True, False])
        self.assertNotIn("AGY_BRIDGE_SYNTHETIC", os.environ)
        self.assertEqual(dict(os.environ), env_before)
