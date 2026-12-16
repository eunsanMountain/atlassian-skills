from __future__ import annotations

import contextlib
import math
import os
import re
import ssl
import sys
import time
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx

from atlassian_skills import __version__
from atlassian_skills.core.auth import Credential
from atlassian_skills.core.errors import (
    CONNECTION_HINT,
    PROXY_HINT,
    AuthError,
    NetworkError,
    RedirectInfo,
    ValidationError,
    http_error_to_atlas,
    safe_display_url,
    safe_header_value,
)
from atlassian_skills.core.pagination import collect_all, paginate_links, paginate_offset

_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
# A 5xx can arrive after the server already applied a write (a gateway timing out
# in front of a slow but successful POST), so only methods whose repetition is
# harmless are resent on 5xx. A 429 is refused before processing, so any method
# may be resent on it.
_RETRY_ON_SERVER_ERROR_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Confluence Server/DC serves attachment downloads (and some long-lived URLs)
# through 3xx redirects. Follow them only for safe methods, only on the
# configured origin, and never into a login flow (an expired session redirects
# to /login.action, whose HTML must not be mistaken for attachment bytes).
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 5
# Match the login *endpoint*, not the substring. Attachment download paths carry
# the filename (/download/attachments/<id>/login.png, weblogin-diagram.png), so a
# bare `"login" in path` check aborts legitimate downloads with a false auth error
# and defeats the redirect-following this guard exists to protect.
# Jira also bounces an unauthenticated attachment request to the dashboard.
_LOGIN_PATH_RE = re.compile(
    r"/(?:(?:do)?login(?:\.action|\.jsp)?|secure/dashboard\.jspa)(?:$|[/?])",
    re.IGNORECASE,
)
_LOGIN_FORM_MARKERS = (b'name="os_username"', b"name='os_username'")
LOGIN_PAGE_HINT = (
    "The server answered with its login page instead of the file. Some Server/DC instances "
    "accept a personal access token on the REST API but not on attachment downloads; basic "
    "auth (ATLS_<PROFILE>_<PRODUCT>_AUTH=basic with a username) may work there."
)
MAX_ATTACHMENT_DOWNLOAD_BYTES = 100 * 1024 * 1024
MAX_API_RESPONSE_BYTES = 100 * 1024 * 1024
MAX_ERROR_RESPONSE_BYTES = 64 * 1024

# --verbose rendering limits. The stderr this produces lands in agent
# transcripts and in bug reports users paste, so nothing here may echo a
# credential or a response body.
# Only standard headers are printed; any other header (a gateway secret, a
# session id, a Link carrying a token) is shown by name and length only.
_LOGGABLE_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "accept-language",
        "cache-control",
        "connection",
        "content-encoding",
        "content-length",
        "content-type",
        "date",
        "retry-after",
        "server",
        "transfer-encoding",
        "user-agent",
        "vary",
    }
)
MAX_VERBOSE_HEADER_LEN = 256
MAX_VERBOSE_KEY_LEN = 64
MAX_VERBOSE_JSON_KEYS = 30
# Guard on the *actual* body size, never on Content-Length: a chunked response
# has no such header and a lying one would let a 100MB body through.
MAX_VERBOSE_JSON_BYTES = 256 * 1024


def path_segment(value: str | int) -> str:
    """Encode one caller-supplied value as a single URL path segment.

    Every reserved character is escaped, `/` included, so the value can neither
    leave the endpoint it is placed in nor add a query or fragment. An empty value
    would drop the segment and address the parent resource, so it is refused.
    """
    text = str(value)
    if not text:
        raise ValidationError("An identifier in the request path is empty", context={"reason": "empty_path_segment"})
    return quote(text, safe="")


