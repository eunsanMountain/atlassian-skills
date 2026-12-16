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
                    content_type = item.get("served_as", "image/png")
                    return httpx.Response(200, content=item["data"], headers={"Content-Type": content_type})
            return httpx.Response(404)
        update = re.fullmatch(rf"/rest/api/content/{PAGE_ID}/child/attachment/(att\d+)/data", path)
        if request.method == "POST" and (path == f"/rest/api/content/{PAGE_ID}/child/attachment" or update):
            body = request.read()
            filename = re.search(rb'filename="([^"]+)"', body)
            assert filename is not None
            boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
            part = next(chunk for chunk in body.split(b"--" + boundary) if b'name="file"' in chunk)
            data = part.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0]
            name = filename.group(1).decode()
            self.uploads.append((name, data))
            if update:
                [item] = [item for item in self.attachments if item["id"] == update.group(1)]
                item.update(version=item["version"] + 1, data=data)
                return httpx.Response(200, json=self._attachment(item))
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


_PULLED_IMAGE = '<p>Base</p><p><ac:image><ri:attachment ri:filename="diagram.png" /></ac:image></p>'


def _pull_with_image(server: FakePage, tmp_path: Path) -> Path:
    server.attachments.append({"id": "att9", "title": "diagram.png", "version": 1, "data": PNG})
    server.storage = _PULLED_IMAGE
    return _pull(tmp_path)


def _repoint_image(managed: Path, target: str) -> None:
    """Change only the visible path of the pulled image; its attachment marker stays."""

    text = managed.read_text(encoding="utf-8")
    edited, count = re.subn(r"\]\(([^)]*diagram\.png)\)", f"]({target})", text, count=1)
    assert count == 1, text
    managed.write_text(edited, encoding="utf-8")


@pytest.mark.parametrize(
    ("target", "data", "asset_reason"),
    [
        (".env", b"TOKEN=secret\n", "local_asset_hidden_path"),
        ("notes.txt", b"not an image\n", "local_asset_media_type"),
    ],
)
def test_a_pulled_image_repointed_at_another_file_is_refused(
    server: FakePage, tmp_path: Path, target: str, data: bytes, asset_reason: str
) -> None:
    managed = _pull_with_image(server, tmp_path)
    (managed.parent / target).write_bytes(data)
    _repoint_image(managed, target)

    code, dry = _invoke("push", PAGE_ID, "--md-file", str(managed), "--dry-run")
    assert code != 0, dry
    assert dry["error"]["context"]["asset_reason"] == asset_reason

    code, payload = _invoke("push", PAGE_ID, "--md-file", str(managed))
    assert code != 0, payload
    assert server.uploads == []
    assert server.puts == 0


def test_a_pulled_image_repointed_at_another_image_needs_consent(server: FakePage, tmp_path: Path) -> None:
    managed = _pull_with_image(server, tmp_path)
    other = PNG + b"\x00"
    (managed.parent / "other.png").write_bytes(other)
    _repoint_image(managed, "other.png")

    code, dry = _invoke("push", PAGE_ID, "--md-file", str(managed), "--dry-run")
    assert code == 0, dry
    assert dry["consent_required"] is True
    assert dry["assets"]["consent_required"] is True
    [updated] = [item for item in dry["assets"]["items"] if item["action"] == "update"]
    assert updated["reason"] == "asset_not_in_pull"
    fingerprint = dry["migration_fingerprint"]

    code, refused = _invoke("push", PAGE_ID, "--md-file", str(managed))
    assert code == 7, refused
    assert refused["error"]["context"]["reason"] == "migration_consent_required"
    assert server.uploads == []
    assert server.puts == 0

    code, published = _invoke("push", PAGE_ID, "--md-file", str(managed), "--accept-migration", fingerprint)
    assert code == 0, published
    assert server.uploads == [("diagram.png", other)]


def test_a_pulled_image_edited_in_place_needs_no_consent(server: FakePage, tmp_path: Path) -> None:
    """Control: replacing the bytes of the file the pull wrote is an ordinary update."""

    managed = _pull_with_image(server, tmp_path)
    [pulled] = list(managed.parent.rglob("diagram.png"))
    pulled.write_bytes(PNG + b"\x00")

    code, dry = _invoke("push", PAGE_ID, "--md-file", str(managed), "--dry-run")
    assert code == 0, dry
    assert dry["consent_required"] is False
    assert [item["action"] for item in dry["assets"]["items"]] == ["update"]


def _repoint_image_and_record(managed: Path, target: str) -> None:
    """Change the visible path of the pulled image and the path its asset record names."""

    text = managed.read_text(encoding="utf-8")
    edited = text.replace("](page.assets/diagram.png)", f"]({target})")
    edited = edited.replace("src=page.assets/diagram.png ", f"src={target} ")
    assert edited.count(target) == 2, edited
    managed.write_text(edited, encoding="utf-8")


