# Author: Ching Kao
# Student ID: 85768427
"""Shared fixtures for API tests."""
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from ai_coder.config import Settings
from ai_coder.main import create_app


@pytest.fixture
def browser_test_install(monkeypatch):
    """Stub npm in graph tests that plan browser files.

    The browser starter creates styles.css, so the workflow also provisions
    Stylelint. npm is stubbed, so the package is never installed; the CSS
    check is stubbed to pass. Tests of Stylelint routing replace it themselves.
    """
    install = AsyncMock(return_value="Workspace npm dependencies installed.")
    monkeypatch.setattr("ai_coder.orchestration.tdd.install_approved_packages", install)
    monkeypatch.setattr(
        "ai_coder.workspaces.style_checks._run_command",
        AsyncMock(return_value=(0, False, "CSS passed Stylelint.")),
    )
    return install


@pytest.fixture
def settings(tmp_path) -> Settings:
    """Settings that keep all runtime data inside the test's temporary folder."""
    return Settings(workspaces_root=tmp_path / "workspaces",
                    chat_record_path=tmp_path / "records" / "chat.jsonl",
                    llm_record_path=tmp_path / "records" / "llm.jsonl")


@pytest.fixture
def client(settings):
    # The context manager runs the app's startup and shutdown hooks.
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def assert_error(response, status: int, code: str) -> None:
    """Assert the uniform error shape from docs/interfaces.md."""
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"]["code"] == code
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
