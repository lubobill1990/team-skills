"""task-cli — backend-agnostic CLI for the teamwork skill.

All commands accept `--json-input` (read a JSON payload from stdin) for
fields that don't fit cleanly on the command line, and emit JSON to stdout
on success. Errors go to stderr as a JSON envelope `{"error": "..."}` with
a non-zero exit code.

Examples:
    task-cli capability
    task-cli create --title "Fix login" --state todo --tag bug
    task-cli get 42
    task-cli update 42 --set state=in_progress --add-tag wip
    task-cli query --filter state=todo --filter assignee=ai --fields id,title
    task-cli comment-add 42 --body "lgtm"
    task-cli attach 42 --path screenshot.png
    task-cli link 42 --type parent --target 40
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import click

from .adapters import (
    Adapter,
    BackendError,
    CommentNotFound,
    IssueNotFound,
    UnsupportedOperation,
    build_adapter,
)
from .config import load_config
from .models import (
    AttachmentUpload,
    CommentCreate,
    Filter,
    Issue,
    IssueCreate,
    IssueUpdate,
    Link,
    LinkType,
    Priority,
    Query,
    State,
    User,
)


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def _emit(data: Any, *, pretty: bool) -> None:
    if hasattr(data, "model_dump_json"):
        if pretty:
            click.echo(json.dumps(json.loads(data.model_dump_json()), indent=2))
        else:
            click.echo(data.model_dump_json())
        return
    if isinstance(data, list) and data and hasattr(data[0], "model_dump_json"):
        payload = [json.loads(d.model_dump_json()) for d in data]
        click.echo(json.dumps(payload, indent=2 if pretty else None))
        return
    click.echo(json.dumps(data, indent=2 if pretty else None, default=str))


def _project(issue: Issue, fields: list[str] | None) -> Any:
    if not fields:
        return issue
    raw = json.loads(issue.model_dump_json())
    return {f: raw.get(f) for f in fields}


def _die(msg: str, code: int = 1) -> None:
    sys.stderr.write(json.dumps({"error": msg}) + "\n")
    sys.exit(code)


# ---------------------------------------------------------------------------
# Adapter factory
# ---------------------------------------------------------------------------


def _adapter(ctx: click.Context) -> Adapter:
    return ctx.obj["adapter"]


# ---------------------------------------------------------------------------
# Click app
# ---------------------------------------------------------------------------


@click.group()
@click.option("--backend", default=None, help="Override config.yml's backend.")
@click.option("--dry-run", is_flag=True, help="Don't perform mutations.")
@click.option("--pretty", is_flag=True, help="Pretty-print JSON output.")
@click.pass_context
def main(ctx: click.Context, backend: str | None, dry_run: bool, pretty: bool) -> None:
    cfg = load_config()
    name = backend or cfg.backend
    backend_config = dict(cfg.backend_config)
    backend_config.setdefault("field_prefixes", cfg.field_prefixes)
    try:
        adapter = build_adapter(name, backend_config, dry_run=dry_run)
    except BackendError as e:
        _die(str(e))
    ctx.obj = {"adapter": adapter, "pretty": pretty, "config": cfg}


# ---------------------------------------------------------------------------
# Introspection
# ---------------------------------------------------------------------------


@main.command()
@click.pass_context
def capability(ctx: click.Context) -> None:
    """Print the active backend's capability flags."""
    a = _adapter(ctx)
    _emit(a.capability(), pretty=ctx.obj["pretty"])


@main.command(name="whoami")
@click.pass_context
def whoami(ctx: click.Context) -> None:
    """Print the AI identity used as default author/assignee."""
    a = _adapter(ctx)
    _emit(a.current_user(), pretty=ctx.obj["pretty"])


# ---------------------------------------------------------------------------
# Issue CRUD
# ---------------------------------------------------------------------------


def _parse_user(handle: str | None) -> User | None:
    return User(handle=handle) if handle else None


def _parse_links(specs: tuple[str, ...]) -> list[Link]:
    out = []
    for s in specs:
        if ":" not in s:
            raise click.BadParameter(f"link spec must be type:target, got {s!r}")
        t, target = s.split(":", 1)
        out.append(Link(type=LinkType(t), target_id=target))
    return out


@main.command()
@click.option("--title", required=True)
@click.option("--description", default="")
@click.option("--state", type=click.Choice([s.value for s in State]), default="todo")
@click.option("--priority", type=click.Choice([p.value for p in Priority]), default=None)
@click.option("--tag", "tags", multiple=True)
@click.option("--assignee", default=None)
@click.option("--author", default=None)
@click.option("--link", "links", multiple=True, help="type:target_id (e.g. parent:42)")
@click.option("--attach", "attaches", multiple=True, type=click.Path(exists=True),
              help="Local file paths to attach.")