@pytest.mark.parametrize(
    ("target", "data", "asset_reason"),
    [
        (".env", b"TOKEN=secret\n", "local_asset_hidden_path"),
        (".git/config", b"[remote]\n", "local_asset_hidden_path"),
        ("notes.txt", b"not an image\n", "local_asset_media_type"),
    ],
)
def test_a_pulled_image_whose_record_is_repointed_at_another_file_is_refused(
    server: FakePage, tmp_path: Path, target: str, data: bytes, asset_reason: str
) -> None:
    """The asset record is text in the managed file, so its path is not where the pull wrote."""

    managed = _pull_with_image(server, tmp_path)
    (managed.parent / target).parent.mkdir(parents=True, exist_ok=True)
    (managed.parent / target).write_bytes(data)
    _repoint_image_and_record(managed, target)

    code, dry = _invoke("push", PAGE_ID, "--md-file", str(managed), "--dry-run")
    assert code != 0, dry
    assert dry["error"]["context"]["asset_reason"] == asset_reason

    code, payload = _invoke("push", PAGE_ID, "--md-file", str(managed))
    assert code != 0, payload
    assert server.uploads == []
    assert server.puts == 0


@pytest.mark.parametrize("target", ["other.png", "page.assets/other.png"])
def test_a_pulled_image_whose_record_is_repointed_at_another_image_needs_consent(
    server: FakePage, tmp_path: Path, target: str
) -> None:
    """Another image, beside the file or in its asset directory, is not the file the pull wrote."""

    managed = _pull_with_image(server, tmp_path)
    other = PNG + b"\x00"
    (managed.parent / target).write_bytes(other)
    _repoint_image_and_record(managed, target)

    code, dry = _invoke("push", PAGE_ID, "--md-file", str(managed), "--dry-run")
    assert code == 0, dry
    assert dry["consent_required"] is True
    assert dry["assets"]["consent_required"] is True
    [updated] = [item for item in dry["assets"]["items"] if item["action"] == "update"]
    assert updated["reason"] == "asset_not_in_pull"

    code, refused = _invoke("push", PAGE_ID, "--md-file", str(managed))
    assert code == 7, refused
    assert refused["error"]["context"]["reason"] == "migration_consent_required"
    assert server.uploads == []
    assert server.puts == 0


@pytest.mark.parametrize(
    ("src", "data", "reason"),
    [
        (".env", b"TOKEN=secret\n", "local_asset_hidden_path"),
        ("notes.txt", b"not an image\n", "local_asset_media_type"),
        ("new.png", PNG, None),
    ],
)
def test_recovery_reapplies_the_upload_rules_to_a_create_receipt(
    tmp_path: Path, src: str, data: bytes, reason: str | None
) -> None:
    """Recovery rebuilds its plan from receipts in the local file, so it checks them again."""

    import hashlib

    from atlassian_skills.confluence.managed_operation import ManagedAssetOperation
    from atlassian_skills.confluence.migration_preflight import rebuild_managed_asset_plan
    from atlassian_skills.core.errors import ValidationError

    managed = tmp_path / "page.md"
    managed.write_text("x\n", encoding="utf-8")
    (tmp_path / src).write_bytes(data)
    receipt = ManagedAssetOperation(
        operation_id="op_" + "1" * 32,
        action="create",
        request_ordinal=0,
        materialization="local",
        src=src,
        local_sha256="sha256:" + hashlib.sha256(data).hexdigest(),
        remote_name=src,
        baseline_id=None,
        baseline_version=None,
        baseline_sha256=None,
        pre_upload_ids="sha256:" + "0" * 64,
    )
    if reason is None:
        [item], _digest, dirty = rebuild_managed_asset_plan(managed, (receipt,))
        assert item.action == "create" and dirty
        return
    with pytest.raises(ValidationError) as caught:
        rebuild_managed_asset_plan(managed, (receipt,))
    assert caught.value.context["reason"] == reason


def _pending_update(
    server: FakePage, tmp_path: Path, *, pulled_src: str, receipt_src: str, data: bytes
) -> tuple[Path, Any, str]:
    """A pulled page whose image record was replaced by an `update` receipt, as staging leaves it."""

    import dataclasses
    import hashlib

    from atlassian_skills.confluence.managed_operation import (
        ManagedAssetOperation,
        serialize_managed_asset_operation,
    )
    from atlassian_skills.core.managed_manifest import (
        canonical_asset_set_sha256,
        extract_asset_records,
        parse_managed_manifest,
        serialize_asset_record,
        serialize_managed_manifest,
    )

    managed = _pull_with_image(server, tmp_path)
    text = managed.read_text(encoding="utf-8")
    [record] = extract_asset_records(text)
    if pulled_src != record.src:
        # The pull may write into another directory, a hidden one included.
        moved = dataclasses.replace(record, src=pulled_src)
        (managed.parent / pulled_src).parent.mkdir(parents=True, exist_ok=True)
        (managed.parent / record.src).rename(managed.parent / pulled_src)
        text = text.replace(serialize_asset_record(record), serialize_asset_record(moved))
        text = text.replace(f"]({record.src})", f"]({pulled_src})")
        manifest = parse_managed_manifest(text)
        rebound = dataclasses.replace(manifest, assets=canonical_asset_set_sha256((moved,)))
        text = text.replace(serialize_managed_manifest(manifest), serialize_managed_manifest(rebound))
        record = moved
    target = managed.parent / receipt_src
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    receipt = ManagedAssetOperation(
        operation_id="op_" + "1" * 32,
        action="update",
        request_ordinal=0,
        materialization="local",
        src=receipt_src,
        local_sha256="sha256:" + hashlib.sha256(data).hexdigest(),
        remote_name=record.remote_name,
        baseline_id=record.remote_id,
        baseline_version=record.remote_version,
        baseline_sha256=record.sha256,
        pre_upload_ids=None,
    )
    pending = text.replace(serialize_asset_record(record), serialize_managed_asset_operation(receipt))
    assert pending != text
    managed.write_text(pending, encoding="utf-8")
    return managed, receipt, pending


