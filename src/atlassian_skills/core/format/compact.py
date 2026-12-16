from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from atlassian_skills.core.attachment_io import escape_bidi_controls_for_display
from atlassian_skills.core.errors import sanitize_display_text

if TYPE_CHECKING:
    from atlassian_skills.bitbucket.models import (
        Branch,
        BuildStatus,
        Commit,
        DiffStat,
        PullRequest,
        PullRequestActivity,
        PullRequestComment,
        Task,
    )
    from atlassian_skills.confluence.models import (
        Attachment,
        Comment,
        ConfluenceSearchResult,
        Label,
        Page,
        SpaceTreeResult,
    )
    from atlassian_skills.jira.models import (
        Board,
        Issue,
        IssueDates,
        JiraAttachment,
        JiraComment,
        JiraField,
        LinkType,
        Project,
        ProjectComponent,
        ProjectVersion,
        SearchResult,
        Sprint,
        Transition,
        User,
        WatcherList,
        WorklogList,
    )


def _format_issue_row(issue: dict[str, Any]) -> str:
    """Format a single Jira issue dict as a pipe-separated compact line.

    Expected keys (all optional, falls back to empty string):
        key, status, issuetype, priority, assignee, summary, updated
    """
    key = issue.get("key", "")
    status = issue.get("status", "")
    issuetype = issue.get("issuetype", issue.get("type", ""))
    priority = issue.get("priority", "")
    assignee = issue.get("assignee", "")
    summary = issue.get("summary", "")
    updated = issue.get("updated", "")
    return _row(key, status, issuetype, priority, assignee, summary, updated)


def _format_dev_info(data: dict[str, Any]) -> str:
    """Format dev-info response as compact summary (repos, commits, PRs, branches)."""
    detail = data.get("detail", [])
    parts: list[str] = []
    for d in detail:
        for repo in d.get("repositories", []):
            name = repo.get("name", "")
            commits = len(repo.get("commits", []))
            prs = len(repo.get("pullRequests", []))
            branches = len(repo.get("branches", []))
            parts.append(f"{_one_line(name)}: {commits} commits, {prs} PRs, {branches} branches")
    lines = parts or ["(no dev info)"]
    failures = data.get("failures")
    if isinstance(failures, list) and failures:
        failed = [
            _one_line(f"{f.get('applicationType')}/{f.get('dataType')} ({f.get('http_status') or 'error'})")
            for f in failures
            if isinstance(f, dict)
        ]
        lines.append(f"failed: {', '.join(failed)}")
    return "\n".join(lines)


def _format_write_result(result: Any) -> str:
    """Format a WriteResult as 'key | action [| summary]'."""
    parts = [result.key, result.action]
    if result.summary:
        parts.append(result.summary)
    return _row(*parts)


def _format_jira_issue(issue: Issue) -> str:
    """Format a Jira Issue pydantic model as compact text."""
    status_name = issue.status.name if issue.status else ""
    issue_type = issue.issue_type.name if issue.issue_type else ""
    priority = issue.priority.name if issue.priority else ""
    assignee = issue.assignee.display_name if issue.assignee else ""
    project = issue.project.key if issue.project else ""
    labels = ",".join(issue.labels) if issue.labels else ""
    components = ",".join(c.name for c in issue.components) if issue.components else ""
    parts = [_row(issue.key, status_name, issue_type, priority, assignee, issue.summary)]
    if project:
        parts.append(f"project:{_one_line(project)}")
    if labels:
        parts.append(f"labels:{_one_line(labels)}")
    if components:
        parts.append(f"components:{_one_line(components)}")
    return "\n".join(parts)


def _format_jira_search_result(result: SearchResult) -> str:
    """Format a Jira SearchResult pydantic model as compact text."""
    header = f"total:{result.total} start:{result.start_at} max:{result.max_results}"
    rows = [_format_jira_issue(issue) for issue in result.issues]
    return header + "\n" + "\n---\n".join(rows)


