"""Every command that changes or removes something remote can show its request first.

`--dry-run` prints the method and the URL the request would use and sends nothing --
not even the read a command makes before its write.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from atlassian_skills.cli.main import app

JIRA = "https://jira.example.test"
CONF = "https://wiki.example.test"


@pytest.fixture(autouse=True)
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    for product, url in (("JIRA", JIRA), ("CONFLUENCE", CONF)):
        monkeypatch.setenv(f"ATLS_DEFAULT_{product}_URL", url)
        monkeypatch.setenv(f"ATLS_DEFAULT_{product}_TOKEN", "T0K")


def _run(args: list[str]) -> tuple[int, list[str], str]:
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=httpx.Response(200, json={}))
        result = CliRunner().invoke(app, args)
        sent = [f"{call.request.method} {call.request.url}" for call in router.calls]
    return result.exit_code, sent, result.output


CASES = [
    (["jira", "link", "delete", "10001"], [f"DELETE {JIRA}/rest/api/2/issueLink/10001"]),
    (["jira", "attachment", "delete", "2001"], [f"DELETE {JIRA}/rest/api/2/attachment/2001"]),
    (["jira", "watcher", "add", "PROJ-1", "alice"], [f"POST {JIRA}/rest/api/2/issue/PROJ-1/watchers"]),
    (
        ["jira", "watcher", "remove", "PROJ-1", "alice"],
        [f"DELETE {JIRA}/rest/api/2/issue/PROJ-1/watchers?username=alice"],
    ),
    (["jira", "comment", "edit", "PROJ-1", "10", "--body", "hi"], [f"PUT {JIRA}/rest/api/2/issue/PROJ-1/comment/10"]),
    (
        ["jira", "worklog", "add", "PROJ-1", "--time-spent-seconds", "60"],
        [f"POST {JIRA}/rest/api/2/issue/PROJ-1/worklog"],
    ),
    (
        ["jira", "link", "remote-create", "PROJ-1", "--url", "https://example.org/x", "--title", "X"],
        [f"POST {JIRA}/rest/api/2/issue/PROJ-1/remotelink"],
    ),
    (
        ["jira", "epic", "link", "PROJ-2", "--epic-key", "PROJ-1", "--epic-field-id", "customfield_10008"],
        [f"PUT {JIRA}/rest/api/2/issue/PROJ-2"],
    ),
    (["jira", "sprint", "create", "--name", "S1", "--board-id", "3"], [f"POST {JIRA}/rest/agile/1.0/sprint"]),
    (["jira", "sprint", "update", "5", "--name", "S2"], [f"PUT {JIRA}/rest/agile/1.0/sprint/5"]),
    (["jira", "sprint", "add-issues", "5", "PROJ-1", "PROJ-2"], [f"POST {JIRA}/rest/agile/1.0/sprint/5/issue"]),
    (["jira", "project", "versions-create", "-p", "PROJ", "--name", "1.0"], [f"POST {JIRA}/rest/api/2/version"]),
    (["confluence", "attachment", "delete", "att123"], [f"DELETE {CONF}/rest/api/content/att123"]),
    (["confluence", "attachment", "upload", "100", "a.txt"], [f"POST {CONF}/rest/api/content/100/child/attachment"]),
    (
        ["confluence", "attachment", "upload-batch", "100", "a.txt", "b.txt"],
        [f"POST {CONF}/rest/api/content/100/child/attachment"] * 2,
    ),
    (
        ["confluence", "page", "move", "100", "--target", "200"],
        [f"POST {CONF}/rest/api/content/100/move/append/target/200"],
    ),
    (["confluence", "label", "add", "100", "one", "two"], [f"POST {CONF}/rest/api/content/100/label"]),
]


@pytest.mark.parametrize(("args", "requests"), CASES, ids=[" ".join(args[:3]) for args, _ in CASES])
def test_dry_run_prints_the_request_and_sends_nothing(args: list[str], requests: list[str]) -> None:
    code, sent, output = _run([*args, "--dry-run"])

    assert code == 0, output
    assert sent == []
    assert [line.removeprefix("[DRY RUN] ") for line in output.splitlines() if line.startswith("[DRY RUN]")] == (
        requests
    )


@pytest.mark.parametrize(("args", "requests"), CASES, ids=[" ".join(args[:3]) for args, _ in CASES])
def test_without_dry_run_the_same_request_is_sent(args: list[str], requests: list[str]) -> None:
    """Control: the printed request is the one the command sends."""
    code, sent, output = _run(args)

    assert [request for request in sent if not request.startswith("GET ")] == requests, output


def test_dry_run_shows_the_body_it_would_send() -> None:
    code, sent, output = _run(["jira", "watcher", "add", "PROJ-1", "alice", "--dry-run"])

    assert sent == []
    assert 'Body: "alice"' in output or "Body: alice" in output


def test_upload_batch_dry_run_in_json_is_one_document() -> None:
    code, sent, output = _run(
        ["confluence", "attachment", "upload-batch", "100", "a.txt", "b.txt", "--dry-run", "--format", "json"]
    )

    assert code == 0, output
    assert sent == []
    payload = json.loads(output)
    assert [item["url"] for item in payload] == [f"{CONF}/rest/api/content/100/child/attachment"] * 2


def test_dry_run_still_refuses_an_identifier_the_request_would_refuse() -> None:
    code, sent, output = _run(["jira", "link", "delete", "1/../9", "--dry-run"])

    assert sent == []
    assert code == 7, output