@pytest.mark.parametrize(
    ("receipt_src", "data", "reason"),
    [
        (".env", b"TOKEN=secret\n", "local_asset_hidden_path"),
        ("notes.txt", b"not an image\n", "local_asset_media_type"),
    ],
)
def test_recovery_reapplies_the_upload_rules_to_an_update_receipt_off_the_pulled_path(
    server: FakePage, tmp_path: Path, receipt_src: str, data: bytes, reason: str
) -> None:
    """An update receipt names the baseline it replaces, not where the pull put that file."""

    from atlassian_skills.confluence.migration_preflight import rebuild_managed_asset_plan
    from atlassian_skills.core.errors import ValidationError

    managed, receipt, pending = _pending_update(
        server, tmp_path, pulled_src="page.assets/diagram.png", receipt_src=receipt_src, data=data
    )
    with pytest.raises(ValidationError) as caught:
        rebuild_managed_asset_plan(managed, (receipt,))
    assert caught.value.context["reason"] == reason
    with pytest.raises(ValidationError) as caught:
        rebuild_managed_asset_plan(managed, (receipt,), managed_text=pending)
    assert caught.value.context["reason"] == reason


def _detached_dir() -> str:
    """The hidden directory a pull writes this page's attachments without a Markdown anchor into."""

    import hashlib

    from atlassian_skills.core.site_identity import site_fingerprint

    identity = hashlib.sha256(site_fingerprint(BASE).encode() + b"\0" + PAGE_ID.encode()).hexdigest()
    return f".atls-detached-{identity}.assets"


@pytest.mark.parametrize("pulled_src", ["page.assets/diagram.png", "<detached>/diagram.png"])
def test_recovery_accepts_an_update_receipt_at_the_pulled_path(
    server: FakePage, tmp_path: Path, pulled_src: str
) -> None:
    """Control: the file the pull wrote is updated in place, a hidden pull directory included."""

    from atlassian_skills.confluence.migration_preflight import rebuild_managed_asset_plan

    pulled_src = pulled_src.replace("<detached>", _detached_dir())
    managed, receipt, pending = _pending_update(
        server, tmp_path, pulled_src=pulled_src, receipt_src=pulled_src, data=PNG + b"\x00"
    )
    [item], _digest, dirty = rebuild_managed_asset_plan(managed, (receipt,), managed_text=pending)
    assert item.action == "update" and dirty


@pytest.mark.parametrize(
    ("forged_src", "data", "reason"),
    [
        (".env", b"TOKEN=secret\n", "local_asset_hidden_path"),
        (".atls-detached-0123.assets/diagram.png", PNG + b"\x00", "local_asset_hidden_path"),
        ("notes.txt", b"not an image\n", "local_asset_media_type"),
    ],
)
def test_recovery_reapplies_the_upload_rules_when_the_record_and_manifest_name_another_file(
    server: FakePage, tmp_path: Path, forged_src: str, data: bytes, reason: str
) -> None:
    """The asset record and the manifest's asset hash are text in the managed file too."""

    from atlassian_skills.confluence.migration_preflight import rebuild_managed_asset_plan
    from atlassian_skills.core.errors import ValidationError

    managed, receipt, pending = _pending_update(
        server, tmp_path, pulled_src=forged_src, receipt_src=forged_src, data=data
    )
    with pytest.raises(ValidationError) as caught:
        rebuild_managed_asset_plan(managed, (receipt,), managed_text=pending)
    assert caught.value.context["reason"] == reason


def test_a_managed_pull_refuses_an_html_page_served_for_an_image(server: FakePage, tmp_path: Path) -> None:
    """A sign-in page without the usual form markers, sent with 200 for a PNG attachment."""

    page = b"<html><body>Session expired</body></html>"
    server.attachments.append(
        {"id": "att9", "title": "diagram.png", "version": 1, "data": page, "served_as": "text/html;charset=UTF-8"}
    )
    server.storage = _PULLED_IMAGE
    work = tmp_path / "work"
    work.mkdir()

    code, payload = _invoke("pull", PAGE_ID, "--output", str(work / "page.md"))
    assert code == 6, payload
    assert payload["error"]["context"]["reason"] == "login_page_returned"
    assert [path for path in work.rglob("*") if path.is_file()] == []