def _format_confluence_page(page: Page) -> str:
    """Format a Confluence Page pydantic model as compact text (metadata only, no body)."""
    space_key = page.space.key if page.space else ""
    version = page.version if isinstance(page.version, int) else (page.version.number if page.version else "")
    parts = [_row(page.id, page.title, page.type, f"space:{space_key}", f"v{version}")]
    if page.url:
        parts.append(f"url:{_one_line(page.url)}")
    return "\n".join(parts)


def _format_confluence_search_result(result: ConfluenceSearchResult) -> str:
    """Format a Confluence ConfluenceSearchResult pydantic model as compact text."""
    header = f"total:{result.total} start:{result.start} limit:{result.limit}"
    rows = [_format_confluence_page(page) for page in result.results]
    return header + "\n" + "\n---\n".join(rows)


def _format_transition(transition: Transition) -> str:
    """Format a Jira Transition as a compact one-liner."""
    to_status = transition.to_status.name if transition.to_status else ""
    line = _row(transition.id, transition.name, to_status)
    required = []
    for field_id, field in transition.fields.items():
        if not field.required:
            continue
        values = ",".join(_one_line(v.name if v.name is not None else v.id) for v in field.allowed_values)
        required.append(f"{_one_line(field_id)}={values}" if values else _one_line(field_id))
    return f"{line} | required: {'; '.join(required)}" if required else line


def _format_watcher_list(watchers: WatcherList) -> str:
    """Format a Jira WatcherList as a compact one-liner."""
    key = watchers.issue_key or ""
    return f"{_one_line(key)}: {watchers.watcher_count} watchers"


def _format_worklog_list(worklogs: WorklogList) -> str:
    """Format a Jira WorklogList as compact lines (one per worklog)."""
    total = worklogs.total if worklogs.total is not None else len(worklogs.worklogs)
    lines = [f"{total} worklogs"]
    for w in worklogs.worklogs:
        author = w.author.display_name if w.author else ""
        started = w.started or w.created or ""
        time_spent = w.time_spent or ""
        lines.append(f"  {_row(author, started, time_spent)}")
    return "\n".join(lines)


def _format_board(board: Board) -> str:
    """Format a Jira Board as a compact one-liner."""
    return _row(board.id, board.name, board.type)


def _format_sprint(sprint: Sprint) -> str:
    """Format a Jira Sprint as a compact one-liner."""
    state = sprint.state or ""
    start = sprint.start_date or ""
    end = sprint.end_date or ""
    return _row(sprint.id, sprint.name, state, start, end)


def _format_jira_attachment(att: JiraAttachment) -> str:
    """Format a Jira Attachment as a compact one-liner."""
    author = att.author.display_name if att.author else ""
    created = att.created or ""
    size = att.size or 0
    mime = att.mime_type or ""
    return _row(att.id, escape_bidi_controls_for_display(att.filename), mime, size, author, created)


def _format_jira_comment(comment: JiraComment) -> str:
    """Format a Jira Comment as compact text."""
    author = comment.author.display_name if comment.author else ""
    created = comment.created or ""
    body_preview = (comment.body or "")[:80]
    return _row(comment.id, author, created, body_preview)


def _format_confluence_label(label: Label) -> str:
    """Format a Confluence Label as a compact one-liner."""
    return f"{_one_line(label.name)} ({_one_line(label.prefix)})"


def _format_confluence_comment(comment: Comment) -> str:
    """Format a Confluence Comment as compact text."""
    author = comment.version.by.display_name if comment.version and comment.version.by else ""
    when = comment.version.when or "" if comment.version else ""
    body_preview = (comment.body_view or "")[:80]
    line = _row(comment.id, author, when, body_preview)
    if comment.location != "inline":
        return line
    inline = "inline"
    if comment.resolution:
        inline += f" {_one_line(comment.resolution)}"
    if comment.inline_selection:
        inline += f' "{_one_line(comment.inline_selection[:60])}"'
    return f"{line} | {inline}"


def _format_confluence_attachment(attachment: Attachment) -> str:
    """Format a Confluence Attachment as a compact one-liner."""
    media = attachment.media_type or ""
    size = attachment.file_size or 0
    return _row(attachment.id, escape_bidi_controls_for_display(attachment.title), media, f"{size}B")


