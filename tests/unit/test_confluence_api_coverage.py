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


# ---------------------------------------------------------------------------
# blog posts keep their content type on update and as a comment container
# ---------------------------------------------------------------------------

_BLOGPOST = {
    "id": "500",
    "type": "blogpost",
    "title": "Release notes",
    "status": "current",
    "space": {"key": "SP", "name": "Space"},
    "version": {"number": 4},
    "body": {"storage": {"value": "<p>Old</p>", "representation": "storage"}},
}


@respx.mock
def test_cli_page_update_of_a_blogpost_sends_type_blogpost(cli_env: None, tmp_path: Path) -> None:
    body_file = tmp_path / "body.html"
    body_file.write_text("<p>New</p>")
    updated = {**_BLOGPOST, "version": {"number": 5}, "body": {"storage": {"value": "<p>New</p>"}}}
    respx.get(url__regex=rf"{BASE_URL}/rest/api/content/500").mock(
        side_effect=[httpx.Response(200, json=_BLOGPOST), httpx.Response(200, json=_BLOGPOST)]
        + [httpx.Response(200, json=updated)] * 3
    )
    put = respx.put(f"{BASE_URL}/rest/api/content/500").mock(return_value=httpx.Response(200, json=updated))

    result = runner.invoke(app, ["confluence", "page", "update", "500", "--body-file", str(body_file)])

    assert result.exit_code == 0, result.output
    assert _json(put)["type"] == "blogpost"


@respx.mock
def test_update_page_without_a_prior_read_still_sends_page(client: ConfluenceClient) -> None:
    """Control: a caller that never read the content keeps the old default."""
    put = respx.put(f"{BASE_URL}/rest/api/content/100").mock(return_value=httpx.Response(200, json={"id": "100"}))

    client.update_page("100", "T", "<p>x</p>", 2)

    assert _json(put)["type"] == "page"


@respx.mock
def test_add_comment_on_a_blogpost_names_the_blogpost_container(client: ConfluenceClient) -> None:
    respx.get(url__regex=rf"{BASE_URL}/rest/api/content/500(\?.*)?$").mock(
        return_value=httpx.Response(200, json={"id": "500", "type": "blogpost", "title": "Release notes"})
    )
    post = respx.post(f"{BASE_URL}/rest/api/content").mock(return_value=httpx.Response(200, json={"id": "9"}))

    client.add_comment("500", "<p>Nice</p>")

    assert _json(post)["container"] == {"id": "500", "type": "blogpost"}


@respx.mock
def test_reply_keeps_the_parent_comment_container_type(client: ConfluenceClient) -> None:
    respx.get(f"{BASE_URL}/rest/api/content/600?expand=container").mock(
        return_value=httpx.Response(
            200, json={"id": "600", "type": "comment", "container": {"id": "500", "type": "blogpost"}}
        )
    )
    post = respx.post(f"{BASE_URL}/rest/api/content").mock(return_value=httpx.Response(200, json={"id": "601"}))

    client.reply_to_comment("600", "<p>Reply</p>")

    assert _json(post)["container"] == {"id": "500", "type": "blogpost"}


# ---------------------------------------------------------------------------
# page children: version and history metadata
# ---------------------------------------------------------------------------


@respx.mock
def test_page_children_carry_version_and_last_update(cli_env: None) -> None:
    child = {
        "id": "201",
        "type": "page",
        "title": "Child",
        "version": {"number": 7, "when": "2026-12-01T10:00:00.000Z"},
        "history": {"createdDate": "2026-01-01T09:00:00.000Z"},
    }
    route = respx.get(f"{BASE_URL}/rest/api/content/100/child/page").mock(
        return_value=httpx.Response(200, json={"results": [child], "_links": {}})
    )

    compact = runner.invoke(app, ["confluence", "page", "children", "100"])
    as_json = runner.invoke(app, ["--format", "json", "confluence", "page", "children", "100"])

    assert route.calls[0].request.url.params.get("expand") == "version,history"
    assert compact.exit_code == 0, compact.output
    assert compact.output.strip() == "201 | Child | page | space: | v7"
    payload = json.loads(as_json.output)
    assert payload[0]["created"] == "2026-01-01T09:00:00.000Z"
    assert payload[0]["updated"] == "2026-12-01T10:00:00.000Z"


# ---------------------------------------------------------------------------
# inline comments: location, selection, resolution; replies stay inline
# ---------------------------------------------------------------------------

