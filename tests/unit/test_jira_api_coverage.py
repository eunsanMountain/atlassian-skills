"""Jira REST behaviour: worklog paging, transition fields, create-meta, dev-status, epic fields."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

from atlassian_skills.core.auth import Credential
from atlassian_skills.core.config import Config
from atlassian_skills.jira.client import JiraClient

BASE_URL = "https://jira.example.com"
runner = CliRunner()


@pytest.fixture
def client() -> JiraClient:
    return JiraClient(BASE_URL, Credential(method="pat", token="test-token"))


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("ATLS_DEFAULT_JIRA_URL", BASE_URL)
    monkeypatch.setenv("ATLS_DEFAULT_JIRA_TOKEN", "test-token")
    monkeypatch.setattr("atlassian_skills.cli.jira.load_config", lambda: Config())


def _worklog(n: int) -> dict[str, Any]:
    return {"id": str(n), "timeSpent": "1h", "timeSpentSeconds": 3600, "started": f"2026-01-0{n}T09:00:00.000+0000"}


# ---------------------------------------------------------------------------
# worklog list: every page, not only the first
# ---------------------------------------------------------------------------


@respx.mock
def test_list_worklogs_follows_start_at_until_total(client: JiraClient) -> None:
    all_logs = [_worklog(n) for n in range(1, 6)]

    def page(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("startAt", "0"))
        # The server caps the page at two entries whatever the caller asks for.
        chunk = all_logs[start : start + 2]
        return httpx.Response(200, json={"startAt": start, "maxResults": 2, "total": 5, "worklogs": chunk})

    route = respx.get(f"{BASE_URL}/rest/api/2/issue/PROJ-1/worklog").mock(side_effect=page)

    result = client.list_worklogs("PROJ-1")

    assert [w.id for w in result.worklogs] == ["1", "2", "3", "4", "5"]
    assert result.total == 5
    assert [call.request.url.params["startAt"] for call in route.calls] == ["0", "2", "4"]


@respx.mock
def test_list_worklogs_single_response_without_paging_fields(client: JiraClient) -> None:
    """Control: a server that answers everything at once is asked once."""
    route = respx.get(f"{BASE_URL}/rest/api/2/issue/PROJ-1/worklog").mock(
        return_value=httpx.Response(200, json={"worklogs": [_worklog(1), _worklog(2)]})
    )

    result = client.list_worklogs("PROJ-1")

    assert [w.id for w in result.worklogs] == ["1", "2"]
    assert route.call_count == 1


def _json(route: respx.Route, index: int = 0) -> Any:
    return json.loads(route.calls[index].request.content)
