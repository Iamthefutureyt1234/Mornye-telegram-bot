"""Tests for the .env loading step in bot.main (python-dotenv wiring).

Uses throwaway variable names so the real test environment is never polluted;
``monkeypatch.chdir`` scopes the working directory to the test.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from bot.main import _load_env_file


def test_load_env_file_reads_local_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "MORNYE_TEST_ENV_LOADED"
    monkeypatch.delenv(key, raising=False)
    (tmp_path / ".env").write_text(f"{key}=yes\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert _load_env_file() is True
    assert os.environ.get(key) == "yes"
    monkeypatch.delenv(key, raising=False)


def test_load_env_file_keeps_real_environment_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "MORNYE_TEST_ENV_PRECEDENCE"
    monkeypatch.setenv(key, "from-shell")
    (tmp_path / ".env").write_text(f"{key}=from-file\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    _load_env_file()
    assert os.environ[key] == "from-shell"
    monkeypatch.delenv(key, raising=False)


def test_load_env_file_without_dotenv_returns_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _load_env_file() is False