_INLINE_COMMENT = {
    "id": "700",
    "type": "comment",
    "title": "Re: Page",
    "version": {"number": 1, "when": "2026-12-02T08:00:00.000Z", "by": {"displayName": "Kim"}},
    "body": {"view": {"value": "<p>Typo here</p>"}},
    "extensions": {
        "location": "inline",
        "inlineProperties": {"originalSelection": "teh result", "markerRef": "abc-123"},
        "resolution": {"status": "open", "lastModifier": {"displayName": "Kim"}},
    },
}
_FOOTER_COMMENT = {
    "id": "701",
    "type": "comment",
    "title": "Re: Page",
    "version": {"number": 1, "when": "2026-12-03T08:00:00.000Z", "by": {"displayName": "Lee"}},
    "body": {"view": {"value": "<p>Looks good</p>"}},
    "extensions": {"location": "footer"},
}


@respx.mock
def test_comment_list_returns_inline_comment_metadata(cli_env: None) -> None:
    route = respx.get(f"{BASE_URL}/rest/api/content/100/child/comment").mock(
        return_value=httpx.Response(200, json={"results": [_INLINE_COMMENT, _FOOTER_COMMENT], "_links": {}})
    )

    as_json = runner.invoke(app, ["--format", "json", "confluence", "comment", "list", "100"])
    compact = runner.invoke(app, ["confluence", "comment", "list", "100"])

    expand = route.calls[0].request.url.params["expand"].split(",")
    assert "extensions.inlineProperties" in expand
    assert "extensions.resolution" in expand
    payload = json.loads(as_json.output)
    assert payload[0]["location"] == "inline"
    assert payload[0]["inline_selection"] == "teh result"
    assert payload[0]["resolution"] == "open"
    assert payload[1]["location"] == "footer"
    assert "inline_selection" not in payload[1]
    lines = compact.output.splitlines()
    assert lines[0] == '700 | Kim | 2026-12-02T08:00:00.000Z | <p>Typo here</p> | inline open "teh result"'
    assert lines[1] == "701 | Lee | 2026-12-03T08:00:00.000Z | <p>Looks good</p>"


@respx.mock
def test_reply_to_an_inline_comment_stays_inline(client: ConfluenceClient) -> None:
    respx.get(f"{BASE_URL}/rest/api/content/700?expand=container").mock(
        return_value=httpx.Response(200, json={**_INLINE_COMMENT, "container": {"id": "100", "type": "page"}})
    )
    post = respx.post(f"{BASE_URL}/rest/api/content").mock(return_value=httpx.Response(200, json={"id": "702"}))

    client.reply_to_comment("700", "<p>Fixed</p>")

    assert _json(post)["extensions"] == {"location": "inline"}


@respx.mock
def test_reply_to_a_footer_comment_sends_no_location(client: ConfluenceClient) -> None:
    """Control: a footer reply keeps the payload it always had."""
    respx.get(f"{BASE_URL}/rest/api/content/701?expand=container").mock(
        return_value=httpx.Response(200, json={**_FOOTER_COMMENT, "container": {"id": "100", "type": "page"}})
    )
    post = respx.post(f"{BASE_URL}/rest/api/content").mock(return_value=httpx.Response(200, json={"id": "703"}))

    client.reply_to_comment("701", "<p>Thanks</p>")

    assert "extensions" not in _json(post)


# ---------------------------------------------------------------------------
# page create: an unknown outcome names the page the server reported
# ---------------------------------------------------------------------------


def test_create_readback_failure_names_the_created_page_id() -> None:
    from atlassian_skills.confluence.stateless_write import create_page_stateless
    from atlassian_skills.core.errors import ConflictError, NetworkError
    from tests.unit.test_stateless_page_write import FakeClient

    class ReadbackFails(FakeClient):
        def get_page(self, page_id: str, **kwargs: object) -> object:
            if page_id == "900":
                raise NetworkError("read-back failed")
            return super().get_page(page_id, **kwargs)

    with pytest.raises(ConflictError) as excinfo:
        create_page_stateless(
            ReadbackFails(),
            space="SPACE",
            title="New page",
            parent_id=None,
            body="<p>hi</p>",
            body_format="storage",
            dry_run=False,
            accept_conversion=None,
            next_action_argv=("atls", "confluence", "page", "create"),
        )

    assert excinfo.value.context == {"reason": "page_create_readback_failed", "page_id": "900"}


def _json(route: respx.Route, index: int = 0) -> dict:
    return json.loads(route.calls[index].request.content)
