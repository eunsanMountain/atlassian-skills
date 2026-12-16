"""Documents too large to convert in bounded time are refused before the converter runs.

Conversion time grows faster than the input in some shapes, so these limits are a
safety net: a document far beyond any real page fails at once with a reason and a
hint instead of holding the terminal for an hour. Every test replaces the converter
with one that fails the test if reached, so a guard placed after the conversion it
is meant to prevent cannot pass.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import cfxmark
import pytest

from atlassian_skills.confluence.migration_preflight import build_managed_preflight
from atlassian_skills.confluence.stateless_write import build_page_update_preflight
from atlassian_skills.core.errors import ValidationError
from atlassian_skills.core.format import markdown as markdown_format
from atlassian_skills.core.format.markdown import assert_conversion_input_size
from atlassian_skills.jira import description_md, description_push
from tests.unit.test_jira_description_push import FakeIssue
from tests.unit.test_migration_preflight import FakeClient as ManagedClient
from tests.unit.test_migration_preflight import _pull
from tests.unit.test_stateless_page_write import FakeClient as StatelessClient
from tests.unit.test_stateless_page_write import _create, _create_storage

_CONVERTERS = ("to_md_artifact", "to_cfx_artifact", "to_md", "to_cfx", "from_jira_wiki", "to_jira_wiki")

TOO_MANY_ELEMENTS = "<p>x</p>" * (markdown_format.MAX_STORAGE_ELEMENTS + 1)
TOO_MANY_LINES = "x\n\n" * (markdown_format.MAX_TEXT_LINES // 2 + 1)
TOO_MANY_BYTES = "x" * (markdown_format.MAX_CONVERSION_INPUT_BYTES + 1)


@pytest.fixture
def converter_forbidden(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    def forbid() -> None:
        def reached(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("the converter was reached with an oversize document")

        for name in _CONVERTERS:
            monkeypatch.setattr(cfxmark, name, reached)

    return forbid


def _assert_refused(error: ValidationError, kind: str) -> None:
    assert error.context["reason"] == "conversion_input_too_large"
    assert error.context["input"] == kind
    assert error.hint


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        (TOO_MANY_ELEMENTS, "storage"),
        (TOO_MANY_BYTES, "storage"),
        (TOO_MANY_LINES, "markdown"),
        (TOO_MANY_BYTES, "markdown"),
        (TOO_MANY_LINES, "jira_wiki"),
    ],
)
def test_the_limit_refuses_with_a_reason_and_hint(text: str, kind: Any) -> None:
    with pytest.raises(ValidationError) as exc_info:
        assert_conversion_input_size(text, kind=kind)

    _assert_refused(exc_info.value, kind)


def test_a_large_real_sized_page_is_under_every_limit() -> None:
    """Control: the shape of the largest real page measured (147 KB, 5,734 elements) passes."""

    page = '<p>text <a href="https://example.com/x">link</a> <strong>b</strong></p>' * 1500
    assert len(page.encode()) > 100_000
    assert_conversion_input_size(page, kind="storage")
    assert_conversion_input_size("A line of prose.\n\n" * 1300, kind="markdown")


def test_managed_pull_refuses_an_oversize_page(tmp_path: Path, converter_forbidden: Callable[[], None]) -> None:
    client = ManagedClient(TOO_MANY_ELEMENTS)
    path = tmp_path / "page.md"
    converter_forbidden()

    with pytest.raises(ValidationError) as exc_info:
        _pull(client, path)

    _assert_refused(exc_info.value, "storage")
    assert not path.exists()


def test_managed_push_refuses_an_oversize_edit(tmp_path: Path, converter_forbidden: Callable[[], None]) -> None:
    client = ManagedClient()
    path = tmp_path / "page.md"
    _pull(client, path)
    path.write_text(path.read_text(encoding="utf-8") + TOO_MANY_LINES, encoding="utf-8")
    converter_forbidden()

    with pytest.raises(ValidationError) as exc_info:
        build_managed_preflight(client, "123", path)

    _assert_refused(exc_info.value, "markdown")


def test_managed_push_refuses_a_page_pulled_before_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, converter_forbidden: Callable[[], None]
) -> None:
    """A file pulled under an older, larger limit is still checked at push."""

    client = ManagedClient("<p>alpha</p><p>bravo</p><p>charlie</p>")
    path = tmp_path / "page.md"
    _pull(client, path)
    path.write_text(path.read_text(encoding="utf-8").replace("bravo", "changed", 1), encoding="utf-8")
    monkeypatch.setattr(markdown_format, "MAX_STORAGE_ELEMENTS", 2)
    converter_forbidden()

    with pytest.raises(ValidationError) as exc_info:
        build_managed_preflight(client, "123", path)

    _assert_refused(exc_info.value, "storage")


def test_stateless_create_refuses_oversize_markdown(converter_forbidden: Callable[[], None]) -> None:
    client = StatelessClient()
    converter_forbidden()

    with pytest.raises(ValidationError) as exc_info:
        _create(client, TOO_MANY_LINES, dry_run=True)

    _assert_refused(exc_info.value, "markdown")
    assert client.create_calls == []


def test_stateless_create_refuses_oversize_storage(converter_forbidden: Callable[[], None]) -> None:
    client = StatelessClient()
    converter_forbidden()

    with pytest.raises(ValidationError) as exc_info:
        _create_storage(client, TOO_MANY_ELEMENTS)

    _assert_refused(exc_info.value, "storage")
    assert client.create_calls == []


@pytest.mark.parametrize(
    ("remote", "body", "kind"),
    [
        (TOO_MANY_ELEMENTS, "new\n", "storage"),
        ("<p>old</p>", TOO_MANY_LINES, "markdown"),
    ],
    ids=["remote-page", "local-markdown"],
)
def test_stateless_update_refuses_an_oversize_document(
    remote: str, body: str, kind: str, converter_forbidden: Callable[[], None]
) -> None:
    client = StatelessClient(remote)
    converter_forbidden()

    with pytest.raises(ValidationError) as exc_info:
        build_page_update_preflight(client, "123", body, body_format="md", if_version=7)

    _assert_refused(exc_info.value, kind)
    assert client.update_calls == []


def test_stateless_storage_update_of_a_large_page_does_not_convert_the_remote() -> None:
    """A storage body replaces the page without converting it, so the page's size is not a limit."""

    client = StatelessClient(TOO_MANY_ELEMENTS + "<p>tail</p>" * 3000)

    preflight = build_page_update_preflight(client, "123", "<p>new body here</p>", body_format="storage", if_version=7)

    assert preflight.candidate_storage == "<p>new body here</p>"
    assert preflight.would_update is True


