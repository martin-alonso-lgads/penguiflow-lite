"""Tests for conftest."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Ensure repository root (where examples/ lives) is on sys.path for test
# imports.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


@pytest.fixture
def openai_test_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set a fake ``OPENAI_API_KEY`` so native OpenAI clients can be built.

    Native adapters check provider credentials when the planner builds them,
    and a placeholder model string such as ``"stub-model"`` routes to
    OpenAI. Nothing is sent: tests that use this replace the client or never
    call it.
    """
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
