from __future__ import annotations

import base64
import difflib
import mimetypes
import re
import ssl
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import parse_qs, unquote

import httpx

from atlassian_skills.confluence.models import (
    Attachment,
    Comment,
    ConfluenceSearchResult,
    Label,
    Page,
    SpaceTreeNode,
    SpaceTreeResult,
)
from atlassian_skills.core.attachment_io import (
    AttachmentWriteBatch,
    AttachmentWriter,
    allocate_attachment_filename,
    refuse_existing_destinations,
    resolve_attachment_writer,
)
from atlassian_skills.core.auth import Credential
from atlassian_skills.core.client import BaseClient, contained_server_path, numeric_path_segment, path_segment
from atlassian_skills.core.errors import AtlasError, ValidationError
from atlassian_skills.core.pagination import DEFAULT_MAX_PAGINATION_PAGES
from atlassian_skills.jira.models import User

#: The only modes `attachment upload-batch --if-exists` accepts. Anything else is a
#: caller error and is refused before any request; see `upload_attachments_batch`.
_IF_EXISTS_MODES = frozenset({"skip", "version", "replace"})

#: draw.io diagram files. Python's mimetypes table has no entry for `.drawio`, and a
#: diagram saved as `.xml` guesses `application/xml`; either way the draw.io macro
#: does not recognise the attachment.
_DRAWIO_MEDIA_TYPE = "application/vnd.jgraph.mxfile"
_UTF8_BOM = b"\xef\xbb\xbf"
_SNIFF_BYTES = 512


def content_id_segment(value: str | int) -> str:
    """A page, comment or attachment id as a path segment: digits, or `att` and digits."""
    return numeric_path_segment(value, "Confluence content id", prefix="att")


_DEFAULT_PORTS = {"http": 80, "https": 443}
_PAGE_REF_HINT = (
    "Give the numeric page id, or a link of the form .../pages/viewpage.action?pageId=N, "
    ".../spaces/KEY/pages/N/..., or a .../x/... short link. A /display/SPACE/Title link names "
    "the page by title only; its id is under Page Information."
)
_TINY_LINK_CODE = re.compile(r"[A-Za-z0-9_-]{1,11}")


def _tiny_link_page_id(code: str) -> str | None:
    """The page id a Confluence `/x/<code>` short link encodes, or None.

    The code is the page id as 8 little-endian bytes in base64 with `/` written
    as `-`, `+` as `_`, and the trailing `A`s and padding dropped.
    """
    if not _TINY_LINK_CODE.fullmatch(code):
        return None
    encoded = code.replace("-", "/").replace("_", "+").ljust(11, "A") + "="
    try:
        page_id = int.from_bytes(base64.b64decode(encoded, validate=True), "little")
    except ValueError:
        return None
    return str(page_id) if page_id > 0 else None