def test_jira_description_md_pull_refuses_an_oversize_description(
    tmp_path: Path, converter_forbidden: Callable[[], None]
) -> None:
    issue = FakeIssue(TOO_MANY_LINES)
    path = tmp_path / "description.md"
    converter_forbidden()

    with pytest.raises(ValidationError) as exc_info:
        description_md.pull_md(issue, "DEMO600-1", output_path=path, site=issue.base_url)

    _assert_refused(exc_info.value, "jira_wiki")
    assert not path.exists()


def test_jira_description_md_push_refuses_an_oversize_file(
    tmp_path: Path, converter_forbidden: Callable[[], None]
) -> None:
    issue = FakeIssue()
    path = tmp_path / "description.md"
    description_md.pull_md(issue, "DEMO600-1", output_path=path, site=issue.base_url)
    path.write_text(path.read_text(encoding="utf-8") + TOO_MANY_LINES, encoding="utf-8")
    converter_forbidden()

    with pytest.raises(ValidationError) as exc_info:
        description_push.push_md(issue, "DEMO600-1", path)

    _assert_refused(exc_info.value, "markdown")
    assert issue.puts == 0


def test_managed_readback_recovery_refuses_an_oversize_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The lost-response proof converts the remote again; it is bounded like the publish."""

    from atlassian_skills.confluence.push_md import push_md
    from tests.unit.test_state_free_body_write import BodyClient, _checkout

    client = BodyClient(fault="readback_unavailable_after_apply")
    path = tmp_path / "page.md"
    _checkout(client, path)
    path.write_text(path.read_text(encoding="utf-8").replace("Base", "Changed", 1), encoding="utf-8")
    first = push_md(client, "123", path.read_text(encoding="utf-8"), managed_path=path)
    assert first["status"] == "readback_pending"
    monkeypatch.setattr(markdown_format, "MAX_STORAGE_ELEMENTS", 0)
    monkeypatch.setattr(
        cfxmark,
        "to_md_artifact",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("the converter was reached")),
    )

    with pytest.raises(ValidationError) as exc_info:
        push_md(client, "123", path.read_text(encoding="utf-8"), managed_path=path)

    _assert_refused(exc_info.value, "storage")
    assert client.puts == 1