def numeric_path_segment(value: str | int, label: str, *, prefix: str = "") -> str:
    """Return an id the API defines as a number, refusing anything else.

    `prefix` admits one literal prefix before the digits (Confluence attachment
    ids are returned as `att<digits>`).
    """
    text = str(value)
    digits = text[len(prefix) :] if prefix and text.startswith(prefix) else text
    if not (digits.isascii() and digits.isdigit()):
        raise ValidationError(f"{label} must be a number", context={"reason": "non_numeric_id"})
    return text


def path_segments(value: str) -> str:
    """Encode a caller-supplied `/`-separated path, such as a file inside a repository.

    Each part is encoded on its own and the separators are kept. `.` and `..` parts
    are refused by `BaseClient.request` like any other dot segment.
    """
    if not value:
        raise ValidationError("A path in the request is empty", context={"reason": "empty_path_segment"})
    return "/".join(quote(part, safe="") for part in value.split("/"))


def _effective_port(url: httpx.URL) -> int | None:
    if url.port is not None:
        return url.port
    return {"http": 80, "https": 443}.get(url.scheme)


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host, _effective_port(url)


def _is_dot_segment(segment: str) -> bool:
    """`.` or `..`, also with a `;` path parameter (`..;x`), which some servers ignore."""
    return segment.split(";", 1)[0] in {".", ".."}


def contained_server_path(base_url: str, path: str) -> str:
    """Return ``path`` if requesting it stays under ``base_url``'s path, else refuse.

    For request paths the *server* supplied (a download link, a next-page link, an
    attachment content URL), which are sent with the caller's credentials. ``request``
    already holds an absolute URL to the configured origin; this holds both forms to the
    configured base path, so an instance at ``https://h/wiki`` cannot be steered to
    ``https://h/admin/x``, whether by an absolute URL or by dot segments that the URL
    layer or the server would resolve. Paths a caller builds do not go through this.
    """

    refused = ValidationError(
        "Server-supplied link leaves the configured base path",
        context={"reason": "server_path_outside_base"},
    )
    parts = urlsplit(path)
    if parts.netloc and not parts.scheme:
        raise refused
    # Decoded once, as the server would; a backslash is a separator to some servers.
    decoded = unquote(parts.path).replace("\\", "/")
    if any(_is_dot_segment(segment) for segment in decoded.split("/")):
        raise refused
    if parts.scheme:
        base_path = urlsplit(base_url).path.rstrip("/")
        if base_path and decoded != base_path and not decoded.startswith(f"{base_path}/"):
            raise refused
    return path


def _decoded_headers(headers: httpx.Headers) -> httpx.Headers:
    """Headers for a rebuilt response whose body has already been content-decoded.

    `iter_bytes()` yields *decoded* bytes, so the rebuilt response must not keep
    the original `content-encoding` — httpx would run the gzip decoder a second
    time over already-plain bytes and every compressed API response would die
    with `zlib.error: incorrect header check` (GitHub #16 follow-up, a 0.3.0
    regression). `content-length` describes the wire size, not the decoded size,
    so it is dropped for the same reason.
    """
    cleaned = httpx.Headers(headers)
    cleaned.pop("content-encoding", None)
    cleaned.pop("content-length", None)
    return cleaned


def _read_bounded_response(response: httpx.Response, max_bytes: int) -> httpx.Response:
    content_length = response.headers.get("content-length")
    if content_length is not None:
        try:
            declared_size = int(content_length)
        except ValueError:
            declared_size = None
        if declared_size is not None and declared_size > max_bytes:
            raise ValidationError(
                "Response exceeds the configured download size limit",
                context={
                    "reason": "response_too_large",
                    "max_bytes": max_bytes,
                    "content_length": declared_size,
                },
            )
    content = bytearray()
    for chunk in response.iter_bytes():
        if len(content) + len(chunk) > max_bytes:
            raise ValidationError(
                "Response exceeds the configured download size limit",
                context={"reason": "response_too_large", "max_bytes": max_bytes},
            )
        content.extend(chunk)
    return httpx.Response(
        response.status_code,
        headers=_decoded_headers(response.headers),
        content=bytes(content),
        request=response.request,
        extensions=response.extensions,
    )