def page_id_from_ref(value: str, base_url: str) -> str:
    """Read a page id from a page link on the configured site; anything else is returned unchanged.

    Accepts `.../pages/viewpage.action?pageId=N`, `.../spaces/KEY/pages/N[/title]` and
    `.../x/<code>` short links. A link to another site, or one that does not carry
    the id itself (a `/display/SPACE/Title` link), is refused rather than resolved:
    the same number on another site is another page, and a title lookup is a guess
    at what the caller meant. A value that is not a link goes on to the usual
    numeric check unchanged.
    """
    text = value.strip()
    if "://" not in text:
        return value
    try:
        link = httpx.URL(text)
        host = link.host  # decoded lazily; a malformed IDNA label fails here
    except (httpx.InvalidURL, ValueError) as error:
        raise ValidationError(
            "Page link is not a valid URL",
            hint=_PAGE_REF_HINT,
            context={"reason": "page_url_invalid"},
        ) from error
    base = httpx.URL(base_url)
    base_path = base.path.rstrip("/")
    if (
        link.scheme.lower() not in {"http", "https"}
        or host.lower() != base.host.lower()
        or (link.port or _DEFAULT_PORTS.get(link.scheme.lower())) != (base.port or _DEFAULT_PORTS.get(base.scheme))
        or not (link.path == base_path or link.path.startswith(f"{base_path}/"))
    ):
        raise ValidationError(
            "Page link is not on the configured Confluence site",
            hint=_PAGE_REF_HINT,
            context={"reason": "page_url_other_site"},
        )
    segments = [unquote(part) for part in link.path[len(base_path) :].split("/") if part]
    page_id: str | None = None
    if segments == ["pages", "viewpage.action"]:
        ids = parse_qs(link.query.decode("ascii", errors="replace")).get("pageId", [])
        page_id = ids[0] if len(ids) == 1 else None
    elif len(segments) >= 4 and segments[0] == "spaces" and segments[2] == "pages":
        page_id = segments[3]
    elif len(segments) == 2 and segments[0] == "x":
        page_id = _tiny_link_page_id(segments[1])
    # A link names a page, so its id is digits only (no `att` attachment id, no separators).
    if page_id is None or not page_id.isascii() or not page_id.isdigit():
        raise ValidationError(
            "Page link does not carry a page id",
            hint=_PAGE_REF_HINT,
            context={"reason": "page_url_without_id"},
        )
    return page_id


def _upload_media_type(filename: str, stream: BinaryIO) -> str:
    """Content type for an upload part when the caller did not give one.

    A `.drawio` name or a body that starts with `<mxfile` (after an optional BOM and
    whitespace) is a draw.io diagram; anything else is guessed from the filename. The
    body is read only from a seekable stream, which is put back where it was.
    """
    if Path(filename).suffix.lower() == ".drawio":
        return _DRAWIO_MEDIA_TYPE
    if stream.seekable():
        start = stream.tell()
        head = stream.read(_SNIFF_BYTES)
        stream.seek(start)
        if head.removeprefix(_UTF8_BOM).lstrip().startswith(b"<mxfile"):
            return _DRAWIO_MEDIA_TYPE
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


