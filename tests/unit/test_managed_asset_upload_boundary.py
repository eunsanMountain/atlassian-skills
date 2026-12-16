"""Which local files a managed Markdown push may upload as new attachments.

An image reference in a managed file names a local path, and a push used to upload
whatever that path held. These tests drive the real CLI and the real HTTP client
against a small stateful page served by `respx`: pull, edit the managed file, dry-run,
push. Only the server is simulated.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

from atlassian_skills.cli.main import app
from atlassian_skills.core.config import Config

BASE = "https://confluence.example.com"
PAGE_ID = "123"
runner = CliRunner()

# A one-pixel PNG: real bytes, so the media type, size and hash checks see an image.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
    "890000000a49444154789c6360000002000100ffff03000006000557bfabd400"
    "00000049454e44ae426082"
)


class FakePage:
    """One Confluence page with attachments, enough for a managed pull and push."""

    def __init__(self) -> None:
        self.storage = "<p>Base paragraph</p>"
        self.version = 4
        self.attachments: list[dict[str, Any]] = []
        self.uploads: list[tuple[str, bytes]] = []
        self.puts = 0

    def _page(self) -> dict[str, Any]:
        return {
            "id": PAGE_ID,
            "type": "page",
            "status": "current",
            "title": "Page",
            "space": {"key": "SP", "name": "Space", "type": "global"},
            "version": {"number": self.version},
            "body": {"storage": {"value": self.storage, "representation": "storage"}},
            "_links": {"webui": f"/pages/viewpage.action?pageId={PAGE_ID}"},
        }

    def _attachment(self, item: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": item["id"],
            "type": "attachment",
            "title": item["title"],
            "version": {"number": item["version"]},
            "extensions": {"mediaType": "image/png", "fileSize": len(item["data"])},
            "_links": {"download": f"/download/attachments/{PAGE_ID}/{item['title']}"},
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == f"/rest/api/content/{PAGE_ID}":
            return httpx.Response(200, json=self._page())
        if request.method == "GET" and path == f"/rest/api/content/{PAGE_ID}/child/attachment":
            results = [self._attachment(item) for item in self.attachments]
            return httpx.Response(200, json={"results": results, "size": len(results), "_links": {}})
        if request.method == "GET" and path.startswith(f"/download/attachments/{PAGE_ID}/"):
            name = path.rsplit("/", 1)[1]
            for item in self.attachments:
                if item["title"] == name:
                    return httpx.Response(200, content=item["data"], headers={"Content-Type": "image/png"})
            return httpx.Response(404)
        if request.method == "POST" and path == f"/rest/api/content/{PAGE_ID}/child/attachment":
            body = request.read()
            filename = re.search(rb'filename="([^"]+)"', body)
            assert filename is not None
            boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
            part = next(chunk for chunk in body.split(b"--" + boundary) if b'name="file"' in chunk)
            data = part.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0]
            name = filename.group(1).decode()
            self.uploads.append((name, data))
            item = {"id": f"att{len(self.attachments) + 1}", "title": name, "version": 1, "data": data}
            self.attachments.append(item)
            return httpx.Response(200, json={"results": [self._attachment(item)], "size": 1})
        if request.method == "PUT" and path == f"/rest/api/content/{PAGE_ID}":
            payload = json.loads(request.read())
            self.puts += 1
            self.version = payload["version"]["number"]
            self.storage = payload["body"]["storage"]["value"]
            return httpx.Response(200, json=self._page())
        return httpx.Response(599, json={"message": f"unexpected {request.method} {path}"})


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("ATLS_DEFAULT_CONFLUENCE_URL", BASE)
    monkeypatch.setenv("ATLS_DEFAULT_CONFLUENCE_TOKEN", "test-token")
    monkeypatch.setattr("atlassian_skills.cli.confluence.load_config", lambda: Config())
    page = FakePage()
    with respx.mock(assert_all_called=False) as router:
        router.route(host="confluence.example.com").mock(side_effect=page.handle)
        yield page


def _invoke(*args: str) -> tuple[int, dict[str, Any]]:
    result = runner.invoke(app, ["confluence", "page", "md", *args, "--format", "json"])
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        payload = {"raw": result.output}
    return result.exit_code, payload


def _pull(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    managed = work / "page.md"
    code, payload = _invoke("pull", PAGE_ID, "--output", str(managed))
    assert code == 0, payload
    return managed


def _append(managed: Path, line: str) -> None:
    managed.write_text(managed.read_text(encoding="utf-8") + f"\n{line}\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("reference", "files"),
    [
        (".env", {".env": b"TOKEN=secret\n"}),
        (".git/config", {".git/config": b"[remote]\n"}),
        # A dotted name that would otherwise pass the media check.
        (".hidden/pic.png", {".hidden/pic.png": PNG}),
    ],
)
def test_a_hidden_local_file_is_refused_and_nothing_is_uploaded(
    server: FakePage, tmp_path: Path, reference: str, files: dict[str, bytes]
) -> None:
    managed = _pull(tmp_path)
    for name, data in files.items():
        target = managed.parent / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    _append(managed, f"![x]({reference})")

    code, payload = _invoke("push", PAGE_ID, "--md-file", str(managed), "--dry-run")
    assert code != 0, payload
    assert payload["error"]["context"]["reason"] == "managed_asset_conflict"
    assert payload["error"]["context"]["asset_reason"] == "local_asset_hidden_path"

    code, payload = _invoke("push", PAGE_ID, "--md-file", str(managed))
    assert code != 0, payload
    assert server.uploads == []
    assert server.puts == 0


@pytest.mark.parametrize(
    ("name", "data", "asset_reason"),
    [
        ("notes.txt", b"not an image\n", "local_asset_media_type"),
        ("archive", b"no extension\n", "local_asset_media_type"),
    ],
)
def test_a_new_reference_that_is_not_an_image_is_refused(
    server: FakePage, tmp_path: Path, name: str, data: bytes, asset_reason: str
) -> None:
    managed = _pull(tmp_path)
    (managed.parent / name).write_bytes(data)
    _append(managed, f"![x]({name})")

    code, payload = _invoke("push", PAGE_ID, "--md-file", str(managed))
    assert code != 0, payload
    assert payload["error"]["context"]["asset_reason"] == asset_reason
    assert server.uploads == []
    assert server.puts == 0


def test_a_new_image_larger_than_the_limit_is_refused(
    server: FakePage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("atlassian_skills.confluence.local_assets.MAX_BYTES", len(PNG) - 1)
    managed = _pull(tmp_path)
    (managed.parent / "big.png").write_bytes(PNG)
    _append(managed, "![x](big.png)")

    code, payload = _invoke("push", PAGE_ID, "--md-file", str(managed))
    assert code != 0, payload
    assert payload["error"]["context"]["asset_reason"] == "local_asset_too_large"
    assert server.uploads == []


def test_a_hard_linked_new_image_is_refused(server: FakePage, tmp_path: Path) -> None:
    """Control: the managed planner already reads identities with hard links refused."""

    managed = _pull(tmp_path)
    (managed.parent / "orig.png").write_bytes(PNG)
    (managed.parent / "linked.png").hardlink_to(managed.parent / "orig.png")
    _append(managed, "![x](linked.png)")

    code, payload = _invoke("push", PAGE_ID, "--md-file", str(managed))
    assert code != 0, payload
    assert server.uploads == []
    assert server.puts == 0


def test_a_new_image_needs_the_returned_consent_and_then_uploads(server: FakePage, tmp_path: Path) -> None:
    managed = _pull(tmp_path)
    (managed.parent / "new.png").write_bytes(PNG)
    _append(managed, "![x](new.png)")

    code, dry = _invoke("push", PAGE_ID, "--md-file", str(managed), "--dry-run")
    assert code == 0, dry
    assert dry["consent_required"] is True
    assert dry["publish_consent_required"] is True
    assert dry["assets"]["consent_required"] is True
    [created] = [item for item in dry["assets"]["items"] if item["action"] == "create"]
    assert created["reason"] == "asset_not_in_pull"
    fingerprint = dry["migration_fingerprint"]
    assert isinstance(fingerprint, str) and fingerprint.startswith("mig_sha256:")
    [action] = dry["next_actions"]
    assert action["argv"][-2:] == ["--accept-migration", fingerprint]
    assert server.uploads == []

    code, refused = _invoke("push", PAGE_ID, "--md-file", str(managed))
    assert code == 7, refused
    assert refused["error"]["context"]["reason"] == "migration_consent_required"
    assert server.uploads == []
    assert server.puts == 0

    code, wrong = _invoke("push", PAGE_ID, "--md-file", str(managed), "--accept-migration", "mig_sha256:" + "0" * 64)
    assert code == 7, wrong
    assert server.uploads == []

    code, published = _invoke("push", PAGE_ID, "--md-file", str(managed), "--accept-migration", fingerprint)
    assert code == 0, published
    assert server.uploads == [("new.png", PNG)]
    assert server.puts == 1
    assert 'ri:filename="new.png"' in server.storage


def test_an_edit_without_new_assets_needs_no_asset_consent(server: FakePage, tmp_path: Path) -> None:
    """Control: an ordinary text edit is not asked about."""

    managed = _pull(tmp_path)
    _append(managed, "Another paragraph")

    code, dry = _invoke("push", PAGE_ID, "--md-file", str(managed), "--dry-run")
    assert code == 0, dry
    assert dry["consent_required"] is False
    assert dry["assets"]["consent_required"] is False
