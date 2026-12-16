"""Caller-supplied identifiers stay one path segment of the endpoint the command names.

Each identifier is percent-encoded as a single segment, so `/`, `?`, `#` and `..` inside
it cannot reach another endpoint, add query parameters or cut off the rest of the path.
Ids that the API defines as numbers are refused when they are not. Every request the CLI
sends is recorded and compared with the full URL, including the encoding on the wire.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from atlassian_skills.cli.main import app
from atlassian_skills.core.auth import Credential
from atlassian_skills.core.client import BaseClient
from atlassian_skills.core.errors import ValidationError

JIRA = "https://jira.example.test"
CONF = "https://wiki.example.test"
BB = "https://git.example.test"


@pytest.fixture(autouse=True)
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.chdir(tmp_path)
    for product, url in (("JIRA", JIRA), ("CONFLUENCE", CONF), ("BITBUCKET", BB)):
        monkeypatch.setenv(f"ATLS_DEFAULT_{product}_URL", url)
        monkeypatch.setenv(f"ATLS_DEFAULT_{product}_TOKEN", "T0K")


def _run(args: list[str], response: httpx.Response | None = None) -> tuple[int, list[str], str]:
    """Run the CLI with every request answered by `response`; return exit code, sent requests, output."""
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=response or httpx.Response(204))
        result = CliRunner().invoke(app, args)
        sent = [f"{call.request.method} {call.request.url}" for call in router.calls]
    return result.exit_code, sent, result.output


# ---------------------------------------------------------------------------
# Hostile identifiers: refused before any request, or encoded inside the endpoint
# ---------------------------------------------------------------------------


def test_jira_comment_delete_fragment_in_key_stays_in_the_comment_endpoint() -> None:
    code, sent, output = _run(["jira", "comment", "delete", "PROJ-1#", "1"])
    assert sent == [f"DELETE {JIRA}/rest/api/2/issue/PROJ-1%23/comment/1"], output
    assert code == 0


def test_jira_issue_delete_traversal_in_key_stays_in_the_issue_endpoint() -> None:
    code, sent, output = _run(["jira", "issue", "delete", "X/../../other/OBJ"])
    assert sent == [f"DELETE {JIRA}/rest/api/2/issue/X%2F..%2F..%2Fother%2FOBJ"], output


def test_jira_issue_delete_query_in_key_adds_no_parameter() -> None:
    code, sent, output = _run(["jira", "issue", "delete", "PROJ-1?flag=on"])
    assert sent == [f"DELETE {JIRA}/rest/api/2/issue/PROJ-1%3Fflag%3Don"], output


def test_jira_link_delete_refuses_a_non_numeric_link_id() -> None:
    code, sent, output = _run(["jira", "link", "delete", "1/../../other/9"])
    assert sent == [], output
    assert code == 7, output


def test_jira_comment_delete_refuses_a_non_numeric_comment_id() -> None:
    code, sent, output = _run(["jira", "comment", "delete", "PROJ-1", "../1"])
    assert sent == [], output
    assert code == 7, output


def test_jira_attachment_delete_refuses_a_non_numeric_attachment_id() -> None:
    code, sent, output = _run(["jira", "attachment", "delete", "../5"])
    assert sent == [], output
    assert code == 7, output


def test_jira_watcher_remove_fragment_in_key_keeps_the_watchers_path() -> None:
    code, sent, output = _run(["jira", "watcher", "remove", "PROJ-1#", "bob"])
    assert sent == [f"DELETE {JIRA}/rest/api/2/issue/PROJ-1%23/watchers?username=bob"], output


def test_confluence_page_delete_refuses_a_traversal_page_id() -> None:
    code, sent, output = _run(["confluence", "page", "delete", "../other/OBJ"])
    assert sent == [], output
    assert code == 7, output


def test_confluence_page_delete_refuses_a_query_in_the_page_id() -> None:
    code, sent, output = _run(["confluence", "page", "delete", "123?flag=on"])
    assert sent == [], output
    assert code == 7, output


def test_confluence_attachment_delete_refuses_a_traversal_id() -> None:
    code, sent, output = _run(["confluence", "attachment", "delete", "../123"])
    assert sent == [], output
    assert code == 7, output


def test_confluence_page_move_refuses_a_non_numeric_page_id() -> None:
    code, sent, output = _run(["confluence", "page", "move", "1/../2?x=", "--target", "2"])
    assert sent == [], output
    assert code == 7, output


def test_bitbucket_pr_unapprove_fragment_in_repo_stays_in_the_approve_endpoint() -> None:
    code, sent, output = _run(["bitbucket", "pr", "unapprove", "PRJ", "repo#", "1"])
    assert sent == [f"DELETE {BB}/rest/api/1.0/projects/PRJ/repos/repo%23/pull-requests/1/approve"], output


def test_bitbucket_pr_unapprove_traversal_in_project_stays_in_the_approve_endpoint() -> None:
    code, sent, output = _run(["bitbucket", "pr", "unapprove", "X/../y?z=1#", "r", "1"])
    assert sent == [f"DELETE {BB}/rest/api/1.0/projects/X%2F..%2Fy%3Fz%3D1%23/repos/r/pull-requests/1/approve"], output


def test_bitbucket_file_get_refuses_a_traversal_path() -> None:
    code, sent, output = _run(["bitbucket", "file", "get", "PRJ", "repo", "../../../../../../other/resource"])
    assert sent == [], output
    assert code == 7, output


def test_bitbucket_file_get_encodes_each_path_segment() -> None:
    code, sent, output = _run(
        ["bitbucket", "file", "get", "PRJ", "repo", "docs/a b#?.md"],
        httpx.Response(200, text="x", headers={"content-type": "text/plain"}),
    )
    assert sent == [f"GET {BB}/rest/api/1.0/projects/PRJ/repos/repo/raw/docs/a%20b%23%3F.md"], output
    assert code == 0, output


def test_bitbucket_pr_diff_refuses_a_traversal_path() -> None:
    code, sent, output = _run(["bitbucket", "pr", "diff", "PRJ", "repo", "1", "--path", "../x"])
    assert sent == [], output
    assert code == 7, output


# ---------------------------------------------------------------------------
# Positive controls: ordinary identifiers produce the URLs they always did
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["jira", "issue", "delete", "PROJ-1"], f"DELETE {JIRA}/rest/api/2/issue/PROJ-1"),
        (["jira", "comment", "delete", "PROJ-1", "10100"], f"DELETE {JIRA}/rest/api/2/issue/PROJ-1/comment/10100"),
        (["jira", "link", "delete", "10001"], f"DELETE {JIRA}/rest/api/2/issueLink/10001"),
        (["jira", "attachment", "delete", "10200"], f"DELETE {JIRA}/rest/api/2/attachment/10200"),
        (
            ["jira", "watcher", "remove", "PROJ-1", "bob"],
            f"DELETE {JIRA}/rest/api/2/issue/PROJ-1/watchers?username=bob",
        ),
        (["confluence", "page", "delete", "123456"], f"DELETE {CONF}/rest/api/content/123456"),
        (["confluence", "attachment", "delete", "att98765"], f"DELETE {CONF}/rest/api/content/att98765"),
        (
            ["bitbucket", "pr", "unapprove", "PRJ", "my-repo", "7"],
            f"DELETE {BB}/rest/api/1.0/projects/PRJ/repos/my-repo/pull-requests/7/approve",
        ),
    ],
)
def test_ordinary_identifiers_keep_their_urls(args: list[str], expected: str) -> None:
    code, sent, output = _run(args)
    assert sent == [expected], output
    assert code == 0, output


def test_bitbucket_file_get_keeps_a_nested_path() -> None:
    code, sent, output = _run(
        ["bitbucket", "file", "get", "PRJ", "repo", "src/pkg/mod.py", "--ref", "main"],
        httpx.Response(200, text="x", headers={"content-type": "text/plain"}),
    )
    assert sent == [f"GET {BB}/rest/api/1.0/projects/PRJ/repos/repo/raw/src/pkg/mod.py?at=main"], output
    assert code == 0, output


def test_confluence_search_follows_a_relative_next_link_with_a_query() -> None:
    first = {
        "results": [{"content": {"id": "1", "title": "a", "type": "page"}}],
        "totalSize": 2,
        "_links": {"next": "/rest/api/search?cql=type%3Dpage&limit=2&start=1"},
    }
    second = {"results": [{"content": {"id": "2", "title": "b", "type": "page"}}], "_links": {}}
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{CONF}/rest/api/search", params={"start": "1"}).mock(return_value=httpx.Response(200, json=second))
        router.get(f"{CONF}/rest/api/search").mock(return_value=httpx.Response(200, json=first))
        result = CliRunner().invoke(
            app, ["confluence", "page", "search", "type=page", "--limit", "2", "--format", "json"]
        )
        sent = [str(call.request.url) for call in router.calls]
    assert result.exit_code == 0, result.output
    assert sent[1] == f"{CONF}/rest/api/search?cql=type%3Dpage&limit=2&start=1"


# ---------------------------------------------------------------------------
# Dry run shows the URL the request would use
# ---------------------------------------------------------------------------


def test_dry_run_prints_the_encoded_url() -> None:
    code, sent, output = _run(["jira", "issue", "delete", "X/../y", "--dry-run"])
    assert sent == []
    assert f"[DRY RUN] DELETE {JIRA}/rest/api/2/issue/X%2F..%2Fy" in output, output


def test_dry_run_refuses_what_the_request_would_refuse() -> None:
    code, sent, output = _run(["confluence", "page", "delete", "../7", "--dry-run", "--format", "json"])
    assert sent == []
    assert code == 7, output
    assert json.loads(output)["error"]["code"] == "VALIDATION"


def test_bitbucket_dry_run_prints_the_encoded_url() -> None:
    code, sent, output = _run(["bitbucket", "pr", "unapprove", "PRJ", "repo#", "1", "--dry-run"])
    assert sent == []
    assert f"[DRY RUN] DELETE {BB}/rest/api/1.0/projects/PRJ/repos/repo%23/pull-requests/1/approve" in output, output


# ---------------------------------------------------------------------------
# Central guard in BaseClient.request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/rest/api/2/issue/X/../../y",
        "/rest/api/2/issue/./PROJ-1",
        "/rest/api/2/issue/PROJ-1/%2e%2e/x",
        # A path parameter after `;` does not stop some servers reading the segment as a dot segment.
        "/rest/api/2/issue/X/..;x/..;/y",
        "/rest/api/2/issue/.;x/PROJ-1",
        "/rest/api/2/issue/X/%2e%2e%3bx/y",
        "/rest/api/2/issue/PROJ-1?flag=on",
        "/rest/api/2/issue/PROJ-1#/comment/1",
    ],
)
def test_request_refuses_dot_segments_and_raw_query_or_fragment(path: str) -> None:
    client = BaseClient(JIRA, Credential(method="pat", token="T"))
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=httpx.Response(204))
        with pytest.raises(ValidationError):
            client.request("DELETE", path)
        assert router.calls.call_count == 0


def test_json_error_envelope_for_a_refused_identifier() -> None:
    code, sent, output = _run(["jira", "link", "delete", "1/../x", "--format", "json"])
    assert sent == []
    assert code == 7
    assert json.loads(output)["error"]["code"] == "VALIDATION"
