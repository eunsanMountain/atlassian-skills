"""A local record publishes only to the site and object it was pulled from.

The storage sidecar and the Jira description binding both say where a file came
from. A push that reads the record and ignores the site in it publishes a file
pulled from one instance to the same id on another -- a different page or issue
that happens to share a number. These tests stage that mismatch and require a
refusal before anything is sent, plus the positive controls that keep an
equivalent spelling of the same site working.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from atlassian_skills.confluence.xhtml_workflow import pull_xhtml, push_xhtml
from atlassian_skills.core.errors import ValidationError
from atlassian_skills.jira import description_md, description_push, description_wiki
from atlassian_skills.jira.description_binding import DescriptionBinding, read_binding, write_binding
from atlassian_skills.jira.description_journal import journal_path
from tests.unit.test_xhtml_workflow import StorageClient

PLAIN = "h2. Title\n\nplain paragraph\n"
JIRA_SITE = "https://jira.example.com"


# --------------------------------------------------------------------------
# Confluence storage sidecar
# --------------------------------------------------------------------------


def _pulled_xhtml(tmp_path: Path) -> tuple[StorageClient, Path]:
    client = StorageClient()
    path = tmp_path / "page.xhtml"
    pull_xhtml(client, "123", output_path=path)
    path.write_text(path.read_text(encoding="utf-8").replace("alpha paragraph", "alpha edited"), encoding="utf-8")
    return client, path


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "publish"])
def test_a_storage_document_from_another_site_is_refused(tmp_path: Path, dry_run: bool) -> None:
    client, path = _pulled_xhtml(tmp_path)
    approved = str(push_xhtml(client, "123", path, dry_run=True)["candidate_sha256"])
    other = StorageClient()
    other.base_url = "https://other.example.com/confluence"

    with pytest.raises(ValidationError) as caught:
        push_xhtml(other, "123", path, dry_run=dry_run, accept_candidate=None if dry_run else approved)

    assert caught.value.context["reason"] == "xhtml_sidecar_site_mismatch"
    assert other.puts == 0


def test_a_storage_document_from_the_same_site_spelled_differently_still_publishes(tmp_path: Path) -> None:
    client, path = _pulled_xhtml(tmp_path)
    client.base_url = "https://EXAMPLE.com:443/confluence/"
    approved = str(push_xhtml(client, "123", path, dry_run=True)["candidate_sha256"])

    result = push_xhtml(client, "123", path, accept_candidate=approved)

    assert result["status"] != "dry_run"
    assert client.puts == 1


# --------------------------------------------------------------------------
# Jira description binding
# --------------------------------------------------------------------------


class FakeIssue:
    def __init__(self, base_url: str = JIRA_SITE) -> None:
        self.base_url = base_url
        self.description = PLAIN
        self.updated = "2026-07-29T10:00:00.000+0900"
        self.puts = 0
        self.refuse_write = False

    def get_issue_raw(self, key: str, fields: list[str] | None = None) -> dict[str, Any]:
        return {
            "id": "10001",
            "key": "DEMO600-1",
            "fields": {"description": self.description, "updated": self.updated, "attachment": []},
        }

    def update_issue(self, key: str, fields: dict[str, Any] | None = None, **_: Any) -> None:
        if self.refuse_write:
            raise RuntimeError("the request never left")
        self.puts += 1
        self.description = (fields or {}).get("description", "")
        self.updated = "2026-07-29T11:00:00.000+0900"


def _pulled(tmp_path: Path, authority: str) -> Path:
    issue = FakeIssue()
    if authority == "md":
        path = tmp_path / "description.md"
        description_md.pull_md(issue, "DEMO600-1", output_path=path, site=issue.base_url)
        path.write_bytes(b"## Title\n\nedited paragraph\n")
    else:
        path = tmp_path / "description.wiki"
        description_wiki.pull_wiki(issue, "DEMO600-1", output_path=path, site=issue.base_url)
        path.write_bytes(b"h2. Title\n\nedited paragraph\n")
    return path


def _push(authority: str, issue: FakeIssue, path: Path, *, dry_run: bool = False) -> dict[str, Any]:
    if authority == "md":
        return description_push.push_md(issue, "DEMO600-1", path, dry_run=dry_run)
    return description_wiki.push_wiki(issue, "DEMO600-1", path, dry_run=dry_run)


def _rebind(path: Path, **changes: Any) -> None:
    binding = read_binding(path)
    assert binding is not None
    write_binding(path, DescriptionBinding(**{**binding.__dict__, **changes}))


AUTHORITIES = pytest.mark.parametrize("authority", ["md", "wiki"])


@AUTHORITIES
def test_a_description_bound_to_another_site_is_refused(tmp_path: Path, authority: str) -> None:
    path = _pulled(tmp_path, authority)
    other = FakeIssue("https://jira.other.example.com")

    with pytest.raises(ValidationError) as caught:
        _push(authority, other, path)

    assert caught.value.context["reason"] == "description_binding_site_mismatch"
    assert other.puts == 0


@AUTHORITIES
def test_a_description_bound_to_no_site_is_refused(tmp_path: Path, authority: str) -> None:
    path = _pulled(tmp_path, authority)
    _rebind(path, site="")
    issue = FakeIssue()

    with pytest.raises(ValidationError) as caught:
        _push(authority, issue, path)

    assert caught.value.context["reason"] == "description_binding_site_mismatch"
    assert issue.puts == 0


@AUTHORITIES
def test_a_description_bound_to_no_issue_is_refused(tmp_path: Path, authority: str) -> None:
    path = _pulled(tmp_path, authority)
    _rebind(path, issue_id="")
    issue = FakeIssue()

    with pytest.raises(ValidationError) as caught:
        _push(authority, issue, path)

    assert caught.value.context["reason"] == "description_binding_issue_mismatch"
    assert issue.puts == 0


@AUTHORITIES
def test_the_same_site_spelled_differently_still_publishes(tmp_path: Path, authority: str) -> None:
    path = _pulled(tmp_path, authority)
    issue = FakeIssue("https://JIRA.example.com/")

    _push(authority, issue, path)

    assert issue.puts == 1


def test_a_pending_description_write_is_not_replayed_against_another_site(tmp_path: Path) -> None:
    path = _pulled(tmp_path, "md")
    interrupted = FakeIssue()
    interrupted.refuse_write = True
    with pytest.raises(RuntimeError):
        description_push.push_md(interrupted, "DEMO600-1", path)
    assert journal_path(path).exists()
    other = FakeIssue("https://jira.other.example.com")

    with pytest.raises(ValidationError) as caught:
        description_push.push_md(other, "DEMO600-1", path)

    assert caught.value.context["reason"] == "description_binding_site_mismatch"
    assert other.puts == 0
