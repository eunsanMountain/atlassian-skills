"""Jira REST behaviour: worklog paging, transition fields, create-meta, dev-status, epic fields."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

from atlassian_skills.cli.main import app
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


# ---------------------------------------------------------------------------
# issue transitions: required fields and allowed values
# ---------------------------------------------------------------------------

_TRANSITIONS_WITH_FIELDS = {
    "transitions": [
        {
            "id": "31",
            "name": "Resolve",
            "to": {"name": "Resolved"},
            "fields": {
                "resolution": {
                    "required": True,
                    "name": "Resolution",
                    "schema": {"type": "resolution", "system": "resolution"},
                    "allowedValues": [
                        {"self": "https://jira.example.com/rest/api/2/resolution/1", "id": "1", "name": "Fixed"},
                        {"self": "https://jira.example.com/rest/api/2/resolution/2", "id": "2", "name": "Won't Fix"},
                    ],
                },
                "customfield_10100": {
                    "required": True,
                    "name": "Root cause",
                    "allowedValues": [{"id": "10200", "value": "Config"}],
                },
                "comment": {"required": False, "name": "Comment", "operations": ["add"]},
            },
        },
        {"id": "11", "name": "Start", "to": {"name": "In Progress"}},
    ]
}


@respx.mock
def test_get_transitions_asks_for_and_keeps_transition_fields(client: JiraClient) -> None:
    route = respx.get(f"{BASE_URL}/rest/api/2/issue/PROJ-1/transitions").mock(
        return_value=httpx.Response(200, json=_TRANSITIONS_WITH_FIELDS)
    )

    transitions = client.get_transitions("PROJ-1")

    assert route.calls[0].request.url.params.get("expand") == "transitions.fields"
    resolve = transitions[0]
    assert resolve.fields["resolution"].required is True
    assert [(v.id, v.name) for v in resolve.fields["resolution"].allowed_values] == [("1", "Fixed"), ("2", "Won't Fix")]
    assert [(v.id, v.name) for v in resolve.fields["customfield_10100"].allowed_values] == [("10200", "Config")]
    assert resolve.fields["comment"].required is False
    assert transitions[1].fields == {}


@respx.mock
def test_issue_transitions_compact_lists_required_fields_with_values(cli_env: None) -> None:
    respx.get(f"{BASE_URL}/rest/api/2/issue/PROJ-1/transitions").mock(
        return_value=httpx.Response(200, json=_TRANSITIONS_WITH_FIELDS)
    )

    result = runner.invoke(app, ["jira", "issue", "transitions", "PROJ-1"])

    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "31 | Resolve | Resolved | required: resolution=Fixed,Won't Fix; customfield_10100=Config"
    assert lines[1] == "11 | Start | In Progress"
    assert "comment" not in result.output


def _json(route: respx.Route, index: int = 0) -> Any:
    return json.loads(route.calls[index].request.content)
