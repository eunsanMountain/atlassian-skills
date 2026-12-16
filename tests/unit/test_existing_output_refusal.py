"""A download or pull does not replace a file it did not write.

Attachment downloads refuse an existing destination unless `--overwrite` is given,
and they check before any attachment bytes are fetched. The `-o` pulls of a Jira
description (wiki or Markdown) and of a Confluence storage document replace an
existing file only when it is the unchanged file an earlier pull of the same issue
or page on the same site wrote -- the rule `confluence page md pull` already keeps.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

from atlassian_skills.cli.main import app
from atlassian_skills.confluence.models import Attachment
from atlassian_skills.confluence.pull_md import pull_md
from atlassian_skills.confluence.xhtml_workflow import pull_xhtml
from atlassian_skills.core.errors import ConflictError, ValidationError
from atlassian_skills.jira import description_md, description_wiki
from tests.unit.test_xhtml_workflow import StorageClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.unit.test_state_free_body_write import BodyClient  # noqa: E402

JIRA = "https://jira.example.test"
CONF = "https://wiki.example.test"
KEEP = b"keep-me\n"


@pytest.fixture(autouse=True)
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.chdir(tmp_path)
    for product, url in (("JIRA", JIRA), ("CONFLUENCE", CONF)):
        monkeypatch.setenv(f"ATLS_DEFAULT_{product}_URL", url)
        monkeypatch.setenv(f"ATLS_DEFAULT_{product}_TOKEN", "T0K")


def _leftovers(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir() if path.name.startswith(".atls-"))


# --------------------------------------------------------------------------
# Jira attachment download
# --------------------------------------------------------------------------


def _jira_issue(router: respx.MockRouter) -> respx.Route:
    content_url = f"{JIRA}/secure/attachment/10/notes.txt"
    issue = {
        "fields": {
            "attachment": [
                {"id": "10", "filename": "notes.txt", "size": 3, "mimeType": "text/plain", "content": content_url}
            ]
        }
    }
    router.get(f"{JIRA}/rest/api/2/issue/PROJ-3").mock(return_value=httpx.Response(200, json=issue))
    return router.get(content_url).mock(return_value=httpx.Response(200, content=b"new"))


def test_jira_download_refuses_an_existing_file_before_fetching_it(tmp_path: Path) -> None:
    target = tmp_path / "out"
    target.mkdir()
    existing = target / "notes.txt"
    existing.write_bytes(KEEP)

    with respx.mock(assert_all_called=False) as router:
        content = _jira_issue(router)
        result = CliRunner().invoke(app, ["jira", "attachment", "download", "PROJ-3", "-o", str(target)])

    assert result.exit_code == 7, result.output
    assert existing.read_bytes() == KEEP
    assert "notes.txt" in result.output
    assert "--overwrite" in result.output
    assert not content.called
    assert _leftovers(target) == []


def test_jira_download_replaces_an_existing_file_with_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "out"
    target.mkdir()
    existing = target / "notes.txt"
    existing.write_bytes(KEEP)

    with respx.mock(assert_all_called=False) as router:
        _jira_issue(router)
        result = CliRunner().invoke(
            app, ["jira", "attachment", "download", "PROJ-3", "-o", str(target), "--overwrite", "--format", "json"]
        )

    assert result.exit_code == 0, result.output
    assert existing.read_bytes() == b"new"
    assert _leftovers(target) == []


def test_jira_download_defaults_to_a_directory_named_for_the_issue(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_bytes(KEEP)

    with respx.mock(assert_all_called=False) as router:
        _jira_issue(router)
        result = CliRunner().invoke(app, ["jira", "attachment", "download", "PROJ-3", "--format", "json"])

    assert result.exit_code == 0, result.output
    saved = tmp_path / "atls-attachments" / "PROJ-3" / "notes.txt"
    assert json.loads(result.stdout) == [{"downloaded": str(Path("atls-attachments") / "PROJ-3" / "notes.txt")}]
    assert saved.read_bytes() == b"new"
    assert (tmp_path / "notes.txt").read_bytes() == KEEP


# --------------------------------------------------------------------------
# Confluence attachment download / download-all
# --------------------------------------------------------------------------


def _confluence_page(router: respx.MockRouter) -> respx.Route:
    listing = {
        "results": [
            {
                "id": "att1",
                "title": "notes.txt",
                "extensions": {"mediaType": "text/plain", "fileSize": 3},
                "_links": {"download": "/download/attachments/100/notes.txt?api=v2"},
            }
        ],
        "_links": {},
    }
    router.get(f"{CONF}/rest/api/content/100/child/attachment").mock(return_value=httpx.Response(200, json=listing))
    router.get(f"{CONF}/rest/api/content/att1").mock(
        return_value=httpx.Response(200, json={"_links": {"download": "/download/attachments/100/notes.txt?api=v2"}})
    )
    return router.get(f"{CONF}/download/attachments/100/notes.txt").mock(
        return_value=httpx.Response(200, content=b"new")
    )


def test_confluence_download_refuses_an_existing_file_before_fetching_it(tmp_path: Path) -> None:
    existing = tmp_path / "notes.txt"
    existing.write_bytes(KEEP)

    with respx.mock(assert_all_called=False) as router:
        content = _confluence_page(router)
        result = CliRunner().invoke(app, ["confluence", "attachment", "download", "att1", "-o", str(existing)])

    assert result.exit_code == 7, result.output
    assert existing.read_bytes() == KEEP
    assert "notes.txt" in result.output
    assert not content.called
    assert _leftovers(tmp_path) == []


def test_confluence_download_replaces_an_existing_file_with_overwrite(tmp_path: Path) -> None:
    existing = tmp_path / "notes.txt"
    existing.write_bytes(KEEP)

    with respx.mock(assert_all_called=False) as router:
        _confluence_page(router)
        result = CliRunner().invoke(
            app, ["confluence", "attachment", "download", "att1", "-o", str(existing), "--overwrite"]
        )

    assert result.exit_code == 0, result.output
    assert existing.read_bytes() == b"new"
    assert _leftovers(tmp_path) == []


def test_confluence_download_all_refuses_an_existing_file_before_fetching_it(tmp_path: Path) -> None:
    target = tmp_path / "out"
    target.mkdir()
    existing = target / "notes.txt"
    existing.write_bytes(KEEP)

    with respx.mock(assert_all_called=False) as router:
        content = _confluence_page(router)
        result = CliRunner().invoke(app, ["confluence", "attachment", "download-all", "100", "-o", str(target)])

    assert result.exit_code == 7, result.output
    assert existing.read_bytes() == KEEP
    assert "notes.txt" in result.output
    assert not content.called
    assert _leftovers(target) == []


def test_confluence_download_all_replaces_an_existing_file_with_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "out"
    target.mkdir()
    existing = target / "notes.txt"
    existing.write_bytes(KEEP)

    with respx.mock(assert_all_called=False) as router:
        _confluence_page(router)
        result = CliRunner().invoke(
            app, ["confluence", "attachment", "download-all", "100", "-o", str(target), "--overwrite"]
        )

    assert result.exit_code == 0, result.output
    assert existing.read_bytes() == b"new"


def test_confluence_download_all_defaults_to_a_directory_named_for_the_page(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_bytes(KEEP)

    with respx.mock(assert_all_called=False) as router:
        _confluence_page(router)
        result = CliRunner().invoke(app, ["confluence", "attachment", "download-all", "100", "--format", "json"])

    assert result.exit_code == 0, result.output
    assert (tmp_path / "atls-attachments" / "100" / "notes.txt").read_bytes() == b"new"
    assert (tmp_path / "notes.txt").read_bytes() == KEEP


# --------------------------------------------------------------------------
# Jira description pulls (-o)
# --------------------------------------------------------------------------


class JiraIssue:
    base_url = "https://jira.example.com"

    def __init__(self, issue_id: str = "10001", description: str = "h2. Title\n\nplain paragraph\n") -> None:
        self.issue_id = issue_id
        self.description = description

    def get_issue_raw(self, key: str, fields: list[str] | None = None) -> dict[str, Any]:
        return {
            "id": self.issue_id,
            "key": "DEMO600-1",
            "fields": {"description": self.description, "updated": "2026-07-29T10:00:00.000+0900", "attachment": []},
        }


PULLS = pytest.mark.parametrize("pull", [description_wiki.pull_wiki, description_md.pull_md], ids=["wiki", "md"])


@PULLS
def test_a_description_pull_refuses_a_file_it_did_not_write(tmp_path: Path, pull: Any) -> None:
    output = tmp_path / "notes.txt"
    output.write_bytes(KEEP)
    issue = JiraIssue()

    with pytest.raises(ConflictError) as refused:
        pull(issue, "DEMO600-1", output_path=output, site=issue.base_url)

    assert output.read_bytes() == KEEP
    assert str(output) in str(refused.value) or str(output) in json.dumps(refused.value.context)


@PULLS
def test_a_description_pull_replaces_its_own_unchanged_file(tmp_path: Path, pull: Any) -> None:
    """Control: pulling again over an untouched pulled file keeps working."""
    output = tmp_path / "description.txt"
    issue = JiraIssue()
    pull(issue, "DEMO600-1", output_path=output, site=issue.base_url)
    issue.description = "h2. Title\n\nchanged on the server\n"

    pull(issue, "DEMO600-1", output_path=output, site=issue.base_url)

    assert "changed on the server" in output.read_text(encoding="utf-8")


@PULLS
def test_a_description_pull_refuses_its_own_file_after_a_local_edit(tmp_path: Path, pull: Any) -> None:
    output = tmp_path / "description.txt"
    issue = JiraIssue()
    pull(issue, "DEMO600-1", output_path=output, site=issue.base_url)
    edited = output.read_bytes() + b"local edit\n"
    output.write_bytes(edited)

    with pytest.raises(ConflictError):
        pull(issue, "DEMO600-1", output_path=output, site=issue.base_url)

    assert output.read_bytes() == edited


@PULLS
def test_a_description_pull_refuses_a_file_pulled_from_another_issue(tmp_path: Path, pull: Any) -> None:
    output = tmp_path / "description.txt"
    other = JiraIssue(issue_id="20002")
    pull(other, "DEMO600-1", output_path=output, site=other.base_url)
    before = output.read_bytes()

    with pytest.raises(ConflictError):
        pull(JiraIssue(), "DEMO600-1", output_path=output, site=JiraIssue.base_url)

    assert output.read_bytes() == before


@PULLS
def test_a_description_pull_refuses_a_file_pulled_from_another_site(tmp_path: Path, pull: Any) -> None:
    output = tmp_path / "description.txt"
    issue = JiraIssue()
    pull(issue, "DEMO600-1", output_path=output, site="https://other-jira.example.com")
    before = output.read_bytes()

    with pytest.raises(ConflictError):
        pull(issue, "DEMO600-1", output_path=output, site=issue.base_url)

    assert output.read_bytes() == before


def test_the_wiki_pull_cli_names_the_refused_file(tmp_path: Path) -> None:
    output = tmp_path / "README.md"
    output.write_bytes(KEEP)
    issue = {
        "id": "10001",
        "key": "PROJ-1",
        "fields": {"description": "h2. Title", "updated": "2026-07-29T10:00:00.000+0900", "attachment": []},
    }
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{JIRA}/rest/api/2/issue/PROJ-1").mock(return_value=httpx.Response(200, json=issue))
        result = CliRunner().invoke(app, ["jira", "issue", "description", "wiki", "pull", "PROJ-1", "-o", str(output)])

    assert result.exit_code != 0, result.output
    assert "README.md" in result.output
    assert output.read_bytes() == KEEP


# --------------------------------------------------------------------------
# Confluence storage pull (-o)
# --------------------------------------------------------------------------


def test_an_xhtml_pull_refuses_a_file_it_did_not_write(tmp_path: Path) -> None:
    output = tmp_path / "notes.txt"
    output.write_bytes(KEEP)

    with pytest.raises(ConflictError):
        pull_xhtml(StorageClient(), "123", output_path=output)

    assert output.read_bytes() == KEEP


def test_an_xhtml_pull_replaces_its_own_unchanged_file(tmp_path: Path) -> None:
    """Control: pulling again over an untouched pulled file keeps working."""
    output = tmp_path / "page.xhtml"
    client = StorageClient()
    pull_xhtml(client, "123", output_path=output)
    client.storage = "<p>changed on the server</p>"
    client.version += 1

    pull_xhtml(client, "123", output_path=output)

    assert output.read_text(encoding="utf-8") == "<p>changed on the server</p>"


def test_an_xhtml_pull_refuses_its_own_file_after_a_local_edit(tmp_path: Path) -> None:
    output = tmp_path / "page.xhtml"
    client = StorageClient()
    pull_xhtml(client, "123", output_path=output)
    edited = output.read_bytes() + b"<p>local edit</p>"
    output.write_bytes(edited)

    with pytest.raises(ConflictError):
        pull_xhtml(client, "123", output_path=output)

    assert output.read_bytes() == edited


def test_an_xhtml_pull_refuses_a_file_pulled_from_another_page(tmp_path: Path) -> None:
    output = tmp_path / "page.xhtml"
    client = StorageClient()
    pull_xhtml(client, "999", output_path=output)
    before = output.read_bytes()

    with pytest.raises(ConflictError):
        pull_xhtml(client, "123", output_path=output)

    assert output.read_bytes() == before


def test_an_xhtml_pull_refuses_a_file_pulled_from_another_site(tmp_path: Path) -> None:
    output = tmp_path / "page.xhtml"
    other_site = StorageClient()
    other_site.base_url = "https://other.example.com/confluence"  # type: ignore[misc]
    pull_xhtml(other_site, "123", output_path=output)
    before = output.read_bytes()

    with pytest.raises(ConflictError):
        pull_xhtml(StorageClient(), "123", output_path=output)

    assert output.read_bytes() == before


# --------------------------------------------------------------------------
# Managed Markdown pull: asset names and the asset directory
# --------------------------------------------------------------------------

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
    "00000049454e44ae426082"
)


class AttachedClient(BodyClient):
    def __init__(self, filename: str) -> None:
        super().__init__()
        self.filename = filename
        self.storage = f'<p>alpha paragraph</p><p><ac:image><ri:attachment ri:filename="{filename}" /></ac:image></p>'
        self.fetched = 0

    def list_attachments(self, page_id: str, limit: int | None = None) -> list[Attachment]:
        return [
            Attachment.model_validate(
                {
                    "id": "att1",
                    "title": self.filename,
                    "version": {"number": 1},
                    "extensions": {"mediaType": "image/png", "fileSize": len(PNG)},
                    "_links": {"download": f"/download/attachments/123/{self.filename}"},
                }
            )
        ]

    def fetch_attachment_bytes(self, *args: object, **kwargs: object) -> bytes:
        self.fetched += 1
        return PNG


@pytest.mark.parametrize("filename", ["other.md.atls.json", "other.md.atls.op.json", "OTHER.MD.ATLS.JSON"])
def test_a_managed_pull_refuses_an_attachment_named_like_a_record(tmp_path: Path, filename: str) -> None:
    client = AttachedClient(filename)
    managed = tmp_path / "page.md"

    with pytest.raises(ValidationError) as refused:
        pull_md(client, "123", output_path=managed, portable=True, resolve_assets="sidecar")

    assert (refused.value.context or {}).get("reason") == "unsafe_asset_name"
    assert not managed.exists()
    assert client.fetched == 0


def test_a_managed_pull_refuses_the_markdown_directory_as_its_asset_directory(tmp_path: Path) -> None:
    client = AttachedClient("diagram.png")
    managed = tmp_path / "page.md"

    with pytest.raises(ValidationError) as refused:
        pull_md(client, "123", output_path=managed, portable=True, asset_dir=tmp_path, resolve_assets="sidecar")

    assert (refused.value.context or {}).get("reason") == "asset_directory_is_document_directory"
    assert not managed.exists()
    assert client.fetched == 0


def test_a_managed_pull_with_a_separate_asset_directory_still_works(tmp_path: Path) -> None:
    """Control: an ordinary image into its own directory is unaffected."""
    client = AttachedClient("diagram.png")
    managed = tmp_path / "page.md"

    pull_md(client, "123", output_path=managed, portable=True, asset_dir=tmp_path / "assets", resolve_assets="sidecar")

    assert (tmp_path / "assets" / "diagram.png").read_bytes() == PNG
