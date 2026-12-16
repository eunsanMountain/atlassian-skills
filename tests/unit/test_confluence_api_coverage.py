"""Confluence REST behaviour: content types, comment metadata, page id input, hints."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from atlassian_skills.cli.main import app
from atlassian_skills.confluence.client import ConfluenceClient
from atlassian_skills.core.auth import Credential
from atlassian_skills.core.config import Config

BASE_URL = "https://confluence.example.com"
runner = CliRunner()


@pytest.fixture
def client() -> ConfluenceClient:
    return ConfluenceClient(BASE_URL, Credential(method="pat", token="test-token"))


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("ATLS_DEFAULT_CONFLUENCE_URL", BASE_URL)
    monkeypatch.setenv("ATLS_DEFAULT_CONFLUENCE_TOKEN", "test-token")
    monkeypatch.setattr("atlassian_skills.cli.confluence.load_config", lambda: Config())


# ---------------------------------------------------------------------------
# attachment upload: same-name refusal
# ---------------------------------------------------------------------------


@respx.mock
def test_single_upload_of_an_existing_name_points_at_upload_batch_version(cli_env: None, tmp_path: Path) -> None:
    source = tmp_path / "diagram.png"
    source.write_bytes(b"\x89PNG")
    respx.post(f"{BASE_URL}/rest/api/content/100/child/attachment").mock(
        return_value=httpx.Response(
            400,
            json={
                "statusCode": 400,
                "message": "Cannot add a new attachment with same file name as an existing attachment: diagram.png",
            },
        )
    )

    result = runner.invoke(app, ["confluence", "attachment", "upload", "100", str(source)])

    assert result.exit_code != 0
    assert "upload-batch" in result.output
    assert "--if-exists version" in result.output


@respx.mock
def test_other_upload_400_gets_no_upload_batch_hint(cli_env: None, tmp_path: Path) -> None:
    """Control: only the same-name refusal is answered with the versioning hint."""
    source = tmp_path / "diagram.png"
    source.write_bytes(b"\x89PNG")
    respx.post(f"{BASE_URL}/rest/api/content/100/child/attachment").mock(
        return_value=httpx.Response(400, json={"statusCode": 400, "message": "Attachment is too large"})
    )

    result = runner.invoke(app, ["confluence", "attachment", "upload", "100", str(source)])

    assert result.exit_code != 0
    assert "upload-batch" not in result.output


def _json(route: respx.Route, index: int = 0) -> dict:
    return json.loads(route.calls[index].request.content)