def _read_error_response(response: httpx.Response) -> httpx.Response:
    content = bytearray()
    for chunk in response.iter_bytes():
        remaining = MAX_ERROR_RESPONSE_BYTES - len(content)
        if remaining <= 0:
            break
        content.extend(chunk[:remaining])
        if len(chunk) > remaining:
            break
    return httpx.Response(
        response.status_code,
        headers=_decoded_headers(response.headers),
        content=bytes(content),
        request=response.request,
        extensions=response.extensions,
    )


class BaseClient:
    def __init__(
        self,
        base_url: str,
        credential: Credential,
        timeout: float = 30.0,
        max_retries: int = 3,
        verify: ssl.SSLContext | bool = True,
        verbose: int = 0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.credential = credential
        self.timeout = timeout
        self.max_retries = max_retries
        self.verbose = verbose
        try:
            # An explicit agent: some WAFs answer the default python-httpx one with a 403
            # that looks like an authentication failure.
            self._client = httpx.Client(timeout=timeout, verify=verify, headers={"User-Agent": f"atls/{__version__}"})
        except OSError as error:  # ssl.SSLError is an OSError: a broken SSL_CERT_FILE/DIR lands here
            env_sources = [name for name in ("SSL_CERT_FILE", "SSL_CERT_DIR") if os.environ.get(name)]
            context: dict[str, Any] = {"reason": "invalid_trust_store"}
            if env_sources:
                context["env"] = ",".join(env_sources)
            raise ValidationError(
                f"TLS trust store could not be loaded ({type(error).__name__}: {safe_header_value(str(error), 200)})",
                hint=(
                    "The certificate source could not be read as PEM. Run `atls doctor` to see which "
                    "trust source is in effect and whether it loads. Explicit configuration wins over "
                    "the OS trust store, so unset SSL_CERT_FILE/SSL_CERT_DIR to fall back to the system "
                    "certificates. A broken SSL_CERT_FILE affects every tool that reads it (uv, pip), "
                    "not just atls."
                ),
                context=context,
            ) from error

    # ------------------------------------------------------------------
    # Core request with retry
    # ------------------------------------------------------------------

    @staticmethod
    def _elapsed_ms(started: float) -> int:
        return int((time.monotonic() - started) * 1000)

    def url_for(self, path: str, *, server_link: bool = False) -> str:
        """Return the URL `request` sends for `path`, or refuse the path.

        A `.` or `..` segment is refused in every path: clients normalise it away
        before sending, so it would address a different endpoint than the one
        written. A path the caller built must carry no raw `?` or `#` either (query
        values go through ``params=``); a link the server returned
        (``server_link=True``) may carry its own query string. `--dry-run` prints
        this URL, so it shows what would be sent.
        """
        if not server_link and ("?" in path or "#" in path):
            raise ValidationError(
                "Request path contains a raw '?' or '#'",
                context={"reason": "query_in_request_path"},
            )
        raw_path = path.split("#", 1)[0].split("?", 1)[0]
        if any(_is_dot_segment(unquote(part)) for part in raw_path.split("/")):
            raise ValidationError(
                "Request path contains a '.' or '..' segment",
                context={"reason": "dot_segment_in_request_path"},
            )
        try:
            candidate = httpx.URL(path)
        except (httpx.InvalidURL, ValueError) as error:
            raise ValidationError(
                "Request URL is malformed",
                context={"reason": "invalid_request_url"},
            ) from error
        if candidate.is_absolute_url:
            base = httpx.URL(self.base_url)
            if candidate.username or candidate.password or _origin(candidate) != _origin(base):
                raise ValidationError(
                    "Absolute request URL must match the configured Atlassian origin",
                    context={"reason": "unsafe_absolute_url"},
                )
            return path
        return f"{self.base_url}/{path.lstrip('/')}"

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        data: Any = None,
        files: Any = None,
        headers: dict[str, str] | None = None,
        max_response_bytes: int | None = None,
        retryable: bool | None = None,
        server_link: bool = False,
    ) -> httpx.Response:
        """Send one request with bounded retries.

        ``retryable=None`` (the default) retries GET/HEAD/OPTIONS on 429 and 5xx and
        every other method on 429 only. ``True`` retries any method on both;
        ``False`` never retries.

        ``path`` is checked by `url_for`; ``server_link=True`` marks a link the
        server returned (``_links.next``, a download link), which may carry its own
        query string.
        """
        if max_response_bytes is not None and max_response_bytes < 1:
            raise ValueError("max_response_bytes must be at least 1")
        url = self.url_for(path, server_link=server_link)
        merged_headers = {**self.credential.to_header(), **(headers or {})}
        if retryable is None:
            retry_statuses = _RETRY_STATUSES if method.upper() in _RETRY_ON_SERVER_ERROR_METHODS else frozenset({429})
        elif retryable:
            retry_statuses = _RETRY_STATUSES
        else:
            retry_statuses = frozenset()

        attempt = 0
        delay = 1.0
        redirects = 0
        total_start = time.monotonic()
        max_total_retry_seconds = 90.0

        while True:
            started = time.monotonic()
            if self.verbose >= 2:
                _log_headers(">", merged_headers)
                _log_proxy_env()
            try:
                response_limit = max_response_bytes or MAX_API_RESPONSE_BYTES
                with self._client.stream(
                    method,
                    url,
                    params=params,
                    json=json,
                    data=data,
                    files=files,
                    headers=merged_headers,
                ) as streamed:
                    if streamed.status_code in retry_statuses and attempt < self.max_retries:
                        response = httpx.Response(
                            streamed.status_code,
                            headers=_decoded_headers(streamed.headers),
                            content=b"",
                            request=streamed.request,
                            extensions=streamed.extensions,
                        )
                    elif streamed.is_success:
                        response = _read_bounded_response(streamed, response_limit)
                    else:
                        response = _read_error_response(streamed)
            except httpx.InvalidURL as exc:
                # A redirect target such as "https:evil.example" joins into a URL that
                # passes the origin check but cannot be sent.
                raise ValidationError(
                    "Request URL is malformed",
                    http_url=safe_display_url(url),
                    http_method=method,
                    context={"reason": "invalid_request_url"},
                ) from exc
            except httpx.TimeoutException as exc:
                if self.verbose:
                    _vlog(f"{method} {safe_display_url(url)} -> timeout ({self._elapsed_ms(started)}ms)")
                raise NetworkError(
                    f"Request timed out: {method} {safe_display_url(url)}",
                    hint=CONNECTION_HINT,
                    http_url=url,
                    http_method=method,
                ) from exc
            except httpx.RequestError as exc:
                if self.verbose:
                    _vlog(
                        f"{method} {safe_display_url(url)} -> transport error "
                        f"{type(exc).__name__} ({self._elapsed_ms(started)}ms)"
                    )
                raise NetworkError(
                    f"Connection error: {_transport_error_text(exc, self.credential)}",
                    hint=CONNECTION_HINT,
                    http_url=url,
                    http_method=method,
                ) from exc

            if self.verbose:
                _vlog(f"{method} {safe_display_url(url)} -> {response.status_code} ({self._elapsed_ms(started)}ms)")
                if self.verbose >= 2:
                    _log_headers("<", response.headers)
                if self.verbose >= 3:
                    _vlog(f"  body {_body_summary(response)}")

            if response.status_code in retry_statuses and attempt < self.max_retries:
                elapsed = time.monotonic() - total_start
                if elapsed >= max_total_retry_seconds:
                    # Retry budget exhausted — fall through to error handling below
                    _warn_retry(attempt, self.max_retries, 0, response.status_code)
                    break
                attempt += 1
                wait = _retry_wait(response, delay)
                # Cap wait to remaining budget
                wait = min(wait, max_total_retry_seconds - elapsed)
                _warn_retry(attempt, self.max_retries, wait, response.status_code)
                time.sleep(wait)
                delay *= 2
                continue

            # Success range
            if response.is_success:
                return response

            # Guarded redirect handling. Following stays restricted to safe
            # methods, but the Location is *collected* for every 3xx: a POST that
            # a corporate proxy bounces used to surface as a bare "HTTP 302" with
            # no clue where it was sent (GitHub #19).
            redirect_info: RedirectInfo | None = None
            if response.status_code in _REDIRECT_STATUSES:
                location = response.headers.get("location")
                if method.upper() in ("GET", "HEAD"):
                    redirects += 1
                    if location and redirects <= _MAX_REDIRECTS:
                        try:
                            target = httpx.URL(url).join(location)
                        except (httpx.InvalidURL, ValueError) as error:
                            raise ValidationError(
                                "Redirect target URL is malformed",
                                http_status=response.status_code,
                                http_url=url,
                                http_method=method,
                                context={"reason": "invalid_redirect_url"},
                            ) from error
                        base = httpx.URL(self.base_url)
                        if target.username or target.password or _origin(target) != _origin(base):
                            raise ValidationError(
                                "Redirect target must stay on the configured Atlassian origin",
                                hint=PROXY_HINT,
                                http_status=response.status_code,
                                http_url=url,
                                http_method=method,
                                context={
                                    "reason": "unsafe_redirect",
                                    "http_status": response.status_code,
                                    "target_host": safe_header_value(target.host),
                                },
                            )
                        if _LOGIN_PATH_RE.search(target.path):
                            raise AuthError(
                                "Server redirected to a login page; the session or token is not accepted",
                                http_status=response.status_code,
                                http_url=url,
                                http_method=method,
                                context={"reason": "redirected_to_login"},
                            )
                        # Followed with the caller's credentials, so held to the base path
                        # like any other server-supplied link.
                        try:
                            url = contained_server_path(self.base_url, str(target))
                        except ValidationError as error:
                            raise ValidationError(
                                "Redirect target must stay under the configured base path",
                                hint=PROXY_HINT,
                                http_status=response.status_code,
                                http_url=url,
                                http_method=method,
                                context={
                                    "reason": "unsafe_redirect",
                                    "http_status": response.status_code,
                                    "target_path": safe_header_value(target.path),
                                },
                            ) from error
                        # The Location URL carries its own query; do not re-apply params.
                        params = None
                        continue
                    redirect_info = RedirectInfo(
                        reason="too_many_redirects" if location else "redirect_without_location",
                        location=location,
                        redirects=redirects,
                    )
                else:
                    # Never follow a redirect for a mutating method — replaying the
                    # body against a new target is not safe. Report it instead.
                    redirect_info = RedirectInfo(reason="redirect_not_followed", location=location)

            # Non-retryable error
            body: str | None = None
            with contextlib.suppress(Exception):
                body = response.text

            raise http_error_to_atlas(response.status_code, url, method, body, redirect=redirect_info)

        # Retry budget exhausted — report the actual HTTP error
        body_text: str | None = None
        with contextlib.suppress(Exception):
            body_text = response.text
        raise http_error_to_atlas(response.status_code, url, method, body_text)

    # ------------------------------------------------------------------
    # Convenience wrappers
    # ------------------------------------------------------------------

    def get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        max_response_bytes: int | None = None,
        server_link: bool = False,
    ) -> httpx.Response:
        return self.request("GET", path, params=params, max_response_bytes=max_response_bytes, server_link=server_link)

    def post(
        self,
        path: str,
        *,
        json: Any = None,
        data: Any = None,
    ) -> httpx.Response:
        return self.request("POST", path, json=json, data=data)

    def put(self, path: str, *, json: Any = None) -> httpx.Response:
        return self.request("PUT", path, json=json)

    def delete(self, path: str, *, params: dict[str, Any] | None = None) -> httpx.Response:
        return self.request("DELETE", path, params=params)

    def get_attachment_bytes(self, path: str, *, media_type: str | None = None) -> bytes:
        """Download attachment bytes, refusing a login page served in their place.

        An expired or unaccepted credential on an attachment URL can come back as
        200 with the HTML login form, which would otherwise be saved under the
        attachment's name. ``media_type`` is the attachment's declared type, when
        known; an HTML response for a non-HTML attachment is treated as that case.
        ``path`` is the download link the server returned, query string included.
        """
        response = self.get(
            contained_server_path(self.base_url, path),
            max_response_bytes=MAX_ATTACHMENT_DOWNLOAD_BYTES,
            server_link=True,
        )
        if _is_login_page(response, media_type):
            raise AuthError(
                "Server returned its login page instead of the attachment",
                hint=LOGIN_PAGE_HINT,
                http_status=response.status_code,
                http_url=safe_display_url(path),
                http_method="GET",
                context={"reason": "login_page_returned"},
            )
        return response.content

    # ------------------------------------------------------------------
    # Pagination helpers
    # ------------------------------------------------------------------

    def get_paginated_offset(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        items_key: str = "issues",
        limit: int | None = None,
        max_results_per_page: int = 50,
    ) -> list[Any]:
        base_params = dict(params or {})

        def fetch(start_at: int, max_results: int) -> dict[str, Any]:
            p = {**base_params, "startAt": start_at, "maxResults": max_results}
            result: dict[str, Any] = self.get(path, params=p).json()
            return result

        pages = paginate_offset(fetch, max_results_per_page=max_results_per_page, limit=limit, items_key=items_key)
        return collect_all(pages, items_key=items_key)

    def get_paginated_links(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        items_key: str = "results",
        limit: int | None = None,
    ) -> list[Any]:
        base_params = dict(params or {})

        def fetch(next_url: str | None) -> dict[str, Any]:
            url = contained_server_path(self.base_url, next_url) if next_url else path
            result: dict[str, Any] = self.get(
                url, params=base_params if not next_url else None, server_link=bool(next_url)
            ).json()
            return result

        pages = paginate_links(fetch, limit=limit)
        return collect_all(pages, items_key=items_key)

    def close(self) -> None:
        self._client.close()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()

    def __enter__(self) -> BaseClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


