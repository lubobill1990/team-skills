"""Local JSON adapter — reference implementation.

Storage layout:
  <skill>/data/<project>/
    issues.json            # list[Issue dicts]
    comments/<issue_id>.json   # list[Comment dicts]
    attachments/<uuid>.<ext>   # raw files

Serialization is pydantic's default JSON. Files are rewritten atomically
(write to .tmp, rename) so a crashed write doesn't corrupt state.
"""

from __future__ import annotations

import json
import mimetypes
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..models import (
    AttachmentRef,
    AttachmentUpload,
    Capability,
    Comment,
    CommentCreate,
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
from .base import (
    Adapter,
    BackendError,
    CommentNotFound,
    IssueNotFound,
)
from . import register


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _atomic_write(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


class LocalJsonAdapter(Adapter):
    name = "local_json"

    def __init__(self, config: dict[str, Any]) -> None:
        from ..config import find_skill_dir
        skill_dir = find_skill_dir()
        data_dir = config.get("data_dir") or "data"
        project = config.get("project_id") or "default"
        self._root: Path = skill_dir / data_dir / project
        self._issues_path = self._root / "issues.json"
        self._comments_dir = self._root / "comments"
        self._attachments_dir = self._root / "attachments"
        self._ai_user = User(handle=config.get("ai_user") or "ai")

    # ------------------------- introspection -------------------------

    def capability(self) -> Capability:
        return Capability(
            backend=self.name,
            native_state=True,
            native_priority=True,
            native_parent_child=True,
            native_blocking_links=True,
            native_attachments=True,
            supports_dry_run=True,
            notes="Reference implementation. Stores everything natively in JSON.",
        )

    def current_user(self) -> User:
        return self._ai_user

    # ------------------------- persistence -------------------------

    def _load_issues(self) -> list[dict]:
        if not self._issues_path.is_file():
            return []
        with self._issues_path.open("r", encoding="utf-8") as f:
            return json.load(f)

    def _save_issues(self, issues: list[dict]) -> None:
        if self.dry_run:
            return
        _atomic_write(self._issues_path, json.dumps(issues, indent=2, default=str))

    def _load_comments(self, issue_id: str) -> list[dict]:
        path = self._comments_dir / f"{issue_id}.json"
        if not path.is_file():
            return []
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)

    def _save_comments(self, issue_id: str, comments: list[dict]) -> None:
        if self.dry_run:
            return
        path = self._comments_dir / f"{issue_id}.json"
        _atomic_write(path, json.dumps(comments, indent=2, default=str))

    def _next_id(self, existing: list[dict]) -> str:
        # Numeric ascending — simple and sortable.
        used = {int(i["id"]) for i in existing if str(i.get("id", "")).isdigit()}
        n = 1
        while n in used:
            n += 1
        return str(n)

    # ------------------------- attachments -------------------------

    def _store_attachment(self, upload: AttachmentUpload) -> AttachmentRef:
        att_id = uuid.uuid4().hex
        suffix = Path(upload.filename).suffix
        rel = Path("attachments") / f"{att_id}{suffix}"
        dest = self._root / rel
        data = upload.open_bytes()
        if not self.dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        mime = upload.mime or mimetypes.guess_type(upload.filename)[0]
        return AttachmentRef(
            id=att_id,
            filename=upload.filename,
            url=str(rel).replace("\\", "/"),
            mime=mime,
            size=len(data),
        )

    # ------------------------- issue CRUD -------------------------

    def create_issue(self, payload: IssueCreate) -> Issue:
        issues = self._load_issues()
        new_id = self._next_id(issues)
        attachments = [self._store_attachment(a) for a in payload.attachments]
        issue = Issue(
            id=new_id,
            title=payload.title,
            description=payload.description,
            state=payload.state,
            priority=payload.priority,
            tags=list(payload.tags),
            assignee=payload.assignee or self._ai_user,
            author=payload.author or self._ai_user,
            links=list(payload.links),
            attachments=attachments,
            created_at=_now(),
            updated_at=_now(),
            extra=dict(payload.extra),
        )
        issues.append(json.loads(issue.model_dump_json()))
        self._save_issues(issues)
        # Mirror parent/child links: when caller adds a parent link, also add
        # the reverse "child" link on the parent.
        for link in payload.links:
            self._mirror_link(new_id, link, add=True)
        return issue

    def get_issue(self, issue_id: str) -> Issue:
        for raw in self._load_issues():
            if raw["id"] == issue_id:
                return Issue.model_validate(raw)
        raise IssueNotFound(issue_id)

    def update_issue(self, issue_id: str, payload: IssueUpdate) -> Issue:
        issues = self._load_issues()
        for i, raw in enumerate(issues):
            if raw["id"] != issue_id:
                continue
            issue = Issue.model_validate(raw)
            data = issue.model_dump()
            if payload.title is not None:
                data["title"] = payload.title
            if payload.description is not None:
                data["description"] = payload.description
            if payload.state is not None:
                data["state"] = payload.state
            if payload.priority is not None:
                data["priority"] = payload.priority
            if payload.assignee is not None:
                data["assignee"] = payload.assignee.model_dump()
            if payload.tags is not None:
                data["tags"] = list(payload.tags)
            if payload.tags_add or payload.tags_remove:
                tagset = set(data.get("tags") or [])
                tagset.update(payload.tags_add)
                tagset.difference_update(payload.tags_remove)
                data["tags"] = sorted(tagset)
            if payload.extra is not None:
                merged = dict(data.get("extra") or {})
                merged.update(payload.extra)
                data["extra"] = merged
            data["updated_at"] = _now()
            updated = Issue.model_validate(data)
            issues[i] = json.loads(updated.model_dump_json())
            self._save_issues(issues)
            return updated
        raise IssueNotFound(issue_id)

    def delete_issue(self, issue_id: str) -> None:
        issues = self._load_issues()
        new_issues = [i for i in issues if i["id"] != issue_id]
        if len(new_issues) == len(issues):
            raise IssueNotFound(issue_id)
        self._save_issues(new_issues)
        # Drop comments file too.
        cpath = self._comments_dir / f"{issue_id}.json"
        if cpath.is_file() and not self.dry_run:
            cpath.unlink()
        # Strip mirrored child links from any parents.
        for raw in new_issues:
            kept = [l for l in raw.get("links") or [] if l.get("target_id") != issue_id]
            raw["links"] = kept
        self._save_issues(new_issues)

    def query_issues(self, query: Query) -> list[Issue]:
        issues = [Issue.model_validate(r) for r in self._load_issues()]
        out = [i for i in issues if _match_filters(i, query.filters)]
        if query.sort:
            field = query.sort.lstrip("-")
            reverse = query.sort.startswith("-")
            out.sort(key=lambda i: getattr(i, field) or "", reverse=reverse)
        start = query.offset or 0
        end = (start + query.limit) if query.limit else None
        return out[start:end]

    # ------------------------- comments -------------------------

    def add_comment(self, issue_id: str, payload: CommentCreate) -> Comment:
        # Verify the issue exists.
        self.get_issue(issue_id)
        comments = self._load_comments(issue_id)
        attachments = [self._store_attachment(a) for a in payload.attachments]
        comment = Comment(
            id=uuid.uuid4().hex,
            issue_id=issue_id,
            author=payload.author or self._ai_user,
            body=payload.body,
            attachments=attachments,
            created_at=_now(),
        )
        comments.append(json.loads(comment.model_dump_json()))
        self._save_comments(issue_id, comments)
        return comment

    def list_comments(self, issue_id: str) -> list[Comment]:
        self.get_issue(issue_id)
        return [Comment.model_validate(c) for c in self._load_comments(issue_id)]

    def get_comment(self, issue_id: str, comment_id: str) -> Comment:
        for c in self._load_comments(issue_id):
            if c["id"] == comment_id:
                return Comment.model_validate(c)
        raise CommentNotFound(comment_id)

    def delete_comment(self, issue_id: str, comment_id: str) -> None:
        comments = self._load_comments(issue_id)
        new = [c for c in comments if c["id"] != comment_id]
        if len(new) == len(comments):
            raise CommentNotFound(comment_id)
        self._save_comments(issue_id, new)

    # ------------------------- attachments -------------------------

    def attach(
        self,
        issue_id: str,
        upload: AttachmentUpload,
        comment_id: str | None = None,
    ) -> AttachmentRef:
        ref = self._store_attachment(upload)
        if comment_id is None:
            issues = self._load_issues()
            for i, raw in enumerate(issues):
                if raw["id"] == issue_id:
                    raw.setdefault("attachments", []).append(json.loads(ref.model_dump_json()))
                    raw["updated_at"] = str(_now())
                    issues[i] = raw
                    self._save_issues(issues)
                    return ref
            raise IssueNotFound(issue_id)
        comments = self._load_comments(issue_id)
        for i, c in enumerate(comments):
            if c["id"] == comment_id:
                c.setdefault("attachments", []).append(json.loads(ref.model_dump_json()))
                c["updated_at"] = str(_now())
                comments[i] = c
                self._save_comments(issue_id, comments)
                return ref
        raise CommentNotFound(comment_id)

    # ------------------------- links -------------------------

    def add_link(self, issue_id: str, link: Link) -> Issue:
        issue = self.get_issue(issue_id)
        if link not in issue.links:
            new_links = [*issue.links, link]
            self._set_links(issue_id, new_links)
            self._mirror_link(issue_id, link, add=True)
        return self.get_issue(issue_id)

    def remove_link(self, issue_id: str, link: Link) -> Issue:
        issue = self.get_issue(issue_id)
        new_links = [l for l in issue.links if l != link]
        if len(new_links) != len(issue.links):
            self._set_links(issue_id, new_links)
            self._mirror_link(issue_id, link, add=False)
        return self.get_issue(issue_id)

    def _set_links(self, issue_id: str, links: list[Link]) -> None:
        issues = self._load_issues()
        for i, raw in enumerate(issues):
            if raw["id"] == issue_id:
                raw["links"] = [json.loads(l.model_dump_json()) for l in links]
                raw["updated_at"] = str(_now())
                issues[i] = raw
                self._save_issues(issues)
                return
        raise IssueNotFound(issue_id)

    _MIRROR = {
        LinkType.PARENT: LinkType.CHILD,
        LinkType.CHILD: LinkType.PARENT,
        LinkType.BLOCKS: LinkType.BLOCKED_BY,
        LinkType.BLOCKED_BY: LinkType.BLOCKS,
    }

    def _mirror_link(self, source_id: str, link: Link, *, add: bool) -> None:
        try:
            target = self.get_issue(link.target_id)
        except IssueNotFound:
            return  # caller may be linking to an external id; that's fine
        mirror = Link(type=self._MIRROR[link.type], target_id=source_id)
        new_links = list(target.links)
        if add:
            if mirror not in new_links:
                new_links.append(mirror)
        else:
            new_links = [l for l in new_links if l != mirror]
        self._set_links(link.target_id, new_links)


def _match_filters(issue: Issue, filters: list) -> bool:
    for f in filters:
        if not _match_one(issue, f):
            return False
    return True


def _match_one(issue: Issue, f) -> bool:
    field, op, value = f.field, f.op, f.value
    if field == "state":
        actual = issue.state.value if issue.state else None
    elif field == "priority":
        actual = issue.priority.value if issue.priority else None
    elif field == "assignee":
        actual = issue.assignee.handle if issue.assignee else None
    elif field == "author":
        actual = issue.author.handle if issue.author else None
    elif field == "tag":
        actual = list(issue.tags)
    elif field == "title":
        actual = issue.title
    else:
        actual = issue.extra.get(field)

    if op == "eq":
        return actual == value
    if op == "ne":
        return actual != value
    if op == "in":
        return actual in (value or [])
    if op == "contains":
        if isinstance(actual, list):
            return value in actual
        return value in (actual or "")
    return False


register("local_json", LocalJsonAdapter)
