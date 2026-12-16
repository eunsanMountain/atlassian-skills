"""Paths the server hands back must stay under the configured base path.

A download link, a next-page link or an attachment content URL comes from the server
and is requested with the caller's credentials. The origin was already checked; these
tests cover the path, for an instance installed under a context path such as `/wiki`.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from atlassian_skills.confluence.client import ConfluenceClient
from atlassian_skills.core.auth import Credential
from atlassian_skills.core.errors import ValidationError
from atlassian_skills.jira.client import JiraClient

CRED = Credential(method="pat", token="test-token")
WIKI = "https://h.example.com/wiki"
JIRA = "https://h.example.com/jira"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 16


def _attachments(download: str, next_link: str | None = None) -> dict[str, object]:
    links: dict[str, str] = {}
    if next_link is not None:
        links["next"] = next_link
    return {
        "results": [
            {
                "id": "att1",
                "type": "attachment",
                "title": "a.png",
                "version": {"number": 1},
                "extensions": {"mediaType": "image/png", "fileSize": len(PNG)},
                "_links": {"download": download},
            }
        ],
        "size": 1,
        "_links": links,
    }


ESCAPING_LINKS = [
    "/../../outside/x",
    "/download/../../outside/x",
    "/%2e%2e/outside/x",
    "/download/%2E%2E/%2e%2e/outside/x",
    "/download\\..\\..\\outside\\x",
    "https://h.example.com/outside/x",
    "https://h.example.com/wiki/../outside/x",
    "https://h.example.com/wikiother/x",
    "//h.example.com/outside/x",
    "/download/..;x/..;/outside/x",
    "https://h.example.com/wiki/x/..;/outside/x",
    "/download/.;x/%2e%2e;/%2e%2e;/outside/x",
]


@pytest.mark.parametrize("link", ESCAPING_LINKS)
@respx.mock
def test_a_confluence_download_link_outside_the_base_path_is_not_requested(link: str) -> None:
    outside = respx.route(host="h.example.com", path__regex=r"^/(outside|wikiother)/").mock(
        return_value=httpx.Response(200, content=b"outside page")
    )
    client = ConfluenceClient(WIKI, CRED)

    with pytest.raises(ValidationError) as refused:
        client.fetch_attachment_bytes("att1", link)

    assert refused.value.context["reason"] == "server_path_outside_base"
    assert outside.called is False


@pytest.mark.parametrize("link", ["/download/attachments/1/a.png", f"{WIKI}/download/attachments/1/a.png"])
@respx.mock
def test_a_confluence_download_link_under_the_base_path_is_fetched(link: str) -> None:
    """Control: the relative and absolute forms the server really sends."""

    respx.get(f"{WIKI}/download/attachments/1/a.png").mock(return_value=httpx.Response(200, content=PNG))
    assert ConfluenceClient(WIKI, CRED).fetch_attachment_bytes("att1", link) == PNG


@respx.mock
def test_a_confluence_next_page_link_outside_the_base_path_is_not_requested() -> None:
    respx.get(f"{WIKI}/rest/api/content/1/child/attachment").mock(
        return_value=httpx.Response(200, json=_attachments("/download/attachments/1/a.png", "/../outside/next"))
    )
    outside = respx.route(host="h.example.com", path__startswith="/outside/").mock(
        return_value=httpx.Response(200, json={"results": [], "_links": {}})
    )

    with pytest.raises(ValidationError) as refused:
        ConfluenceClient(WIKI, CRED).list_attachments("1")

    assert refused.value.context["reason"] == "server_path_outside_base"
    assert outside.called is False


@respx.mock
def test_a_confluence_search_next_link_outside_the_base_path_is_not_requested() -> None:
    respx.get(f"{WIKI}/rest/api/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [{"content": {"id": "1", "type": "page", "title": "T"}}],
                "size": 1,
                "totalSize": 2,
                "_links": {"next": "/rest/../../outside/search?start=1"},
            },
        )
    )
    outside = respx.route(host="h.example.com", path__startswith="/outside/").mock(
        return_value=httpx.Response(200, json={"results": [], "_links": {}})
    )

    with pytest.raises(ValidationError) as refused:
        ConfluenceClient(WIKI, CRED).search("type=page", limit=5)

    assert refused.value.context["reason"] == "server_path_outside_base"
    assert outside.called is False


@respx.mock
def test_a_confluence_next_page_link_under_the_base_path_is_followed() -> None:
    """Control: an ordinary second page is still read."""

    route = respx.get(f"{WIKI}/rest/api/content/1/child/attachment")
    route.side_effect = [
        httpx.Response(
            200,
            json=_attachments("/download/attachments/1/a.png", "/rest/api/content/1/child/attachment?start=1"),
        ),
        httpx.Response(200, json=_attachments("/download/attachments/1/a.png")),
    ]

    assert len(ConfluenceClient(WIKI, CRED).list_attachments("1")) == 2


@pytest.mark.parametrize(
    "content_url",
    [
        "https://h.example.com/outside/secure/attachment/10/a.png",
        "https://h.example.com/jira/../outside/secure/attachment/10/a.png",
        "https://h.example.com/jira/secure/%2e%2e/%2e%2e/outside/a.png",
    ],
)
@respx.mock
def test_a_jira_attachment_content_url_outside_the_base_path_is_not_requested(content_url: str, tmp_path: Path) -> None:
    respx.get(f"{JIRA}/rest/api/2/issue/PROJ-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "fields": {
                    "attachment": [{"id": "10", "filename": "a.png", "mimeType": "image/png", "content": content_url}]
                }
            },
        )
    )
    outside = respx.route(host="h.example.com", path__startswith="/outside/").mock(
        return_value=httpx.Response(200, content=b"outside page")
    )

    with pytest.raises(ValidationError) as refused:
        JiraClient(JIRA, CRED).download_attachments("PROJ-1", tmp_path)

    assert refused.value.context["reason"] == "server_path_outside_base"
    assert outside.called is False
    assert list(tmp_path.iterdir()) == []


@respx.mock
def test_a_jira_attachment_content_url_under_the_base_path_is_downloaded(tmp_path: Path) -> None:
    """Control."""

    respx.get(f"{JIRA}/rest/api/2/issue/PROJ-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "fields": {
                    "attachment": [
                        {
                            "id": "10",
                            "filename": "a.png",
                            "mimeType": "image/png",
                            "content": f"{JIRA}/secure/attachment/10/a.png",
                        }
                    ]
                }
            },
        )
    )
    respx.get(f"{JIRA}/secure/attachment/10/a.png").mock(return_value=httpx.Response(200, content=PNG))

    [saved] = JiraClient(JIRA, CRED).download_attachments("PROJ-1", tmp_path)
    assert saved.read_bytes() == PNG


@respx.mock
def test_an_instance_at_the_root_still_refuses_dot_segments() -> None:
    root = "https://h.example.com"
    outside = respx.route(host="h.example.com").mock(return_value=httpx.Response(200, content=PNG))

    with pytest.raises(ValidationError) as refused:
        ConfluenceClient(root, CRED).fetch_attachment_bytes("att1", "/download/../../x")
    assert refused.value.context["reason"] == "server_path_outside_base"
    assert outside.called is False

    assert ConfluenceClient(root, CRED).fetch_attachment_bytes("att1", "/download/attachments/1/a.png") == PNG


@pytest.mark.parametrize("location", ["/admin/secret", "https://h.example.com/outside/x", "/wiki/x/../../admin"])
def test_a_redirect_outside_the_base_path_is_not_followed(location: str) -> None:
    from atlassian_skills.core.client import BaseClient

    client = BaseClient(WIKI, CRED)
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{WIKI}/rest/api/x").mock(return_value=httpx.Response(302, headers={"location": location}))
        elsewhere = router.route(host="h.example.com").mock(return_value=httpx.Response(200, json={"ok": 1}))
        with pytest.raises(ValidationError) as caught:
            client.get("/rest/api/x")
    assert caught.value.context["reason"] == "unsafe_redirect"
    assert caught.value.context["http_status"] == 302
    assert caught.value.context["target_path"].startswith("/")
    assert caught.value.http_status == 302
    assert caught.value.http_url == f"{WIKI}/rest/api/x"
    assert not elsewhere.called


def test_a_redirect_under_the_base_path_is_followed() -> None:
    """Control: a redirect that stays under the base path is still followed."""

    from atlassian_skills.core.client import BaseClient

    client = BaseClient(WIKI, CRED)
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{WIKI}/rest/api/x").mock(return_value=httpx.Response(302, headers={"location": "/wiki/rest/y"}))
        router.get(f"{WIKI}/rest/y").mock(return_value=httpx.Response(200, json={"ok": 1}))
        assert client.get("/rest/api/x").json() == {"ok": 1}
