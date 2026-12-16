"""Local output files are published, never written through whatever sits at the path.

Every writer below produces a file next to something the user named: a pulled
document, its record, a merge workspace. A link left at one of those paths -- or at
a temporary name the writer would use -- must not turn the write into a write to
the link's target. The writer refuses, and the target keeps its bytes.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from atlassian_skills.confluence import prepare_merge as confluence_merge
from atlassian_skills.confluence.pull_md import pull_md
from atlassian_skills.confluence.reconcile import compare, write_workspace
from atlassian_skills.confluence.sidecar import sidecar_path
from atlassian_skills.confluence.xhtml_workflow import pull_xhtml, push_xhtml
from atlassian_skills.core.errors import ValidationError
from atlassian_skills.jira import description_md, description_merge, description_wiki
from atlassian_skills.jira.description_binding import binding_path
from atlassian_skills.jira.description_journal import DescriptionOperation, journal_path, write_journal
from tests.unit.test_xhtml_workflow import StorageClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.unit.conftest import HistoryClient  # noqa: E402

pytestmark = pytest.mark.skipif(os.name != "posix", reason="symlink creation needs POSIX privileges")

KEEP = b"keep-me"
CONFLUENCE_BASE = "<p>alpha paragraph text here</p><p>bravo paragraph text here</p><p>charlie text here</p>"
JIRA_PLAIN = "h2. Title\n\nplain paragraph\n"


class JiraIssue:
    base_url = "https://jira.example.com"

    def __init__(self, description: str = JIRA_PLAIN) -> None:
        self.description = description
        self.updated = "2026-07-29T10:00:00.000+0900"

    def get_issue_raw(self, key: str, fields: list[str] | None = None) -> dict[str, Any]:
        return {
            "id": "10001",
            "key": "DEMO600-1",
            "fields": {"description": self.description, "updated": self.updated, "attachment": []},
        }


def _victim(tmp_path: Path, content: bytes = KEEP) -> Path:
    outside = tmp_path / "outside"
    outside.mkdir(exist_ok=True)
    victim = outside / f"victim-{len(list(outside.iterdir()))}.txt"
    victim.write_bytes(content)
    return victim


def _link(path: Path, victim: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    path.symlink_to(victim)


def _assert_untouched(path: Path, victim: Path, content: bytes = KEEP) -> None:
    assert victim.read_bytes() == content
    assert path.is_symlink()


# --------------------------------------------------------------------------
# Confluence storage documents
# --------------------------------------------------------------------------


def test_pull_xhtml_refuses_a_link_at_the_output(tmp_path: Path) -> None:
    victim = _victim(tmp_path)
    output = tmp_path / "page.xhtml"
    _link(output, victim)

    with pytest.raises(ValidationError):
        pull_xhtml(StorageClient(), "123", output_path=output)

    _assert_untouched(output, victim)


def test_pull_xhtml_refuses_a_link_at_the_sidecar(tmp_path: Path) -> None:
    victim = _victim(tmp_path)
    output = tmp_path / "page.xhtml"
    record = sidecar_path(output)
    _link(record, victim)

    with pytest.raises(ValidationError):
        pull_xhtml(StorageClient(), "123", output_path=output)

    _assert_untouched(record, victim)


def test_the_sidecar_is_not_staged_under_a_name_anyone_can_predict(tmp_path: Path) -> None:
    victim = _victim(tmp_path)
    output = tmp_path / "page.xhtml"
    predictable = sidecar_path(output).with_name(sidecar_path(output).name + ".tmp")
    _link(predictable, victim)

    pull_xhtml(StorageClient(), "123", output_path=output)

    _assert_untouched(predictable, victim)
    assert sidecar_path(output).is_file() and not sidecar_path(output).is_symlink()


def test_push_xhtml_refuses_a_linked_document_before_publishing(tmp_path: Path) -> None:
    """The write-back after a publish would be refused, so refuse before the page changes."""
    client = StorageClient()
    path = tmp_path / "page.xhtml"
    pull_xhtml(client, "123", output_path=path)
    document = path.read_bytes().replace(b"alpha paragraph", b"alpha edited")
    victim = _victim(tmp_path, document)
    _link(path, victim)
    client.normalize = True

    with pytest.raises(ValidationError) as refused:
        push_xhtml(client, "123", path, dry_run=True)
    assert refused.value.context["reason"] == "document_is_symlink"
    with pytest.raises(ValidationError):
        push_xhtml(client, "123", path, accept_candidate="sha256:" + "0" * 64)

    assert client.puts == 0
    _assert_untouched(path, victim, document)


# --------------------------------------------------------------------------
# Confluence reconcile and merge workspaces
# --------------------------------------------------------------------------


def _managed(tmp_path: Path) -> tuple[HistoryClient, Path]:
    client = HistoryClient(storage=CONFLUENCE_BASE)
    managed = tmp_path / "page.md"
    pull_md(client, "123", output_path=managed, portable=True, no_assets=True)
    return client, managed


@pytest.mark.parametrize("leaf", ["base.md", "report.json"])
def test_a_reconcile_workspace_refuses_a_link_inside_it(tmp_path: Path, leaf: str) -> None:
    client, managed = _managed(tmp_path)
    workspace = tmp_path / "work"
    victim = _victim(tmp_path)
    _link(workspace / leaf, victim)

    with pytest.raises(ValidationError):
        write_workspace(compare(client, "123", managed), output_dir=workspace, managed_path=managed)

    _assert_untouched(workspace / leaf, victim)


def _diverged(tmp_path: Path) -> tuple[HistoryClient, Path]:
    client, managed = _managed(tmp_path)
    managed.write_text(managed.read_text(encoding="utf-8").replace("alpha paragraph", "alpha edited"), encoding="utf-8")
    client.storage = client.storage.replace("charlie text", "charlie edited")
    client.version += 1
    client.history[client.version] = client.storage
    return client, managed


@pytest.mark.parametrize("leaf", ["local.md", "candidate.md", confluence_merge.BASIS])
def test_a_merge_workspace_refuses_a_link_inside_it(tmp_path: Path, leaf: str) -> None:
    client, managed = _diverged(tmp_path)
    workspace = tmp_path / "merge"
    victim = _victim(tmp_path)
    _link(workspace / leaf, victim)

    with pytest.raises(ValidationError):
        confluence_merge.prepare_merge(client, "123", managed, output_dir=workspace)

    _assert_untouched(workspace / leaf, victim)


def test_a_finalized_merge_refuses_a_link_at_its_destination(tmp_path: Path) -> None:
    client, managed = _diverged(tmp_path)
    workspace = confluence_merge.prepare_merge(client, "123", managed, output_dir=tmp_path / "merge")
    assert workspace.candidate_path is not None
    destination = tmp_path / "merged.md"
    victim = _victim(tmp_path)
    _link(destination, victim)

    with pytest.raises(ValidationError):
        confluence_merge.finalize_merge(client, "123", managed, workspace.candidate_path, output_path=destination)

    _assert_untouched(destination, victim)


# --------------------------------------------------------------------------
# Jira descriptions
# --------------------------------------------------------------------------


@pytest.mark.parametrize("pull", [description_wiki.pull_wiki, description_md.pull_md], ids=["wiki", "md"])
def test_a_description_pull_refuses_a_link_at_the_output(tmp_path: Path, pull: Any) -> None:
    victim = _victim(tmp_path)
    output = tmp_path / "description.txt"
    _link(output, victim)
    issue = JiraIssue()

    with pytest.raises(ValidationError):
        pull(issue, "DEMO600-1", output_path=output, site=issue.base_url)

    _assert_untouched(output, victim)


def test_a_description_pull_refuses_a_hard_link_at_the_output(tmp_path: Path) -> None:
    victim = _victim(tmp_path)
    output = tmp_path / "description.wiki"
    os.link(victim, output)
    issue = JiraIssue()

    with pytest.raises(ValidationError):
        description_wiki.pull_wiki(issue, "DEMO600-1", output_path=output, site=issue.base_url)

    assert victim.read_bytes() == KEEP


def test_a_description_pull_refuses_a_link_at_the_binding(tmp_path: Path) -> None:
    victim = _victim(tmp_path)
    output = tmp_path / "description.wiki"
    _link(binding_path(output), victim)
    issue = JiraIssue()

    with pytest.raises(ValidationError):
        description_wiki.pull_wiki(issue, "DEMO600-1", output_path=output, site=issue.base_url)

    _assert_untouched(binding_path(output), victim)


def _operation() -> DescriptionOperation:
    return DescriptionOperation(
        operation_id="op-1",
        issue_id="10001",
        issue_key="DEMO600-1",
        authority="wiki",
        base_sha256="sha256:" + "0" * 64,
        candidate_sha256="sha256:" + "1" * 64,
        attachments_sha256="sha256:" + "2" * 64,
    )


def test_the_journal_is_not_staged_under_a_name_anyone_can_predict(tmp_path: Path) -> None:
    victim = _victim(tmp_path)
    description = tmp_path / "description.wiki"
    predictable = journal_path(description).with_name(journal_path(description).name + ".partial")
    _link(predictable, victim)

    write_journal(description, _operation())

    _assert_untouched(predictable, victim)
    assert journal_path(description).is_file() and not journal_path(description).is_symlink()


def test_the_journal_refuses_a_link_at_its_path(tmp_path: Path) -> None:
    victim = _victim(tmp_path)
    description = tmp_path / "description.wiki"
    _link(journal_path(description), victim)

    with pytest.raises(ValidationError):
        write_journal(description, _operation())

    _assert_untouched(journal_path(description), victim)


@pytest.mark.parametrize("leaf", ["base.txt", "remote.txt", "prepared_from.txt"])
def test_a_description_merge_workspace_refuses_a_link_inside_it(tmp_path: Path, leaf: str) -> None:
    issue = JiraIssue()
    path = tmp_path / "description.md"
    description_md.pull_md(issue, "DEMO600-1", output_path=path, site=issue.base_url)
    victim = _victim(tmp_path)
    _link(path.with_name(path.name + description_merge.MERGE_DIR_SUFFIX) / leaf, victim)

    with pytest.raises(ValidationError):
        description_merge.prepare_merge(issue, "DEMO600-1", path)

    _assert_untouched(path.with_name(path.name + description_merge.MERGE_DIR_SUFFIX) / leaf, victim)


def test_a_finalized_description_merge_refuses_a_link_at_the_description(tmp_path: Path) -> None:
    issue = JiraIssue()
    path = tmp_path / "description.md"
    description_md.pull_md(issue, "DEMO600-1", output_path=path, site=issue.base_url)
    prepared = description_merge.prepare_merge(issue, "DEMO600-1", path)
    merged = Path(prepared["base"]).parent / "merged.txt"
    merged.write_bytes(b"# merged by hand\n")
    original = path.read_bytes()
    victim = _victim(tmp_path, original)
    _link(path, victim)

    with pytest.raises(ValidationError):
        description_merge.finalize_merge(issue, "DEMO600-1", path, merged=merged)

    _assert_untouched(path, victim, original)
