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


@pytest.mark.parametrize("password", [" lead and trail ", "in ner\tpass", "ünï cödé!"])
def test_basic_password_is_kept_as_given(password: str) -> None:
    credential = resolve_credential("corp", "jira", Profile(), cli_token=password, cli_user="u", cli_auth="basic")
    assert credential.token == password


@pytest.mark.parametrize(("value", "password"), [(" pass word \r\n", " pass word "), ("\tpw \n", "\tpw ")])
def test_basic_env_password_loses_only_its_line_end(value: str, password: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLS_CORP_JIRA_TOKEN", value)
    monkeypatch.setenv("ATLS_CORP_JIRA_AUTH", "basic")
    monkeypatch.setenv("ATLS_CORP_JIRA_USER", "u")
    assert resolve_credential("corp", "jira", Profile()).token == password


@pytest.mark.parametrize(
    ("method", "stdout", "token"),
    [("basic", " pass word \r\n", " pass word "), ("basic", "pw\n", "pw"), ("pat", "  abc123  \n", "abc123")],
)
def test_command_output_loses_only_its_line_end_for_a_basic_password(
    method: str, stdout: str, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    monkeypatch.delenv("ATLS_CORP_JIRA_TOKEN", raising=False)
    monkeypatch.delenv("JIRA_PERSONAL_TOKEN", raising=False)
    monkeypatch.setenv("ATLS_CORP_JIRA_AUTH", method)
    monkeypatch.setenv("ATLS_CORP_JIRA_USER", "u")
    completed = subprocess.CompletedProcess(args="get-secret", returncode=0, stdout=stdout, stderr="")
    monkeypatch.setattr("atlassian_skills.core.auth.subprocess.run", lambda *args, **kwargs: completed)
    profile = Profile(storage="command", credential_command="get-secret")
    assert resolve_credential("corp", "jira", profile).token == token


@pytest.mark.parametrize("password", ["secret123\n", "secret123\r", "sec\x00ret123"])
def test_basic_password_with_a_line_break_or_nul_is_refused(password: str) -> None:
    with pytest.raises(AuthError) as info:
        resolve_credential("corp", "jira", Profile(), cli_token=password, cli_user="u", cli_auth="basic")
    assert "secret" not in info.value.message and "ret123" not in info.value.message
    assert "ret123" not in (info.value.hint or "")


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


# ---------------------------------------------------------------------------
# Markdown and JSON output
# ---------------------------------------------------------------------------


def test_md_issue_header_is_one_line_and_body_keeps_its_lines() -> None:
    from atlassian_skills.core.format.markdown import format_md_issue

    rendered = format_md_issue(
        {
            "key": "X-1",
            "summary": f"ok{HOSTILE}\n# X-2: forged",
            "status": {"name": "Open\nforged"},
            "description": f"first{HOSTILE}\nsecond",
        },
        skip_body_conversion=True,
    )
    _assert_no_escapes(rendered)
    assert rendered.splitlines()[0].startswith("# X-1: ok")
    assert "# X-2" not in rendered.splitlines()[1:]
    assert "\nsecond" in rendered


def test_md_page_header_and_body_have_no_terminal_controls() -> None:
    from atlassian_skills.core.format.markdown import format_page_md_document, format_page_md_header

    header = format_page_md_header(f"T{HOSTILE}\n# forged", f"SP{HOSTILE}", 3)
    rendered = format_page_md_document(header, f"body{HOSTILE}\nline two\n")
    _assert_no_escapes(rendered)
    assert rendered.splitlines()[0].startswith("# T")
    assert "# forged" not in rendered.splitlines()
    assert "\nline two" in rendered


@pytest.fixture
def _jira_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from atlassian_skills.core.config import Config

    monkeypatch.setenv("ATLS_DEFAULT_JIRA_URL", "https://jira.example.com")
    monkeypatch.setenv("ATLS_DEFAULT_JIRA_TOKEN", "test-token")
    monkeypatch.setattr("atlassian_skills.cli.jira.load_config", lambda: Config())


@pytest.mark.usefixtures("_jira_env")
@pytest.mark.parametrize(
    "extra",
    [[], ["--body-repr", "wiki"], ["--body-repr", "md"], ["--section", "Body"]],
)
@respx.mock
def test_md_issue_output_has_no_terminal_controls(extra: list[str]) -> None:
    from typer.testing import CliRunner

    from atlassian_skills.cli.main import app

    issue = {
        "id": "1",
        "key": "X-1",
        "fields": {
            "summary": f"s{HOSTILE}",
            "status": {"name": "Open"},
            # Converted bodies cannot carry C0 controls (the converter refuses them), so the
            # body uses the C1, bidi and line-separator characters that do get through.
            "description": "h2. Body\n\nbody \x9b31m a\u202eb c\u2028d\nmore",
        },
    }
    respx.get("https://jira.example.com/rest/api/2/issue/X-1").mock(return_value=httpx.Response(200, json=issue))
    result = CliRunner().invoke(app, ["--format", "md", "jira", "issue", "get", "X-1", *extra])
    assert result.exit_code == 0, result.output
    _assert_no_escapes(result.stdout)
    assert "body" in result.stdout


def test_json_output_escapes_c1_bidi_and_line_separators() -> None:
    import json

    from atlassian_skills.core.format.json_fmt import format_json

    value = "a\x9b31m b\u202ec\u2028d\u2029e\x85f\x7f"
    issue = Issue.model_validate({"id": "1", "key": "X-1", "fields": {"summary": value, "labels": []}})
    for data in (issue, [issue], {"summary": value}):
        rendered = format_json(data)
        for character in ("\x9b", "\u202e", "\u2028", "\u2029", "\x85", "\x7f"):
            assert character not in rendered, repr(rendered)
        decoded = json.loads(rendered)
        summary = decoded[0]["summary"] if isinstance(decoded, list) else decoded["summary"]
        assert summary == value


def test_raw_output_is_byte_preserving() -> None:
    """Control: `--format=raw` is the documented exception and keeps every byte."""

    from atlassian_skills.core.format.raw import format_raw

    assert format_raw(HOSTILE) == HOSTILE


@pytest.mark.parametrize("body_repr", ["md", "storage"])
@respx.mock
def test_md_page_output_has_no_terminal_controls(body_repr: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from atlassian_skills.cli.main import app
    from atlassian_skills.core.config import Config

    monkeypatch.setenv("ATLS_DEFAULT_CONFLUENCE_URL", "https://wiki.example.com")
    monkeypatch.setenv("ATLS_DEFAULT_CONFLUENCE_TOKEN", "test-token")
    monkeypatch.setattr("atlassian_skills.cli.confluence.load_config", lambda: Config())
    page = {
        "id": "123",
        "type": "page",
        "status": "current",
        "title": f"T{HOSTILE}",
        "space": {"key": "SP", "name": "Space"},
        "version": {"number": 2},
        "body": {"storage": {"value": "<p>body \x9b31m a‮b c d</p>", "representation": "storage"}},
    }
    respx.get("https://wiki.example.com/rest/api/content/123").mock(return_value=httpx.Response(200, json=page))
    result = CliRunner().invoke(app, ["--format", "md", "confluence", "page", "get", "123", "--body-repr", body_repr])
    assert result.exit_code == 0, result.output
    _assert_no_escapes(result.stdout)
    assert "body" in result.stdout


def _rows_of(model: str, payload: dict[str, object]) -> list[str]:
    import importlib

    module, name = model.rsplit(".", 1)
    instance = getattr(importlib.import_module(f"atlassian_skills.{module}"), name).model_validate(payload)
    return format_compact(instance).splitlines()


FORGED = "x\r\n2 | OPEN | forged row"


@pytest.mark.parametrize(
    ("model", "payload", "rows"),
    [
        (
            "bitbucket.models.PullRequest",
            {
                "id": 1,
                "version": 0,
                "title": FORGED,
                "state": "OPEN",
                "author": {"user": {"name": "a", "displayName": FORGED}},
                "fromRef": {"id": "refs/heads/f", "displayId": "f"},
                "toRef": {"id": "refs/heads/m", "displayId": FORGED},
            },
            1,
        ),
        (
            "bitbucket.models.PullRequestComment",
            {"id": 1, "text": FORGED, "author": {"name": "a", "displayName": FORGED}},
            1,
        ),
        ("bitbucket.models.Task", {"id": 1, "text": FORGED, "state": "OPEN"}, 1),
        ("jira.models.JiraComment", {"id": "1", "body": "b", "author": {"displayName": FORGED}}, 1),
        ("jira.models.Board", {"id": 1, "name": FORGED, "type": "scrum"}, 1),
        ("jira.models.Project", {"key": "P", "name": FORGED}, 1),
        ("jira.models.User", {"displayName": FORGED, "emailAddress": FORGED}, 1),
        ("jira.models.Issue", {"id": "1", "key": "X-1", "fields": {"summary": "s", "labels": [FORGED]}}, 2),
        ("confluence.models.Label", {"name": FORGED, "prefix": "global"}, 1),
    ],
)
def test_every_compact_row_field_stays_on_its_row(model: str, payload: dict[str, object], rows: int) -> None:
    rendered = _rows_of(model, payload)
    assert len(rendered) == rows, rendered


# ---------------------------------------------------------------------------
# Server bodies echoed by the Confluence view and diff commands
# ---------------------------------------------------------------------------

_WIKI = "https://wiki.example.com"
# A storage body the converter accepts: C1, bidi and line-separator characters get through it.
_HOSTILE_STORAGE = "<p>body \x9b31m a\u202eb c\u2028d</p>"


def _page_payload(storage: str, *, view: str | None = None) -> dict[str, object]:
    body: dict[str, object] = {"storage": {"value": storage, "representation": "storage"}}
    if view is not None:
        body["view"] = {"value": view, "representation": "view"}
    return {
        "id": "123",
        "type": "page",
        "status": "current",
        "title": "T",
        "space": {"key": "SP", "name": "Space"},
        "version": {"number": 2},
        "body": body,
    }


@pytest.mark.parametrize("command", ["view", "diff", "diff-xhtml", "diff-local"])
@respx.mock
def test_confluence_bodies_echoed_to_the_terminal_have_no_controls(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from atlassian_skills.cli.main import app
    from atlassian_skills.core.config import Config

    monkeypatch.setenv("ATLS_DEFAULT_CONFLUENCE_URL", _WIKI)
    monkeypatch.setenv("ATLS_DEFAULT_CONFLUENCE_TOKEN", "test-token")
    monkeypatch.setattr("atlassian_skills.cli.confluence.load_config", lambda: Config())
    route = respx.get(f"{_WIKI}/rest/api/content/123")
    if command == "view":
        route.mock(return_value=httpx.Response(200, json=_page_payload("<p>x</p>", view=f"<p>body {HOSTILE}</p>")))
        args = ["confluence", "page", "get", "123", "--body-repr", "view"]
    elif command == "diff":
        route.mock(
            side_effect=lambda request: httpx.Response(
                200,
                json=_page_payload("<p>old</p>" if request.url.params["version"] == "1" else f"<p>body {HOSTILE}</p>"),
            )
        )
        args = ["confluence", "page", "diff", "123", "--from", "1", "--to", "2"]
    elif command == "diff-xhtml":
        route.mock(return_value=httpx.Response(200, json=_page_payload(_HOSTILE_STORAGE)))
        local = tmp_path / "page.xhtml"
        local.write_text("<p>local</p>\n", encoding="utf-8")
        args = ["confluence", "page", "diff-xhtml", "123", str(local)]
    else:
        route.mock(return_value=httpx.Response(200, json=_page_payload(_HOSTILE_STORAGE)))
        local = tmp_path / "page.md"
        local.write_text("local\n", encoding="utf-8")
        args = ["confluence", "page", "diff-local", "123", str(local)]

    result = CliRunner().invoke(app, ["--format", "compact", *args])
    assert "body" in result.stdout, result.output
    _assert_no_escapes(result.stdout)


def test_directional_marks_are_shown_as_they_are() -> None:
    """Marks only nudge neutral characters in right-to-left text; embeddings and isolates stay escaped."""

    from atlassian_skills.core.attachment_io import escape_bidi_controls_for_display, safe_attachment_filename
    from atlassian_skills.core.errors import sanitize_display_text

    text = "\u05e9\u05dc\u05d5\u05dd\u200e (1)\u200f a\u061cb"
    assert sanitize_display_text(text) == text
    assert escape_bidi_controls_for_display(text) == text
    assert sanitize_display_text("a\u202bb\u2067c\u2028d", single_line=False) == r"a\u202bb\u2067c\u2028d"
    assert escape_bidi_controls_for_display("a\u202bb\u2067c") == r"a\u202bb\u2067c"
    # Filenames still lose every directional control, marks included.
    assert safe_attachment_filename("a\u200eb.png", "1") == "a_b.png"
