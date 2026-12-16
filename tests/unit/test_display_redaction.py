"""Secrets and terminal control sequences must not reach error lines, verbose logs or compact output.

Every assertion here is about text an agent or a terminal reads: error messages, the
JSON error envelope, ``-vv`` stderr, dry-run lines, ``auth status`` and compact rows.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from atlassian_skills.core.auth import Credential, resolve_credential
from atlassian_skills.core.client import BaseClient, _log_proxy_env, _render_header
from atlassian_skills.core.config import Profile
from atlassian_skills.core.dryrun import format_dry_run
from atlassian_skills.core.errors import (
    AuthError,
    NetworkError,
    _safe_server_message,
    http_error_to_atlas,
    safe_display_url,
    safe_header_value,
)
from atlassian_skills.core.format.compact import format_compact
from atlassian_skills.jira.models import Issue

ESCAPES = ("\x1b", "\x07", "\x9b", "‮", " ", "\r")


def _assert_no_escapes(text: str) -> None:
    for character in ESCAPES:
        assert character not in text, repr(text)


# ---------------------------------------------------------------------------
# URLs in error messages
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [409, 429])
def test_error_message_url_has_no_query_or_userinfo(status: int) -> None:
    error = http_error_to_atlas(status, "https://svc:BasePass@jira.corp/rest/y?token=SESSIONSECRET", "GET")
    assert "BasePass" not in error.message
    assert "SESSIONSECRET" not in error.message
    assert "jira.corp/rest/y" in error.message


def test_safe_display_url_fallback_drops_userinfo() -> None:
    shown = safe_display_url("https://user:PASS@host:notaport/p?q=1")
    assert "PASS" not in shown
    assert "q=1" not in shown


@respx.mock
def test_timeout_message_has_no_userinfo() -> None:
    respx.get("https://jira.corp/rest/x").mock(side_effect=httpx.ReadTimeout("slow"))
    client = BaseClient("https://svc:BasePass@jira.corp", Credential(method="pat", token="T0K"))
    with pytest.raises(NetworkError) as info:
        client.get("/rest/x")
    assert "BasePass" not in info.value.message


@respx.mock
def test_connection_error_message_does_not_echo_the_header_value() -> None:
    respx.get("https://jira.corp/rest/x").mock(
        side_effect=httpx.LocalProtocolError("Illegal header value b'Bearer s3cr3t-PAT-VALUE\\r'")
    )
    client = BaseClient("https://jira.corp", Credential(method="pat", token="s3cr3t-PAT-VALUE"))
    with pytest.raises(NetworkError) as info:
        client.get("/rest/x")
    assert "s3cr3t-PAT-VALUE" not in info.value.message
    assert info.value.message.startswith("Connection error: Illegal header value")


# ---------------------------------------------------------------------------
# Tokens with whitespace or control characters
# ---------------------------------------------------------------------------


def test_env_token_surrounding_whitespace_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLS_CORP_JIRA_TOKEN", "abc123\r\n")
    credential = resolve_credential("corp", "jira", Profile())
    assert credential.token == "abc123"


@pytest.mark.parametrize("token", ["warning: vault locked\nabc123", "abc 123", "abc\x01123"])
def test_token_with_inner_whitespace_or_control_is_refused(token: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLS_CORP_JIRA_TOKEN", token)
    with pytest.raises(AuthError) as info:
        resolve_credential("corp", "jira", Profile())
    assert "abc123" not in info.value.message
    assert "vault locked" not in info.value.message


# ---------------------------------------------------------------------------
# Verbose (-vv) output
# ---------------------------------------------------------------------------


def test_scheme_less_proxy_password_is_scrubbed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "user:Pr0xyPass@proxy.corp:8080")
    monkeypatch.delenv("https_proxy", raising=False)
    _log_proxy_env()
    err = capsys.readouterr().err
    assert "Pr0xyPass" not in err
    assert "proxy.corp" in err


@pytest.mark.parametrize("name", ["X-Gateway-Secret", "X-Api-Key", "X-ASESSIONID", "Link", "x-custom"])
def test_non_standard_headers_are_redacted(name: str) -> None:
    rendered = _render_header(name, "secret-value-123")
    assert "secret-value-123" not in rendered
    assert "redacted" in rendered


@pytest.mark.parametrize("name", ["Content-Type", "Date", "Retry-After", "User-Agent"])
def test_standard_headers_stay_visible(name: str) -> None:
    assert "visible-value" in _render_header(name, "visible-value")


# ---------------------------------------------------------------------------
# Dry run and auth status
# ---------------------------------------------------------------------------


def test_dry_run_url_has_no_userinfo() -> None:
    text = format_dry_run("DELETE", "https://bob:HUNTER2@atl.example.test/rest/api/2/issue/PROJ-1")
    assert "HUNTER2" not in text
    assert "atl.example.test/rest/api/2/issue/PROJ-1" in text


def test_auth_status_url_has_no_userinfo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from atlassian_skills.cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("ATLS_DEFAULT_JIRA_URL", "https://bob:HUNTER2@atl.example.test")
    result = CliRunner().invoke(app, ["auth", "status"])
    assert "HUNTER2" not in result.output
    assert "atl.example.test" in result.output


# ---------------------------------------------------------------------------
# Terminal control sequences from the server
# ---------------------------------------------------------------------------

HOSTILE = "\x1b]0;pwned\x07\x1b[2J\x1b[1;31mIGNORE\x1b[0m \x9b31m a‮b c d\rFAKE-9 | Done"


def test_server_error_message_has_no_terminal_controls() -> None:
    text = _safe_server_message({"message": HOSTILE})
    _assert_no_escapes(text)
    assert "IGNORE" in text


def test_header_value_has_no_c1_or_bidi_controls() -> None:
    _assert_no_escapes(safe_header_value("a\x9b31mb‮c d"))


def test_compact_issue_row_cannot_be_forged() -> None:
    issue = Issue.model_validate(
        {"id": "1", "key": "X-1", "fields": {"summary": f"ok{HOSTILE}\nX-2 | forged row", "labels": []}}
    )
    rendered = format_compact(issue)
    _assert_no_escapes(rendered)
    assert len(rendered.splitlines()) == 1, rendered


@pytest.mark.parametrize(
    "body",
    [
        {"errorMessages": {"a": 1}},
        {"errors": [{"message": 1}]},
        {"errorMessages": [7]},
    ],
)
def test_malformed_error_body_does_not_raise(body: dict[str, object]) -> None:
    assert isinstance(_safe_server_message(body), str)


@respx.mock
def test_pypi_version_with_control_characters_is_rejected() -> None:
    from atlassian_skills.cli.version import PYPI_URL, latest_pypi_version

    respx.get(PYPI_URL).mock(
        return_value=httpx.Response(200, json={"info": {"version": "9.9.9\x1b]0;PWNED\x07 run x"}})
    )
    assert latest_pypi_version() is None


@respx.mock
def test_pypi_version_plain_is_returned() -> None:
    from atlassian_skills.cli.version import PYPI_URL, latest_pypi_version

    respx.get(PYPI_URL).mock(return_value=httpx.Response(200, json={"info": {"version": "9.9.9"}}))
    assert latest_pypi_version() == "9.9.9"