# ------------------------------------------------------------------
# Internal helpers
# ------------------------------------------------------------------


def _vlog(message: str) -> None:
    """Emit a verbose line on stderr.

    stderr only: stdout is the machine-readable surface (`--format=json`) and the
    snapshot tests pin it, so verbose output must never reach it.
    """
    print(f"[atls] {message}", file=sys.stderr)


def _render_header(name: str, value: str) -> str:
    lowered = name.lower()
    if lowered == "location":
        # Hiding Location would defeat the point of verbose here — a proxy bounce
        # is invisible without it. Scrub the credential-bearing parts instead.
        return f"{name}: {safe_display_url(value)}"
    if lowered not in _LOGGABLE_HEADERS:
        return f"{safe_header_value(name, MAX_VERBOSE_KEY_LEN)}: <redacted len={len(value)}>"
    return f"{name}: {safe_header_value(value, MAX_VERBOSE_HEADER_LEN)}"


def _log_headers(marker: str, headers: Any) -> None:
    for name, value in headers.items():
        _vlog(f"  {marker} {_render_header(str(name), str(value))}")


def _log_proxy_env() -> None:
    def _read(*names: str, proxy_url: bool = False) -> str:
        for name in names:
            value = os.environ.get(name)
            if value:
                # A proxy URL can embed credentials (http://user:pass@proxy). httpx
                # also accepts it without a scheme, which urlsplit would read as a
                # path, so give it one before scrubbing.
                if proxy_url and "://" not in value:
                    value = f"http://{value}"
                return safe_display_url(value)
        return "(unset)"

    https_proxy = _read("HTTPS_PROXY", "https_proxy", proxy_url=True)
    _vlog(f"  env HTTPS_PROXY={https_proxy} NO_PROXY={_read('NO_PROXY', 'no_proxy')}")


