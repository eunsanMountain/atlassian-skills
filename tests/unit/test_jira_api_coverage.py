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


# ---------------------------------------------------------------------------
# field options: per-project create-meta, older endpoint only where it is missing
# ---------------------------------------------------------------------------

_ISSUETYPES = {
    "startAt": 0,
    "maxResults": 50,
    "total": 2,
    "isLast": True,
    "values": [{"id": "10001", "name": "Task"}, {"id": "10004", "name": "Bug"}],
}


@respx.mock
def test_field_options_use_per_project_createmeta_and_page_through_fields(client: JiraClient) -> None:
    respx.get(f"{BASE_URL}/rest/api/2/issue/createmeta/PROJ/issuetypes").mock(
        return_value=httpx.Response(200, json=_ISSUETYPES)
    )

    def fields_page(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("startAt", "0"))
        pages = {
            0: [{"fieldId": "summary", "required": True, "name": "Summary"}],
            1: [
                {
                    "fieldId": "priority",
                    "required": False,
                    "name": "Priority",
                    "allowedValues": [{"id": "1", "name": "Highest"}, {"id": "3", "name": "Medium"}],
                }
            ],
        }
        return httpx.Response(
            200, json={"startAt": start, "maxResults": 1, "total": 2, "isLast": start >= 1, "values": pages[start]}
        )

    fields_route = respx.get(f"{BASE_URL}/rest/api/2/issue/createmeta/PROJ/issuetypes/10004").mock(
        side_effect=fields_page
    )
    legacy = respx.get(f"{BASE_URL}/rest/api/2/issue/createmeta")

    options = client.get_field_options("priority", "PROJ", "bug")

    assert [o["name"] for o in options] == ["Highest", "Medium"]
    assert fields_route.call_count == 2
    assert legacy.call_count == 0


@respx.mock
def test_field_options_fall_back_to_legacy_createmeta_on_404(client: JiraClient) -> None:
    respx.get(f"{BASE_URL}/rest/api/2/issue/createmeta/PROJ/issuetypes").mock(
        return_value=httpx.Response(404, json={"errorMessages": ["null for uri"]})
    )
    legacy = respx.get(f"{BASE_URL}/rest/api/2/issue/createmeta").mock(
        return_value=httpx.Response(
            200,
            json={
                "projects": [
                    {
                        "key": "PROJ",
                        "issuetypes": [
                            {"name": "Bug", "fields": {"priority": {"allowedValues": [{"id": "1", "name": "Highest"}]}}}
                        ],
                    }
                ]
            },
        )
    )

    options = client.get_field_options("priority", "PROJ", "Bug")

    assert [o["name"] for o in options] == ["Highest"]
    assert legacy.calls[0].request.url.params["issuetypeNames"] == "Bug"


@respx.mock
def test_field_options_refuse_an_issue_type_name_the_project_has_twice(client: JiraClient) -> None:
    from atlassian_skills.core.errors import ValidationError

    respx.get(f"{BASE_URL}/rest/api/2/issue/createmeta/PROJ/issuetypes").mock(
        return_value=httpx.Response(
            200,
            json={"total": 2, "values": [{"id": "1", "name": "Bug"}, {"id": "2", "name": "bug"}]},
        )
    )

    with pytest.raises(ValidationError) as excinfo:
        client.get_field_options("priority", "PROJ", "Bug")

    assert excinfo.value.context == {"reason": "issuetype_name_ambiguous", "issuetype_ids": ["1", "2"]}


# ---------------------------------------------------------------------------
# dev-status: application type spelling, failures reported per type
# ---------------------------------------------------------------------------


@respx.mock
def test_dev_info_uses_dev_status_application_type_spelling(client: JiraClient) -> None:
    route = respx.get(f"{BASE_URL}/rest/dev-status/1.0/issue/detail").mock(
        return_value=httpx.Response(200, json={"errors": [], "detail": []})
    )

    client.get_dev_info("10001")

    sent = {call.request.url.params["applicationType"] for call in route.calls}
    assert sent == {"stash", "bitbucket", "GitHub", "GitLab"}


