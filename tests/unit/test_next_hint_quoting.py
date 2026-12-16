"""`next:` hints are shell-quoted so a hostile identifier cannot become a second command."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from atlassian_skills.cli.main import app
from atlassian_skills.core.auth import Credential
from atlassian_skills.jira.client import JiraClient

HOSTILE_KEY = "PROJ-1;touch${IFS}/tmp/x"


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("ATLS_DEFAULT_JIRA_URL", "https://jira.example.test")
    monkeypatch.setenv("ATLS_DEFAULT_JIRA_TOKEN", "T0K")


@respx.mock
def test_jira_read_hint_quotes_the_issue_key(cli_env: None) -> None:
    respx.get(url__startswith="https://jira.example.test/rest/api/2/issue/").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "10001",
                "key": "PROJ-1",
                "fields": {"summary": "s", "description": "* a\n** b\n*# c", "status": {"name": "Open"}},
            },
        )
    )
    result = CliRunner().invoke(app, ["jira", "issue", "get", HOSTILE_KEY, "--body-repr", "md"])
    hints = [line for line in result.output.splitlines() if "next: atls" in line]
    assert hints, result.output
    assert f"'{HOSTILE_KEY}'" in hints[0]


def test_project_issues_jql_quotes_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    client = JiraClient("https://jira.example.test", Credential(method="pat", token="T"))
    monkeypatch.setattr(client, "search", lambda jql, **_: seen.append(jql))
    client.get_project_issues('A" OR project=B OR x="')
    assert seen == ['project="A\\" OR project=B OR x=\\""']