def _body_summary(response: httpx.Response) -> str:
    """Describe a response body without ever echoing it.

    Bodies carry page content, SSO HTML with embedded tokens, and personal data;
    only shape metadata is safe to print.
    """
    content_type = safe_header_value(response.headers.get("content-type"), 100) or "(none)"
    size = len(response.content)
    summary = f"content-type={content_type} bytes={size}"
    if size > MAX_VERBOSE_JSON_BYTES:
        return f"{summary} (keys omitted: over {MAX_VERBOSE_JSON_BYTES // 1024}KB)"
    if "json" not in content_type.lower():
        return summary
    try:
        parsed = response.json()
    except Exception:
        return f"{summary} (unparseable json)"
    if not isinstance(parsed, dict):
        return f"{summary} json={type(parsed).__name__}"
    names = [safe_header_value(str(key), MAX_VERBOSE_KEY_LEN) for key in list(parsed)[:MAX_VERBOSE_JSON_KEYS]]
    remaining = len(parsed) - len(names)
    rendered = ", ".join(names) + (f", ... (+{remaining} more)" if remaining > 0 else "")
    return f"{summary} keys=[{rendered}]"


# h11 puts an illegal header value (a token with a stray CR, say) verbatim into
# its exception text.
_ILLEGAL_HEADER_VALUE_RE = re.compile(r"(Illegal header value )b?(['\"]).*?\2", re.DOTALL)


