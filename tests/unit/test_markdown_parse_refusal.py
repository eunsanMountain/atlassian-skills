"""Markdown the converter refuses to parse is a validation refusal on every write path.

cfxmark refuses, with `ParseError`, a paragraph, heading or table cell whose count of
unescaped `]`, `*` and `_` would make its Markdown parser take time growing with the
square of the run. Every path that converts a caller's Markdown must turn that into an
ordinary refusal with a reason, never a raw exception that reaches the console
boundary.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from atlassian_skills.cli.main import app
from atlassian_skills.confluence.migration_preflight import build_managed_preflight
from atlassian_skills.confluence.push_md import push_md
from atlassian_skills.confluence.stateless_write import build_page_update_preflight
from atlassian_skills.core.errors import ValidationError
from atlassian_skills.jira import description_md, description_push
from tests.unit.managed_seam import pull_managed_suspending_the_write_policy
from tests.unit.test_jira_description_push import FakeIssue
from tests.unit.test_state_free_body_write import BodyClient
from tests.unit.test_stateless_page_write import FakeClient as StatelessClient
from tests.unit.test_stateless_page_write import _create

#: One paragraph of about 12,000 characters made only of link openers: over the limit.
HEAVY_RUN = "[a](" * 3000

runner = CliRunner()


def _assert_parse_refusal(error: ValidationError) -> None:
    assert error.context["reason"] == "markdown_parse_failed"
    assert error.hint


def _managed_file(tmp_path: Path, mode: str) -> tuple[BodyClient, Path]:
    client = BodyClient()
    path = tmp_path / "page.md"
    pull_managed_suspending_the_write_policy(client, "123", path, no_assets=True)
    text = path.read_text(encoding="utf-8")
    edited = text.replace("Base", HEAVY_RUN, 1) if mode == "replace" else text + "\n" + HEAVY_RUN + "\n"
    path.write_text(edited, encoding="utf-8")
    return client, path


@pytest.mark.parametrize("mode", ["replace", "append"])
def test_managed_preflight_refuses_a_run_too_heavy_to_parse(tmp_path: Path, mode: str) -> None:
    client, path = _managed_file(tmp_path, mode)

    with pytest.raises(ValidationError) as exc_info:
        build_managed_preflight(client, "123", path)

    _assert_parse_refusal(exc_info.value)


def test_managed_push_refuses_a_run_too_heavy_to_parse(tmp_path: Path) -> None:
    client, path = _managed_file(tmp_path, "replace")

    with pytest.raises(ValidationError) as exc_info:
        push_md(client, "123", path.read_text(encoding="utf-8"), managed_path=path)

    _assert_parse_refusal(exc_info.value)
    assert client.puts == 0


@pytest.mark.parametrize("command", ["push-md", "diff-local"])
def test_managed_cli_reports_the_refusal_as_a_json_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    client, path = _managed_file(tmp_path, "replace")
    monkeypatch.setattr("atlassian_skills.cli.confluence._make_client", lambda _ctx: client)
    argv = ["confluence", "page", command, "123"]
    argv += ["--md-file", str(path)] if command == "push-md" else [str(path)]

    result = runner.invoke(app, [*argv, "--format", "json"])

    assert result.exit_code == 7, result.output
    assert isinstance(result.exception, SystemExit)
    payload = json.loads(result.stdout)
    assert payload["error"]["context"]["reason"] == "markdown_parse_failed"
    assert client.puts == 0


def test_unmanaged_diff_local_reports_the_file_as_not_publishable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain file is compared, not published: the refusal becomes a loss, as for other conversion failures."""

    client = StatelessClient()
    path = tmp_path / "plain.md"
    path.write_text(HEAVY_RUN + "\n", encoding="utf-8")
    monkeypatch.setattr("atlassian_skills.cli.confluence._make_client", lambda _ctx: client)

    result = runner.invoke(app, ["confluence", "page", "diff-local", "123", str(path), "--format", "json"])

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    payload = json.loads(result.stdout)
    assert payload["identical"] is False
    assert payload["conversion"]["push_safe"] is False


def test_stateless_create_refuses_a_run_too_heavy_to_parse() -> None:
    client = StatelessClient()

    with pytest.raises(ValidationError) as exc_info:
        _create(client, HEAVY_RUN, dry_run=True)

    _assert_parse_refusal(exc_info.value)
    assert client.create_calls == []


def test_stateless_update_refuses_a_run_too_heavy_to_parse() -> None:
    client = StatelessClient()

    with pytest.raises(ValidationError) as exc_info:
        build_page_update_preflight(client, "123", HEAVY_RUN, body_format="md", if_version=7)

    _assert_parse_refusal(exc_info.value)
    assert client.update_calls == []


def test_jira_description_push_refuses_a_run_too_heavy_to_parse(tmp_path: Path) -> None:
    """Control: this path already refused with its own reason before the shared refusal existed."""

    issue = FakeIssue()
    path = tmp_path / "description.md"
    description_md.pull_md(issue, "DEMO600-1", output_path=path, site=issue.base_url)
    path.write_text(path.read_text(encoding="utf-8") + "\n" + HEAVY_RUN + "\n", encoding="utf-8")

    with pytest.raises(ValidationError) as exc_info:
        description_push.push_md(issue, "DEMO600-1", path)

    assert exc_info.value.context["reason"] == "candidate_conversion_failed"
    assert issue.puts == 0


@pytest.mark.parametrize("converter", ["md_to_confluence_storage_result", "md_to_jira_wiki_result"])
def test_direct_markdown_conversions_refuse_a_run_too_heavy_to_parse(converter: str) -> None:
    """Control: the body conversions behind comment and issue writes already refused cleanly."""

    from atlassian_skills.core.format import markdown

    convert: Any = getattr(markdown, converter)
    with pytest.raises(ValidationError):
        convert(HEAVY_RUN)