@click.option("--json-input", is_flag=True,
              help="Read full IssueCreate JSON from stdin instead of flags.")
@click.pass_context
def create(ctx, title, description, state, priority, tags, assignee, author,
           links, attaches, json_input):
    """Create a new issue."""
    a = _adapter(ctx)
    if json_input:
        payload = IssueCreate.model_validate_json(sys.stdin.read())
    else:
        payload = IssueCreate(
            title=title,
            description=description,
            state=State(state),
            priority=Priority(priority) if priority else None,
            tags=list(tags),
            assignee=_parse_user(assignee),
            author=_parse_user(author),
            links=_parse_links(links),
            attachments=[
                AttachmentUpload(filename=Path(p).name, path=Path(p))
                for p in attaches
            ],
        )
    try:
        issue = a.create_issue(payload)
    except (BackendError, UnsupportedOperation) as e:
        _die(str(e))
    _emit(issue, pretty=ctx.obj["pretty"])


@main.command()
@click.argument("issue_id")
@click.option("--fields", default=None,
              help="Comma-separated field projection (id,title,state,...).")
@click.pass_context
def get(ctx, issue_id, fields):
    """Fetch a single issue."""
    a = _adapter(ctx)
    field_list = [f.strip() for f in fields.split(",")] if fields else None
    try:
        issue = a.get_issue(issue_id)
    except IssueNotFound:
        _die(f"issue {issue_id} not found", code=2)
    _emit(_project(issue, field_list), pretty=ctx.obj["pretty"])


@main.command()
@click.argument("issue_id")
@click.option("--set", "sets", multiple=True, help="field=value (e.g. state=done)")
@click.option("--add-tag", "add_tags", multiple=True)
@click.option("--remove-tag", "remove_tags", multiple=True)
@click.option("--description", default=None)
@click.option("--title", default=None)
@click.option("--assignee", default=None)
@click.option("--json-input", is_flag=True,
              help="Read full IssueUpdate JSON from stdin instead of flags.")
@click.pass_context
def update(ctx, issue_id, sets, add_tags, remove_tags, description, title,
           assignee, json_input):
    """Patch an issue's fields."""
    a = _adapter(ctx)
    if json_input:
        payload = IssueUpdate.model_validate_json(sys.stdin.read())
    else:
        kwargs: dict[str, Any] = {
            "title": title,
            "description": description,
            "tags_add": list(add_tags),
            "tags_remove": list(remove_tags),
        }
        if assignee is not None:
            kwargs["assignee"] = _parse_user(assignee)
        for s in sets:
            if "=" not in s:
                raise click.BadParameter(f"--set requires key=value, got {s!r}")
            k, v = s.split("=", 1)
            if k == "state":
                kwargs["state"] = State(v)
            elif k == "priority":
                kwargs["priority"] = Priority(v) if v else None
            elif k == "title":
                kwargs["title"] = v
            elif k == "description":
                kwargs["description"] = v
            else:
                raise click.BadParameter(f"unknown --set field: {k}")
        payload = IssueUpdate(**{k: v for k, v in kwargs.items() if v is not None or k.startswith("tags_")})
    try:
        issue = a.update_issue(issue_id, payload)
    except IssueNotFound:
        _die(f"issue {issue_id} not found", code=2)
    except (BackendError, UnsupportedOperation) as e:
        _die(str(e))
    _emit(issue, pretty=ctx.obj["pretty"])


@main.command()
@click.argument("issue_id")
@click.pass_context
def delete(ctx, issue_id):
    """Delete (or close, for backends that don't support delete) an issue."""
    a = _adapter(ctx)
    try:
        a.delete_issue(issue_id)
    except IssueNotFound:
        _die(f"issue {issue_id} not found", code=2)
    except (BackendError, UnsupportedOperation) as e:
        _die(str(e))
    _emit({"deleted": issue_id}, pretty=ctx.obj["pretty"])


@main.command()
@click.option("--filter", "filters", multiple=True,
              help="field=value or field:op:value (op: eq,ne,in,contains).")