@respx.mock
def test_dev_info_reports_a_failed_application_type_and_keeps_the_rest(client: JiraClient) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params["applicationType"] == "GitHub":
            return httpx.Response(403, json={"errorMessages": ["No permission"]})
        if request.url.params["applicationType"] == "stash" and request.url.params["dataType"] == "repository":
            return httpx.Response(200, json={"errors": [], "detail": [{"repositories": [{"name": "core"}]}]})
        return httpx.Response(200, json={"errors": [], "detail": []})

    respx.get(f"{BASE_URL}/rest/dev-status/1.0/issue/detail").mock(side_effect=answer)

    result = client.get_dev_info("10001")

    assert result["detail"] == [{"repositories": [{"name": "core"}]}]
    assert {(f["applicationType"], f["dataType"], f["http_status"]) for f in result["failures"]} == {
        ("GitHub", "repository", 403),
        ("GitHub", "pullrequest", 403),
        ("GitHub", "branch", 403),
    }
    assert all(f["message"] == "No permission" for f in result["failures"])


@respx.mock
def test_dev_info_compact_names_failed_application_types(cli_env: None) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params["applicationType"] == "GitLab" and request.url.params["dataType"] == "branch":
            return httpx.Response(404, json={"errorMessages": ["not found"]})
        return httpx.Response(200, json={"errors": [], "detail": []})

    respx.get(f"{BASE_URL}/rest/dev-status/1.0/issue/detail").mock(side_effect=answer)

    result = runner.invoke(app, ["jira", "dev-info", "get", "10001"])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == ["(no dev info)", "failed: GitLab/branch (404)"]


# ---------------------------------------------------------------------------
# epic link: find the Epic Link field by its schema when no id is given
# ---------------------------------------------------------------------------

_FIELDS = [
    {"id": "summary", "name": "Summary", "custom": False, "schema": {"type": "string", "system": "summary"}},
    {
        "id": "customfield_10008",
        "name": "에픽 링크",
        "custom": True,
        "schema": {"type": "any", "custom": "com.pyxis.greenhopper.jira:gh-epic-link", "customId": 10008},
    },
    {
        "id": "customfield_10009",
        "name": "Epic Name",
        "custom": True,
        "schema": {"type": "string", "custom": "com.pyxis.greenhopper.jira:gh-epic-label", "customId": 10009},
    },
]


@respx.mock
def test_epic_link_without_field_id_uses_the_gh_epic_link_field(cli_env: None) -> None:
    respx.get(f"{BASE_URL}/rest/api/2/field").mock(return_value=httpx.Response(200, json=_FIELDS))
    put = respx.put(f"{BASE_URL}/rest/api/2/issue/PROJ-2").mock(return_value=httpx.Response(204))

    result = runner.invoke(app, ["jira", "epic", "link", "PROJ-2", "--epic-key", "PROJ-1"])

    assert result.exit_code == 0, result.output
    assert _json(put) == {"fields": {"customfield_10008": "PROJ-1"}}


@respx.mock
def test_epic_link_dry_run_previews_the_discovered_field(cli_env: None) -> None:
    respx.get(f"{BASE_URL}/rest/api/2/field").mock(return_value=httpx.Response(200, json=_FIELDS))
    put = respx.put(f"{BASE_URL}/rest/api/2/issue/PROJ-2")

    result = runner.invoke(app, ["jira", "epic", "link", "PROJ-2", "--epic-key", "PROJ-1", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "customfield_10008" in result.output
    assert put.call_count == 0


@respx.mock
def test_epic_link_with_field_id_does_not_look_it_up(cli_env: None) -> None:
    """Control: an explicit id is used as given."""
    fields = respx.get(f"{BASE_URL}/rest/api/2/field")
    put = respx.put(f"{BASE_URL}/rest/api/2/issue/PROJ-2").mock(return_value=httpx.Response(204))

    result = runner.invoke(
        app, ["jira", "epic", "link", "PROJ-2", "--epic-key", "PROJ-1", "--epic-field-id", "customfield_1"]
    )

    assert result.exit_code == 0, result.output
    assert _json(put) == {"fields": {"customfield_1": "PROJ-1"}}
    assert fields.call_count == 0


@respx.mock
def test_epic_link_without_an_epic_link_field_asks_for_the_id(cli_env: None) -> None:
    respx.get(f"{BASE_URL}/rest/api/2/field").mock(return_value=httpx.Response(200, json=_FIELDS[:1]))
    put = respx.put(f"{BASE_URL}/rest/api/2/issue/PROJ-2")

    result = runner.invoke(app, ["jira", "epic", "link", "PROJ-2", "--epic-key", "PROJ-1"])

    assert result.exit_code != 0
    assert "--epic-field-id" in result.output
    assert put.call_count == 0


def _json(route: respx.Route, index: int = 0) -> Any:
    return json.loads(route.calls[index].request.content)