def _format_project(project: Project) -> str:
    return _row(project.key, project.name, project.project_type_key or "")


def _format_user(user: User) -> str:
    return _row(user.key or "", user.display_name, user.email or "")


def _format_link_type(lt: LinkType) -> str:
    return _row(lt.id, lt.name, lt.inward or "", lt.outward or "")


def _format_jira_field(field: JiraField) -> str:
    custom = "custom" if field.custom else "system"
    schema_type = field.field_schema.type if field.field_schema else ""
    return _row(field.id, field.name, custom, schema_type)


def _format_project_version(v: ProjectVersion) -> str:
    released = "released" if v.released else "unreleased"
    return _row(v.id, v.name, released, v.release_date or "")


def _format_project_component(c: ProjectComponent) -> str:
    lead = c.lead.display_name if c.lead else ""
    return _row(c.id, c.name, lead)


def _format_issue_dates(dates: IssueDates) -> str:
    return _row(
        dates.key,
        f"created:{dates.created or ''}",
        f"updated:{dates.updated or ''}",
        f"due:{dates.due_date or ''}",
        f"resolved:{dates.resolution_date or ''}",
    )


def _format_space_tree_result(result: SpaceTreeResult) -> str:
    lines = [f"space:{_one_line(result.space_key)} total:{result.total_pages}"]
    for node in result.pages:
        indent = "  " * node.depth
        lines.append(f"{indent}{_row(node.id, node.title)}")
    return "\n".join(lines)


def _format_pull_request(pr: PullRequest) -> str:
    author = pr.author.user.display_name if pr.author else ""
    from_ref = pr.from_ref.display_id if pr.from_ref else ""
    to_ref = pr.to_ref.display_id if pr.to_ref else ""
    approved = sum(1 for r in pr.reviewers if r.status == "APPROVED")
    needs_work = sum(1 for r in pr.reviewers if r.status == "NEEDS_WORK")
    total = len(pr.reviewers)
    review_summary = f"{approved}A/{needs_work}NW/{total}R" if total else ""
    return _row(pr.id, pr.title, pr.state, author, f"{_one_line(from_ref)} -> {_one_line(to_ref)}", review_summary)


def _format_pr_comment(comment: PullRequestComment) -> str:
    author = comment.author.display_name if comment.author else ""
    state = comment.state or comment.severity or ""
    anchor_info = ""
    if comment.anchor and comment.anchor.path:
        line = f":{comment.anchor.line}" if comment.anchor.line else ""
        anchor_info = f"{comment.anchor.path}{line}"
    text_preview = (comment.text or "")[:80]
    return _row(comment.id, author, state, anchor_info, text_preview)


def _format_pr_activity(activity: PullRequestActivity) -> str:
    user = activity.user.display_name if activity.user else ""
    return _row(activity.action, user)


def _format_branch(branch: Branch) -> str:
    commit_short = (branch.latest_commit or branch.latest_changeset or "")[:7]
    default_marker = " (default)" if branch.is_default else ""
    return _row(branch.display_id, f"{_one_line(commit_short)}{default_marker}")


def _format_commit(commit: Commit) -> str:
    author = commit.author.display_name if commit.author else ""
    first_line = (commit.message or "").split("\n", 1)[0][:80]
    return _row(commit.display_id, author, first_line)


def _format_task(task: Task) -> str:
    text_preview = (task.text or "")[:80]
    return _row(task.id, task.state, text_preview)


def _format_build_status(status: BuildStatus) -> str:
    return _row(status.state, status.key, status.name or "", status.url or "")


def _format_diffstat(stat: DiffStat) -> str:
    return _row(stat.type or "MODIFY", stat.path.to_string)


def format_compact(data: Any) -> str:
    """Return a compact, pipe-separated string representation of server data.

    Every field comes from the server, so the result passes through
    :func:`sanitize_display_text` (rows stay newline-separated, but no control
    sequence survives). Single-line fields are flattened before joining, so a
    summary or title with an embedded newline cannot forge an extra row.
    """
    return sanitize_display_text(_format_compact(data), single_line=False)


