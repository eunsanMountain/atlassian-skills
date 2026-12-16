"""Uploads, login pages, malformed redirects and the User-Agent on the shared request path."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from atlassian_skills import __version__
from atlassian_skills.confluence.client import ConfluenceClient
from atlassian_skills.core.auth import Credential
from atlassian_skills.core.client import BaseClient
from atlassian_skills.core.errors import AuthError, ValidationError
from atlassian_skills.jira.client import JiraClient

JIRA = "https://jira.example.com"
CONF = "https://confluence.example.com"
CRED = Credential(method="pat", token="test-token")

LOGIN_HTML = (
    b"<html><body><form id='login-form' action='/login.jsp'>"
    b"<input name='os_username'><input name='os_password' type='password'></form></body></html>"
)


def _issue_with_attachment(mime: str = "application/pdf") -> dict[str, object]:
    return {
        "key": "PROJ-3",
        "fields": {
            "attachment": [
                {
                    "id": "10",
                    "filename": "report.pdf",
                    "size": 7,
                    "mimeType": mime,
                    "content": f"{JIRA}/secure/attachment/10/report.pdf",
                }
            ]
        },
    }


# ---------------------------------------------------------------------------
# Jira upload goes through the shared request path
# ---------------------------------------------------------------------------


@respx.mock
def test_jira_upload_response_size_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import atlassian_skills.core.client as client_module

    monkeypatch.setattr(client_module, "MAX_API_RESPONSE_BYTES", 1024)
    source = tmp_path / "a.txt"
    source.write_bytes(b"x")
    respx.post(f"{JIRA}/rest/api/2/issue/PROJ-1/attachments").mock(
        return_value=httpx.Response(200, content=b"[" + b" " * 4096 + b"]")
    )
    with pytest.raises(ValidationError) as info:
        JiraClient(JIRA, CRED).upload_attachment("PROJ-1", str(source))
    assert info.value.context["reason"] == "response_too_large"


@respx.mock
def test_jira_upload_is_not_resent_on_server_error(tmp_path: Path) -> None:
    source = tmp_path / "a.txt"
    source.write_bytes(b"x")
    route = respx.post(f"{JIRA}/rest/api/2/issue/PROJ-1/attachments").mock(return_value=httpx.Response(502))
    with pytest.raises(Exception):  # noqa: B017 - the mapped error class is not the point here
        JiraClient(JIRA, CRED).upload_attachment("PROJ-1", str(source))
    assert route.call_count == 1


@pytest.mark.parametrize(
    ("name", "expected"), [("shot.png", "image/png"), ("notes.unknownext", "application/octet-stream")]
)
@respx.mock
def test_jira_upload_sends_a_guessed_media_type(tmp_path: Path, name: str, expected: str) -> None:
    source = tmp_path / name
    source.write_bytes(b"x")
    route = respx.post(f"{JIRA}/rest/api/2/issue/PROJ-1/attachments").mock(
        return_value=httpx.Response(200, json=[{"id": "1"}])
    )
    JiraClient(JIRA, CRED).upload_attachment("PROJ-1", str(source))
    body = route.calls[0].request.content
    assert f"Content-Type: {expected}".encode() in body
    assert route.calls[0].request.headers["X-Atlassian-Token"] == "nocheck"
    assert route.calls[0].request.headers["Authorization"] == "Bearer test-token"


# ---------------------------------------------------------------------------
# A login page served with 200 is an auth failure, not attachment bytes
# ---------------------------------------------------------------------------


@respx.mock
def test_jira_download_refuses_login_html(tmp_path: Path) -> None:
    respx.get(f"{JIRA}/rest/api/2/issue/PROJ-3").mock(return_value=httpx.Response(200, json=_issue_with_attachment()))
    respx.get(f"{JIRA}/secure/attachment/10/report.pdf").mock(
        return_value=httpx.Response(200, content=LOGIN_HTML, headers={"Content-Type": "text/html;charset=UTF-8"})
    )
    with pytest.raises(AuthError):
        JiraClient(JIRA, CRED).download_attachments("PROJ-3", tmp_path)
    assert not (tmp_path / "report.pdf").exists()


@respx.mock
def test_jira_download_keeps_a_real_html_attachment(tmp_path: Path) -> None:
    respx.get(f"{JIRA}/rest/api/2/issue/PROJ-3").mock(
        return_value=httpx.Response(200, json=_issue_with_attachment("text/html"))
    )
    respx.get(f"{JIRA}/secure/attachment/10/report.pdf").mock(
        return_value=httpx.Response(200, content=b"<html>notes</html>", headers={"Content-Type": "text/html"})
    )
    paths = JiraClient(JIRA, CRED).download_attachments("PROJ-3", tmp_path)
    assert paths[0].read_bytes() == b"<html>notes</html>"


@respx.mock
def test_confluence_download_refuses_seraph_login_reason(tmp_path: Path) -> None:
    respx.get(f"{CONF}/download/attachments/5/a.bin").mock(
        return_value=httpx.Response(
            200,
            content=b"<html>please log in</html>",
            headers={"Content-Type": "text/html", "X-Seraph-LoginReason": "AUTHENTICATED_FAILED"},
        )
    )
    with pytest.raises(AuthError):
        ConfluenceClient(CONF, CRED).download_attachment(
            "7", tmp_path / "a.bin", download_link="/download/attachments/5/a.bin"
        )
    assert not (tmp_path / "a.bin").exists()


_CONF_ATTACHMENT = {
    "id": "att7",
    "type": "attachment",
    "title": "a.png",
    "version": {"number": 1},
    "extensions": {"mediaType": "image/png", "fileSize": 4},
    "_links": {"download": "/download/attachments/5/a.png"},
}
_UNMARKED_HTML = b"<html><body>Session expired</body></html>"


@respx.mock
def test_confluence_download_all_refuses_html_for_a_non_html_attachment(tmp_path: Path) -> None:
    respx.get(f"{CONF}/rest/api/content/5/child/attachment").mock(
        return_value=httpx.Response(200, json={"results": [_CONF_ATTACHMENT], "size": 1, "_links": {}})
    )
    respx.get(f"{CONF}/download/attachments/5/a.png").mock(
        return_value=httpx.Response(200, content=_UNMARKED_HTML, headers={"Content-Type": "text/html"})
    )
    with pytest.raises(AuthError):
        ConfluenceClient(CONF, CRED).download_all_attachments("5", tmp_path)
    assert list(tmp_path.iterdir()) == []


@respx.mock
def test_confluence_single_download_uses_the_metadata_media_type(tmp_path: Path) -> None:
    respx.get(f"{CONF}/rest/api/content/att7").mock(return_value=httpx.Response(200, json=_CONF_ATTACHMENT))
    respx.get(f"{CONF}/download/attachments/5/a.png").mock(
        return_value=httpx.Response(200, content=_UNMARKED_HTML, headers={"Content-Type": "text/html"})
    )
    with pytest.raises(AuthError):
        ConfluenceClient(CONF, CRED).download_attachment("att7", tmp_path / "a.png")
    assert not (tmp_path / "a.png").exists()


_CONF_PAGE_WITH_IMAGE = {
    "id": "5",
    "type": "page",
    "status": "current",
    "title": "Page",
    "space": {"key": "SP", "name": "Space"},
    "version": {"number": 1},
    "body": {
        "storage": {
            "value": '<p><ac:image><ri:attachment ri:filename="a.png" /></ac:image></p>',
            "representation": "storage",
        }
    },
}


def _mock_page_with_unmarked_html_image() -> None:
    respx.get(f"{CONF}/rest/api/content/5").mock(return_value=httpx.Response(200, json=_CONF_PAGE_WITH_IMAGE))
    respx.get(f"{CONF}/rest/api/content/5/child/attachment").mock(
        return_value=httpx.Response(200, json={"results": [_CONF_ATTACHMENT], "size": 1, "_links": {}})
    )
    respx.get(f"{CONF}/download/attachments/5/a.png").mock(
        return_value=httpx.Response(200, content=_UNMARKED_HTML, headers={"Content-Type": "text/html"})
    )


@respx.mock
def test_confluence_download_with_a_link_uses_the_callers_media_type(tmp_path: Path) -> None:
    _mock_page_with_unmarked_html_image()
    with pytest.raises(AuthError):
        ConfluenceClient(CONF, CRED).download_attachment(
            "att7", tmp_path / "a.png", download_link="/download/attachments/5/a.png", media_type="image/png"
        )
    assert not (tmp_path / "a.png").exists()


@respx.mock
def test_sidecar_markdown_pull_refuses_html_for_an_image(tmp_path: Path) -> None:
    from atlassian_skills.confluence.pull_md import pull_md

    _mock_page_with_unmarked_html_image()
    with pytest.raises(AuthError):
        pull_md(
            ConfluenceClient(CONF, CRED),
            "5",
            tmp_path / "page.md",
            resolve_assets="sidecar",
            asset_dir=tmp_path / "assets",
        )
    assert not (tmp_path / "page.md").exists()
    assert not (tmp_path / "assets" / "a.png").exists()


@respx.mock
def test_managed_asset_snapshot_refuses_html_for_an_image() -> None:
    from atlassian_skills.confluence.asset_sync import snapshot_remote_attachments

    _mock_page_with_unmarked_html_image()
    with pytest.raises(AuthError):
        snapshot_remote_attachments(ConfluenceClient(CONF, CRED), "5")


@respx.mock
def test_redirect_to_dashboard_is_reported_as_login() -> None:
    respx.get(f"{JIRA}/secure/attachment/10/report.pdf").mock(
        return_value=httpx.Response(302, headers={"Location": f"{JIRA}/secure/dashboard.jspa"})
    )
    with pytest.raises(AuthError):
        BaseClient(JIRA, CRED).get("/secure/attachment/10/report.pdf")


# ---------------------------------------------------------------------------
# Malformed redirect targets and the User-Agent
# ---------------------------------------------------------------------------


@respx.mock
def test_redirect_to_malformed_url_is_a_validation_error() -> None:
    respx.get(f"{JIRA}/rest/x").mock(return_value=httpx.Response(302, headers={"Location": "https:evil.example"}))
    with pytest.raises(ValidationError):
        BaseClient(JIRA, CRED).get("/rest/x")


@respx.mock
def test_requests_carry_an_atls_user_agent() -> None:
    route = respx.get(f"{JIRA}/rest/x").mock(return_value=httpx.Response(200, json={}))
    BaseClient(JIRA, CRED).get("/rest/x")
    assert route.calls[0].request.headers["User-Agent"] == f"atls/{__version__}"


@pytest.mark.parametrize(
    ("reason", "refused"), [("OK, OK", False), ("OK,OK", False), ("OK, AUTHENTICATION_DENIED", True)]
)
@respx.mock
def test_a_repeated_seraph_reason_is_read_value_by_value(reason: str, refused: bool) -> None:
    respx.get(f"{CONF}/download/attachments/5/a.png").mock(
        return_value=httpx.Response(
            200, content=b"\x89PNG", headers={"Content-Type": "image/png", "X-Seraph-LoginReason": reason}
        )
    )
    client = ConfluenceClient(CONF, CRED)
    if refused:
        with pytest.raises(AuthError):
            client.get_attachment_bytes("/download/attachments/5/a.png", media_type="image/png")
    else:
        assert client.get_attachment_bytes("/download/attachments/5/a.png", media_type="image/png") == b"\x89PNG"


@pytest.mark.parametrize("declared", ["application/octet-stream", "application/octet-stream; charset=binary", None])
@respx.mock
def test_an_html_file_declared_as_octet_stream_is_judged_by_login_markers(declared: str | None) -> None:
    route = respx.get(f"{CONF}/download/attachments/5/page.html")
    client = ConfluenceClient(CONF, CRED)

    route.mock(return_value=httpx.Response(200, content=_UNMARKED_HTML, headers={"Content-Type": "text/html"}))
    assert client.get_attachment_bytes("/download/attachments/5/page.html", media_type=declared) == _UNMARKED_HTML

    route.mock(return_value=httpx.Response(200, content=LOGIN_HTML, headers={"Content-Type": "text/html"}))
    with pytest.raises(AuthError):
        client.get_attachment_bytes("/download/attachments/5/page.html", media_type=declared)