def _transport_error_text(exc: Exception, credential: Credential) -> str:
    """Exception text for a transport error with credential material removed.

    The text itself is kept: ``doctor`` reads OpenSSL's wording from it to tell a
    trust-store problem from an unreachable host.
    """
    text = _ILLEGAL_HEADER_VALUE_RE.sub(r"\1<redacted>", str(exc))
    for secret in (credential.token, *credential.to_header().values()):
        if secret:
            text = text.replace(secret, "<redacted>")
    return text


def _is_login_page(response: httpx.Response, media_type: str | None) -> bool:
    # A proxy can repeat the header (`OK, OK`); only a value other than OK is a failure.
    reasons = [value.strip().upper() for value in response.headers.get("X-Seraph-LoginReason", "").split(",")]
    if any(value and value != "OK" for value in reasons):
        return True
    if "text/html" not in response.headers.get("content-type", "").lower():
        return False
    # `application/octet-stream` says nothing about the content, so an HTML file uploaded
    # that way is judged by the login-form markers alone, as is one with no declared type.
    declared = (media_type or "").split(";", 1)[0].strip().lower()
    if declared and declared != "application/octet-stream" and "html" not in declared:
        return True
    head = response.content[:65536]
    return any(marker in head for marker in _LOGIN_FORM_MARKERS)


def _retry_wait(response: httpx.Response, default_delay: float) -> float:
    """Return seconds to wait before retry, honouring Retry-After if present."""
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            seconds = float(retry_after)
        except ValueError:
            seconds = None
        # A negative or non-finite value would make time.sleep raise; fall back to backoff.
        if seconds is not None and math.isfinite(seconds) and seconds >= 0:
            # Cap retry-after to prevent DoS via malicious header
            return min(seconds, 30.0)
    return default_delay


def _warn_retry(attempt: int, max_retries: int, wait: float, status: int) -> None:
    label = "rate-limited" if status == 429 else f"server error {status}"
    print(f"[atls] retry {attempt}/{max_retries} after {wait:.1f}s ({status} {label})", file=sys.stderr)