class ConfluenceClient(BaseClient):
    def __init__(
        self,
        base_url: str,
        credential: Credential,
        timeout: float = 30.0,
        verify: ssl.SSLContext | bool = True,
        verbose: int = 0,
    ) -> None:
        super().__init__(base_url, credential, timeout, verify=verify, verbose=verbose)
        # Content type (`page`, `blogpost`) of each id this client has read, so a
        # write to that id names the type the server reported instead of `page`.
        self._content_types: dict[str, str] = {}

    def _remember_content_type(self, content_id: str, data: Any) -> None:
        if isinstance(data, dict) and isinstance(data.get("type"), str) and data["type"]:
            self._content_types[str(content_id)] = data["type"]

    def _content_type(self, content_id: str) -> str:
        """The content type of `content_id`, read from the server unless already known."""
        known = self._content_types.get(str(content_id))
        if known is not None:
            return known
        data = self.get(f"/rest/api/content/{content_id_segment(content_id)}", params={"expand": ""}).json()
        self._remember_content_type(content_id, data)
        return self._content_types.get(str(content_id), "page")

    # ------------------------------------------------------------------
    # Page read
    # ------------------------------------------------------------------

    def get_page_raw_text(
        self,
        page_id: str,
        expand: str = "body.storage,version,space,history",
    ) -> str:
        """Return verbatim response text (byte-preserving raw contract)."""
        return self.get(
            f"/rest/api/content/{content_id_segment(page_id)}",
            params={"expand": expand},
        ).text

    def get_page_raw(
        self,
        page_id: str,
        expand: str = "body.storage,version,space,history",
    ) -> dict[str, Any]:
        """Return the verbatim server JSON response (byte-preserving raw contract)."""
        result: dict[str, Any] = self.get(
            f"/rest/api/content/{content_id_segment(page_id)}",
            params={"expand": expand},
        ).json()
        self._remember_content_type(page_id, result)
        return result

    def get_page(
        self,
        page_id: str,
        expand: str = "body.storage,version,space,history",
        include_body: bool = True,
    ) -> Page:
        # Task 2: Expand minimization — omit body.storage when not needed.
        if not include_body:
            parts = [p.strip() for p in expand.split(",") if not p.strip().startswith("body")]
            expand = ",".join(parts) if parts else "version,space,history"
        data = self.get(
            f"/rest/api/content/{content_id_segment(page_id)}",
            params={"expand": expand},
        ).json()
        self._remember_content_type(page_id, data)
        return Page.model_validate(data)

    def get_page_history(
        self,
        page_id: str,
        version: int,
    ) -> Page:
        """Get a specific historical version of a page."""
        data = self.get(
            f"/rest/api/content/{content_id_segment(page_id)}",
            params={
                "status": "historical",
                "version": version,
                "expand": "body.storage,version,space",
            },
        ).json()
        return Page.model_validate(data)

    def get_page_diff(
        self,
        page_id: str,
        from_ver: int,
        to_ver: int,
    ) -> str:
        """Fetch two historical versions and return a unified diff."""
        old_body = self._get_version_body(page_id, from_ver)
        new_body = self._get_version_body(page_id, to_ver)

        old_lines = old_body.splitlines(keepends=True)
        new_lines = new_body.splitlines(keepends=True)

        diff = difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"v{from_ver}",
            tofile=f"v{to_ver}",
        )
        return "".join(diff)

    def _get_version_body(self, page_id: str, version: int) -> str:
        """Fetch a historical version and extract its body text."""
        data: dict[str, Any] = self.get(
            f"/rest/api/content/{content_id_segment(page_id)}",
            params={
                "status": "historical",
                "version": version,
                "expand": "body.storage,version,space",
            },
        ).json()
        # Extract body from nested API structure: body.storage.value
        body = data.get("body", {}).get("storage", {}).get("value", "")
        if not body:
            # Fallback: preprocessed format with content.value
            body = data.get("content", {}).get("value", "") if isinstance(data.get("content"), dict) else ""
        return str(body)

    _IMAGE_EXTENSIONS: frozenset[str] = frozenset(
        {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".ico", ".tiff"}
    )

    def get_page_images(self, page_id: str) -> list[Attachment]:
        """List image attachments on a page.

        Extension fallback applies only when media_type is missing or ambiguous,
        not when the server explicitly reports a non-image MIME type.
        """
        attachments = self.list_attachments(page_id)
        result: list[Attachment] = []
        for a in attachments:
            mime = (a.media_type or "").lower()
            if mime.startswith("image/"):
                result.append(a)
                continue
            if not mime or mime in ("application/octet-stream", "binary/octet-stream"):
                if any(a.title.lower().endswith(ext) for ext in self._IMAGE_EXTENSIONS):
                    result.append(a)
        return result

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    def search(
        self,
        cql: str,
        limit: int = 25,
    ) -> ConfluenceSearchResult:
        # /rest/api/search on Server/DC is a universal CQL search: each result
        # is a heterogeneous entity — content (wrapped under a "content" key
        # holding {id, title, …}), space, or user. Only content results carry an
        # "id"; space/user results must be filtered out rather than fed to
        # Page.model_validate, which would otherwise raise a ValidationError on
        # the missing "id" field (GitHub #14).
        def _extract_pages(raw: list[Any]) -> list[Page]:
            out: list[Page] = []
            for i in raw:
                if isinstance(i, dict):
                    inner = i.get("content")
                    if isinstance(inner, dict) and "id" in inner:
                        i = inner
                if isinstance(i, dict) and "id" in i:
                    out.append(Page.model_validate(i))
            return out

        # Peek at the first page to capture server-side totalSize.
        first_resp = self.get(
            "/rest/api/search",
            params={"cql": cql, "limit": limit},
        ).json()
        total_size = first_resp.get("totalSize", first_resp.get("size", 0))
        pages: list[Page] = _extract_pages(first_resp.get("results", []))
        # Paginate against the count of content pages, not raw heterogeneous
        # results. Space/user entries are dropped by the filter and must not
        # count toward the caller's requested limit — otherwise a first page
        # padded with space/user hits would cut the result short even though
        # more content exists on later pages.
        next_url = first_resp.get("_links", {}).get("next")
        if next_url is not None and not isinstance(next_url, str):
            raise ValidationError(
                "Confluence search returned an invalid next-link token",
                context={"reason": "pagination_token_invalid"},
            )
        seen_next_urls: set[str] = set()
        page_count = 1
        while next_url and len(pages) < limit:
            if page_count >= DEFAULT_MAX_PAGINATION_PAGES:
                raise ValidationError(
                    "Confluence search exceeded the safe page limit",
                    context={"reason": "pagination_page_limit", "max_pages": DEFAULT_MAX_PAGINATION_PAGES},
                )
            if next_url in seen_next_urls:
                raise ValidationError(
                    "Confluence search returned a repeated next link",
                    context={"reason": "pagination_cycle"},
                )
            seen_next_urls.add(next_url)
            next_page = self.get(contained_server_path(self.base_url, next_url), server_link=True).json()
            page_count += 1
            pages.extend(_extract_pages(next_page.get("results", [])))
            next_url = next_page.get("_links", {}).get("next")
            if next_url is not None and not isinstance(next_url, str):
                raise ValidationError(
                    "Confluence search returned an invalid next-link token",
                    context={"reason": "pagination_token_invalid"},
                )
        return ConfluenceSearchResult(
            results=pages[:limit],
            total=total_size,
            limit=limit,
        )

    # ------------------------------------------------------------------
    # Children
    # ------------------------------------------------------------------

    def get_children(
        self,
        page_id: str,
        limit: int = 25,
    ) -> list[Page]:
        items = self.get_paginated_links(
            f"/rest/api/content/{content_id_segment(page_id)}/child/page",
            # version: number and last-modified time; history: creation date.
            params={"limit": limit, "expand": "version,history"},
            items_key="results",
            limit=limit,
        )
        return [Page.model_validate(i) for i in items]

    # ------------------------------------------------------------------
    # Space tree
    # ------------------------------------------------------------------

    def get_space_tree(
        self,
        space_key: str,
        limit: int = 200,
    ) -> SpaceTreeResult:
        # /rest/api/space/{key}/content nests pages under "page.results",
        # not top-level "results", so we can't use get_paginated_links directly.
        resp = self.get(
            f"/rest/api/space/{path_segment(space_key)}/content",
            params={"type": "page", "expand": "ancestors", "limit": limit},
        ).json()
        page_section = resp.get("page", {})
        raw_items: list[dict[str, Any]] = page_section.get("results", [])
        nodes = [SpaceTreeNode.model_validate(i) for i in raw_items]
        # Derive depth from ancestors list
        for node in nodes:
            if node.ancestors:
                node.depth = len(node.ancestors)
                node.parent_id = node.ancestors[-1].id
        return SpaceTreeResult(
            space_key=space_key,
            total_pages=len(nodes),
            has_more=bool(page_section.get("_links", {}).get("next")),
            pages=sorted(nodes, key=lambda n: (n.depth, n.title)),
        )

    # ------------------------------------------------------------------
    # Comments
    # ------------------------------------------------------------------

    def list_comments(
        self,
        page_id: str,
    ) -> list[Comment]:
        items = self.get_paginated_links(
            f"/rest/api/content/{content_id_segment(page_id)}/child/comment",
            params={
                "expand": "body.view.value,version,extensions.inlineProperties,extensions.resolution",
                "depth": "all",
            },
            items_key="results",
        )
        return [Comment.model_validate(i) for i in items]

    # ------------------------------------------------------------------
    # Labels
    # ------------------------------------------------------------------

    def list_labels(self, page_id: str) -> list[Label]:
        data = self.get(f"/rest/api/content/{content_id_segment(page_id)}/label").json()
        items: list[Any] = data if isinstance(data, list) else data.get("results", [])
        return [Label.model_validate(i) for i in items]

    # ------------------------------------------------------------------
    # Attachments
    # ------------------------------------------------------------------

    def list_attachments(
        self,
        page_id: str,
        limit: int | None = None,
    ) -> list[Attachment]:
        page_size = min(limit, 200) if limit is not None else 200
        items = self.get_paginated_links(
            f"/rest/api/content/{content_id_segment(page_id)}/child/attachment",
            params={"limit": page_size, "expand": "version,extensions.mediaType,extensions.fileSize"},
            items_key="results",
            limit=limit,
        )
        # Attachment.model_validator extracts extensions.mediaType/fileSize automatically
        return [Attachment.model_validate(i) for i in items]

    def download_attachment(
        self,
        att_id: str,
        output_path: str | Path,
        *,
        download_link: str | None = None,
        writer: AttachmentWriter | None = None,
        overwrite: bool = False,
        media_type: str | None = None,
    ) -> Path:
        """Download a single attachment.

        If *download_link* (the ``_links.download`` path from the API) is
        provided it is used directly.  Otherwise the attachment metadata is
        fetched first to obtain the correct download path.  The previous
        ``/rest/api/content/{id}/download`` endpoint does not exist on
        Server/DC — see GitHub issue #1.

        An existing file at *output_path* is refused before anything is fetched,
        unless *overwrite* is set. *media_type* is the attachment's declared type, if
        the caller has it; it is read from the metadata when no link is given.
        """
        out = Path(output_path)
        if not overwrite:
            refuse_existing_destinations([out])
        out.parent.mkdir(parents=True, exist_ok=True)
        batch = AttachmentWriteBatch(writer or resolve_attachment_writer(out.parent), refuse_existing=not overwrite)
        try:
            batch.bind_directory(out.parent)
            content = self.fetch_attachment_bytes(att_id, download_link, media_type=media_type)
            batch.add(out, content)
            batch.commit()
        except OSError as exc:
            batch.abort()
            raise AtlasError(f"Failed to save attachment to {out}") from exc
        except BaseException:
            batch.abort()
            raise
        return out

    def fetch_attachment_bytes(
        self, att_id: str, download_link: str | None = None, *, media_type: str | None = None
    ) -> bytes:
        """Fetch attachment bytes without selecting or invoking a local writer.

        ``media_type`` is the attachment's declared type, when the caller has it; without a
        download link it is read from the metadata fetched for the link. It lets an HTML
        page served in place of a non-HTML attachment be recognised as a login page.
        """
        if not download_link:
            meta = self.get(f"/rest/api/content/{content_id_segment(att_id)}", params={"expand": ""}).json()
            download_link = meta.get("_links", {}).get("download")
            if not download_link:
                from atlassian_skills.core.errors import NotFoundError

                raise NotFoundError(f"No download link found for attachment {att_id}")
            extensions = meta.get("extensions")
            if media_type is None and isinstance(extensions, dict) and isinstance(extensions.get("mediaType"), str):
                media_type = extensions["mediaType"]
        return self.get_attachment_bytes(download_link, media_type=media_type)

    def download_all_attachments(self, page_id: str, output_dir: str | Path, *, overwrite: bool = False) -> list[Path]:
        """Download all attachments for a page to output_dir.

        An existing file at a destination is refused before anything is fetched,
        unless *overwrite* is set.
        """
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        writer = resolve_attachment_writer(out_dir)
        batch = AttachmentWriteBatch(writer, refuse_existing=not overwrite)
        paths: list[Path] = []
        used_names: set[str] = set()
        try:
            planned: list[tuple[Attachment, Path]] = []
            for att in self.list_attachments(page_id):
                safe_name = allocate_attachment_filename(att.title, att.id, used_names)
                dest = out_dir / safe_name
                if not dest.resolve().is_relative_to(out_dir.resolve()):
                    raise ValueError(f"Path traversal detected in attachment title: {att.title!r}")
                planned.append((att, dest))
            if not overwrite:
                refuse_existing_destinations(dest for _, dest in planned)
            for att, dest in planned:
                content = self.fetch_attachment_bytes(
                    att.id, att.links.download if att.links else None, media_type=att.media_type
                )
                batch.add(dest, content)
                paths.append(dest)
            batch.commit()
        except OSError as exc:
            batch.abort()
            raise AtlasError(f"Failed to save attachments to {out_dir}") from exc
        except BaseException:
            batch.abort()
            raise
        return paths

    # ------------------------------------------------------------------
    # User
    # ------------------------------------------------------------------

    def get_current_user(self) -> User:
        """GET /rest/api/user/current — current authenticated user."""
        data = self.get("/rest/api/user/current").json()
        return User.model_validate(data)

    # ------------------------------------------------------------------
    # User search (group member + fuzzy match)
    # ------------------------------------------------------------------

    def search_users(
        self,
        query: str,
        group_name: str = "confluence-users",
        limit: int = 200,
    ) -> list[User]:
        items = self.get_paginated_links(
            f"/rest/api/group/{path_segment(group_name)}/member",
            params={"limit": limit},
            items_key="results",
            limit=limit,
        )
        all_users = [User.model_validate(i) for i in items]
        if not query:
            return all_users
        q = query.lower()
        return [
            u
            for u in all_users
            if q in (u.display_name or "").lower() or q in (u.name or "").lower() or q in (u.email or "").lower()
        ]

    # ==================================================================
    # Write operations
    # ==================================================================

    # ------------------------------------------------------------------
    # Page CRUD
    # ------------------------------------------------------------------

    def create_page(
        self,
        space_key: str,
        title: str,
        body: str,
        ancestor_id: str | None = None,
        body_format: str = "storage",
    ) -> dict[str, Any]:
        """Create a new Confluence page."""
        payload: dict[str, Any] = {
            "type": "page",
            "title": title,
            "space": {"key": space_key},
            "body": {body_format: {"value": body, "representation": body_format}},
        }
        if ancestor_id:
            payload["ancestors"] = [{"id": ancestor_id}]
        response = self.request("POST", "/rest/api/content", json=payload, retryable=False)
        try:
            result = response.json()
        except ValueError as error:
            raise ValidationError(
                "Page create returned malformed JSON",
                context={"reason": "invalid_page_create_response"},
            ) from error
        if not isinstance(result, dict):
            raise ValidationError(
                "Page create returned an invalid response",
                context={"reason": "invalid_page_create_response"},
            )
        return result

    def update_page(
        self,
        page_id: str,
        title: str,
        body: str,
        version_number: int,
        body_format: str = "storage",
        *,
        reason: str | None = None,
        minor_edit: bool = False,
    ) -> dict[str, Any]:
        """Update an existing Confluence page (optimistic concurrency via version).

        The content type sent is the one this client last read for `page_id` (a blog
        post stays a `blogpost`), else `page`.
        """
        version: dict[str, Any] = {"number": version_number, "minorEdit": minor_edit}
        if reason is not None:
            version["message"] = reason
        payload: dict[str, Any] = {
            "type": self._content_types.get(str(page_id), "page"),
            "title": title,
            "body": {body_format: {"value": body, "representation": body_format}},
            "version": version,
        }
        return self.put(f"/rest/api/content/{content_id_segment(page_id)}", json=payload).json()  # type: ignore[no-any-return]

    def delete_page(self, page_id: str) -> None:
        """Delete a Confluence page."""
        self.delete(f"/rest/api/content/{content_id_segment(page_id)}")

    def move_page(
        self,
        page_id: str,
        position: str,
        target_id: str,
    ) -> dict[str, Any]:
        """Move a page relative to a target (append|above|below)."""
        return self.post(  # type: ignore[no-any-return]
            f"/rest/api/content/{content_id_segment(page_id)}/move/{path_segment(position)}/target/{content_id_segment(target_id)}",
        ).json()

    # ------------------------------------------------------------------
    # Comment write
    # ------------------------------------------------------------------

    def add_comment(
        self,
        page_id: str,
        body: str,
        body_format: str = "storage",
    ) -> dict[str, Any]:
        """Add a comment to a page.

        Uses POST /rest/api/content with a container field — the /child/comment
        sub-resource only accepts GET on Confluence Server/DC (POST returns 405).
        The container's type (`page` or `blogpost`) is read from the server unless
        this client already read the content.
        """
        payload: dict[str, Any] = {
            "type": "comment",
            "container": {"id": page_id, "type": self._content_type(page_id)},
            "body": {body_format: {"value": body, "representation": body_format}},
        }
        return self.post(  # type: ignore[no-any-return]
            "/rest/api/content",
            json=payload,
        ).json()

    def reply_to_comment(
        self,
        comment_id: str,
        body: str,
        body_format: str = "storage",
    ) -> dict[str, Any]:
        """Reply to an existing comment.

        Fetches the parent comment to resolve its container page, then creates
        a new comment under that page with the parent as an ancestor. A reply to
        an inline comment is sent with `extensions.location=inline`.
        """
        parent = self.get(f"/rest/api/content/{content_id_segment(comment_id)}", params={"expand": "container"}).json()
        container = parent.get("container", {})
        container_id = container.get("id", comment_id)
        container_type = container.get("type") if isinstance(container.get("type"), str) else "page"

        payload: dict[str, Any] = {
            "type": "comment",
            "container": {"id": container_id, "type": container_type},
            "ancestors": [{"id": comment_id}],
            "body": {body_format: {"value": body, "representation": body_format}},
        }
        # A reply to an inline comment is itself inline; without the location the
        # server files it as a page (footer) comment.
        extensions = parent.get("extensions")
        if isinstance(extensions, dict) and extensions.get("location") == "inline":
            payload["extensions"] = {"location": "inline"}
        return self.post(  # type: ignore[no-any-return]
            "/rest/api/content",
            json=payload,
        ).json()

    # ------------------------------------------------------------------
    # Label write
    # ------------------------------------------------------------------

    def add_label(
        self,
        page_id: str,
        labels: list[str],
    ) -> dict[str, Any]:
        """Add labels to a page."""
        payload = [{"name": name, "prefix": "global"} for name in labels]
        return self.post(  # type: ignore[no-any-return]
            f"/rest/api/content/{content_id_segment(page_id)}/label",
            json=payload,
        ).json()

    # ------------------------------------------------------------------
    # Attachment write
    # ------------------------------------------------------------------

    def upload_attachment(
        self,
        page_id: str,
        file_path: str | Path,
        comment: str | None = None,
        *,
        filename: str | None = None,
        attachment_id: str | None = None,
        source_stream: BinaryIO | None = None,
        media_type: str | None = None,
    ) -> dict[str, Any]:
        """Upload a single attachment to a page.

        `attachment_id` names an attachment the page already stores, and posts a new
        version of it instead of creating one. Server/DC refuses a create for a name it
        already holds, so a caller uploading the same filename twice has to say which
        stored attachment it means -- see `upload_attachments_batch`, which found this
        first.

        `media_type` sets the multipart part's content type. Without it the type is
        detected (see `_upload_media_type`).
        """
        path = Path(file_path)
        if source_stream is None and not path.exists():
            raise FileNotFoundError(path)
        return self._upload_attachment_raw(
            page_id,
            path,
            comment,
            filename=filename,
            attachment_id=attachment_id,
            source_stream=source_stream,
            media_type=media_type,
        )

    def _upload_attachment_raw(
        self,
        page_id: str,
        path: Path,
        comment: str | None = None,
        *,
        filename: str | None = None,
        attachment_id: str | None = None,
        source_stream: BinaryIO | None = None,
        media_type: str | None = None,
    ) -> dict[str, Any]:
        """Low-level attachment upload using httpx multipart."""
        url = f"/rest/api/content/{content_id_segment(page_id)}/child/attachment"
        if attachment_id is not None:
            url = f"{url}/{path_segment(attachment_id)}/data"
        upload_filename = filename or path.name

        def upload(stream: BinaryIO) -> Any:
            mime_type = media_type or _upload_media_type(upload_filename, stream)
            files = {"file": (upload_filename, stream, mime_type)}
            data: dict[str, str] | None = {"comment": comment} if comment else None
            return self.request(
                "POST",
                url,
                files=files,
                data=data,
                headers={"X-Atlassian-Token": "nocheck"},
                retryable=False,
            )

        try:
            if source_stream is None:
                with path.open("rb") as stream:
                    response = upload(stream)
            else:
                response = upload(source_stream)
        except OSError as error:
            raise ValidationError(
                "Attachment source file could not be read",
                context={"reason": "attachment_source_io_failed", "path": str(path)},
            ) from error
        try:
            payload = response.json()
        except ValueError as error:
            raise ValidationError(
                "Attachment upload returned malformed JSON",
                context={"reason": "invalid_attachment_upload_response"},
            ) from error
        if isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], dict):
            payload = payload[0]
        if not isinstance(payload, dict):
            raise ValidationError(
                "Attachment upload returned an invalid response",
                context={"reason": "invalid_attachment_upload_response"},
            )
        return payload

    def upload_attachments_batch(
        self,
        page_id: str,
        file_paths: list[str | Path],
        if_exists: str = "skip",
    ) -> list[dict[str, Any]]:
        """Upload multiple attachments sequentially.

        `if_exists` decides what happens when the page already holds that filename:

            skip              leave the stored file alone and report it skipped
            version/replace   post a new version of the stored attachment

        All three need the existing list, and only `skip` used to fetch it. `version`
        and `replace` were accepted by the CLI and then fell through to the create
        endpoint, where Confluence answers 400 "Cannot add a new attachment with same
        file name as an existing attachment" -- a message that never names the flag the
        caller passed. Measured on a page holding seven images that were all already attached: the batch
        failed on the first and took the page's publish with it.

        `version` and `replace` are deliberately the same operation. Confluence
        Server/DC has no way to overwrite attachment bytes without adding a version, so
        the honest choice is one behaviour under two accepted spellings rather than a
        `replace` that quietly deletes the version history to look different.
        """

        # Refused before the listing request, so a wrong mode costs nothing. The first
        # version of this branched on `if_exists == "skip"` and sent *everything else* to
        # the version endpoint -- which reads as a two-way choice, but the CLI takes a
        # free string, so `--if-exists=typo` published a new version of a file the caller
        # never meant to touch. An unrecognised mode is a caller error, not a default.
        if if_exists not in _IF_EXISTS_MODES:
            raise ValidationError(
                f"Unknown --if-exists mode: {if_exists}",
                hint=f"Use one of: {', '.join(sorted(_IF_EXISTS_MODES))}.",
                context={"reason": "unknown_if_exists", "allowed": sorted(_IF_EXISTS_MODES)},
            )

        existing_ids = {
            attachment.title: str(attachment.id)
            for attachment in self.list_attachments(page_id)
            if getattr(attachment, "id", None)
        }

        results: list[dict[str, Any]] = []
        for fp in file_paths:
            path = Path(fp)
            attachment_id = existing_ids.get(path.name)
            if attachment_id is not None and if_exists == "skip":
                results.append({"title": path.name, "skipped": True})
                continue
            # A stored file gets a new version; anything else is a create. Passing the
            # id switches `_upload_attachment_raw` to `child/attachment/{id}/data`,
            # which it already knew how to do.
            results.append(self._upload_attachment_raw(page_id, path, attachment_id=attachment_id))
        return results

    def delete_attachment(self, att_id: str) -> None:
        """Delete an attachment by its content ID."""
        self.delete(f"/rest/api/content/{content_id_segment(att_id)}")