@click.option("--fields", default=None, help="Comma-separated projection.")
@click.option("--sort", default=None, help='e.g. -updated_at')
@click.option("--limit", type=int, default=None)
@click.option("--offset", type=int, default=0)
@click.pass_context
def query(ctx, filters, fields, sort, limit, offset):
    """List issues matching filters."""
    a = _adapter(ctx)
    parsed: list[Filter] = []
    for f in filters:
        if ":" in f and f.count(":") >= 2:
            field, op, value = f.split(":", 2)
            parsed.append(Filter(field=field, op=op, value=value))
        elif "=" in f:
            field, value = f.split("=", 1)
            parsed.append(Filter(field=field, op="eq", value=value))
        else:
            raise click.BadParameter(f"bad --filter: {f!r}")
    field_list = [s.strip() for s in fields.split(",")] if fields else None
    q = Query(filters=parsed, fields=field_list, sort=sort, limit=limit, offset=offset)
    try:
        issues = a.query_issues(q)
    except (BackendError, UnsupportedOperation) as e:
        _die(str(e))
    projected = [_project(i, field_list) for i in issues]
    _emit(projected, pretty=ctx.obj["pretty"])


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------


@main.command(name="comment-add")
@click.argument("issue_id")
@click.option("--body", required=False)
@click.option("--body-file", type=click.Path(exists=True),
              help="Read body from file (handy for multi-line markdown).")
@click.option("--author", default=None)
@click.option("--attach", "attaches", multiple=True, type=click.Path(exists=True))
@click.pass_context
def comment_add(ctx, issue_id, body, body_file, author, attaches):
    """Add a comment to an issue."""
    a = _adapter(ctx)
    if body_file:
        body = Path(body_file).read_text(encoding="utf-8")
    if not body:
        _die("--body or --body-file is required")
    payload = CommentCreate(
        body=body,
        author=_parse_user(author),
        attachments=[AttachmentUpload(filename=Path(p).name, path=Path(p)) for p in attaches],
    )
    try:
        comment = a.add_comment(issue_id, payload)
    except IssueNotFound:
        _die(f"issue {issue_id} not found", code=2)
    except (BackendError, UnsupportedOperation) as e:
        _die(str(e))
    _emit(comment, pretty=ctx.obj["pretty"])


@main.command(name="comment-list")
@click.argument("issue_id")
@click.pass_context
def comment_list(ctx, issue_id):
    """List comments on an issue."""
    a = _adapter(ctx)
    try:
        comments = a.list_comments(issue_id)
    except IssueNotFound:
        _die(f"issue {issue_id} not found", code=2)
    _emit(comments, pretty=ctx.obj["pretty"])


@main.command(name="comment-delete")
@click.argument("issue_id")
@click.argument("comment_id")
@click.pass_context
def comment_delete(ctx, issue_id, comment_id):
    """Delete a comment."""
    a = _adapter(ctx)
    try:
        a.delete_comment(issue_id, comment_id)
    except (IssueNotFound, CommentNotFound):
        _die(f"comment {comment_id} on issue {issue_id} not found", code=2)
    _emit({"deleted": comment_id}, pretty=ctx.obj["pretty"])


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


@main.command()
@click.argument("issue_id")
@click.option("--path", required=True, type=click.Path(exists=True))
@click.option("--comment-id", default=None,
              help="Attach to a comment instead of the issue.")
@click.option("--filename", default=None, help="Override stored filename.")
@click.pass_context
def attach(ctx, issue_id, path, comment_id, filename):
    """Upload a file as an attachment."""
    a = _adapter(ctx)
    p = Path(path)
    upload = AttachmentUpload(filename=filename or p.name, path=p)
    try:
        ref = a.attach(issue_id, upload, comment_id=comment_id)
    except (IssueNotFound, CommentNotFound) as e:
        _die(str(e), code=2)
    except (BackendError, UnsupportedOperation) as e:
        _die(str(e))
    _emit(ref, pretty=ctx.obj["pretty"])


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------


@main.command()
@click.argument("issue_id")
@click.option("--type", "link_type",
              type=click.Choice([t.value for t in LinkType]), required=True)
@click.option("--target", "target_id", required=True)
@click.option("--remove", is_flag=True, help="Remove the link instead of adding.")
@click.pass_context
def link(ctx, issue_id, link_type, target_id, remove):
    """Add or remove a link between issues."""
    a = _adapter(ctx)
    l = Link(type=LinkType(link_type), target_id=target_id)
    try:
        if remove:
            issue = a.remove_link(issue_id, l)
        else:
            issue = a.add_link(issue_id, l)
    except IssueNotFound:
        _die(f"issue {issue_id} not found", code=2)
    except (BackendError, UnsupportedOperation) as e:
        _die(str(e))
    _emit(issue, pretty=ctx.obj["pretty"])


if __name__ == "__main__":
    main()