def _one_line(value: Any) -> str:
    return sanitize_display_text(str(value)) if value is not None else ""


def _row(*fields: Any) -> str:
    """Join server-supplied fields into one row; none of them can start another."""
    return " | ".join(_one_line(field) for field in fields)


def _format_compact(data: Any) -> str:
    """Return a compact, pipe-separated string representation.

    Handles pydantic models (Issue, SearchResult, Page, ConfluenceSearchResult,
    Transition, WatcherList, WorklogList), lists of dicts, single dicts, strings,
    and arbitrary objects.
    """
    # Import here to avoid circular imports at module load time
    from atlassian_skills.bitbucket.models import (
        Branch,
        BuildStatus,
        Commit,
        DiffStat,
        PullRequest,
        PullRequestActivity,
        PullRequestComment,
        Task,
    )
    from atlassian_skills.confluence.models import (
        Attachment,
        Comment,
        ConfluenceSearchResult,
        Label,
        Page,
        SpaceTreeResult,
    )
    from atlassian_skills.core.models import WriteResult
    from atlassian_skills.jira.models import (
        Board,
        Issue,
        IssueDates,
        JiraAttachment,
        JiraComment,
        JiraField,
        LinkType,
        Project,
        ProjectComponent,
        ProjectVersion,
        SearchResult,
        Sprint,
        Transition,
        User,
        WatcherList,
        WorklogList,
    )

    if isinstance(data, WriteResult):
        return _format_write_result(data)
    if isinstance(data, PullRequest):
        return _format_pull_request(data)
    if isinstance(data, PullRequestComment):
        return _format_pr_comment(data)
    if isinstance(data, PullRequestActivity):
        return _format_pr_activity(data)
    if isinstance(data, Branch):
        return _format_branch(data)
    if isinstance(data, Commit):
        return _format_commit(data)
    if isinstance(data, Task):
        return _format_task(data)
    if isinstance(data, BuildStatus):
        return _format_build_status(data)
    if isinstance(data, DiffStat):
        return _format_diffstat(data)
    if isinstance(data, Issue):
        return _format_jira_issue(data)
    if isinstance(data, SearchResult):
        return _format_jira_search_result(data)
    if isinstance(data, Page):
        return _format_confluence_page(data)
    if isinstance(data, ConfluenceSearchResult):
        return _format_confluence_search_result(data)
    if isinstance(data, Transition):
        return _format_transition(data)
    if isinstance(data, WatcherList):
        return _format_watcher_list(data)
    if isinstance(data, WorklogList):
        return _format_worklog_list(data)
    if isinstance(data, Board):
        return _format_board(data)
    if isinstance(data, Sprint):
        return _format_sprint(data)
    if isinstance(data, JiraAttachment):
        return _format_jira_attachment(data)
    if isinstance(data, JiraComment):
        return _format_jira_comment(data)
    if isinstance(data, Label):
        return _format_confluence_label(data)
    if isinstance(data, Comment):
        return _format_confluence_comment(data)
    if isinstance(data, Attachment):
        return _format_confluence_attachment(data)
    if isinstance(data, Project):
        return _format_project(data)
    if isinstance(data, User):
        return _format_user(data)
    if isinstance(data, LinkType):
        return _format_link_type(data)
    if isinstance(data, JiraField):
        return _format_jira_field(data)
    if isinstance(data, ProjectVersion):
        return _format_project_version(data)
    if isinstance(data, ProjectComponent):
        return _format_project_component(data)
    if isinstance(data, IssueDates):
        return _format_issue_dates(data)
    if isinstance(data, SpaceTreeResult):
        return _format_space_tree_result(data)
    if isinstance(data, list):
        return "\n".join(_format_compact(item) for item in data)
    if isinstance(data, dict):
        # 1. dev-info-like dict (detail is always a list in dev-info responses)
        if "detail" in data and isinstance(data.get("detail"), list):
            return _format_dev_info(data)
        # 2. issue-like dict
        if "key" in data:
            return _format_issue_row(data)
        # 3. unknown dict → JSON fallback (better than empty pipes)
        return json.dumps(data, ensure_ascii=False, default=str)
    return str(data)
