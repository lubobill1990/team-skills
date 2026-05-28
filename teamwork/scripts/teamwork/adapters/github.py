"""GitHub Issues adapter via REST API.

Conventions:
  * State, priority, parent, blocks, blocked_by are encoded as labels using
    the field-prefix convention (state:in_progress, priority:high,
    parent:42, blocks:43, blocked-by:44). Only one state:* / priority:*
    label may be present at a time — the adapter strips old prefixes on
    update.
  * Native open/closed is derived from state: done|cancelled → closed,
    everything else → open. Closing/reopening happens automatically when
    state changes.
  * Tags returned to callers exclude all field-prefix labels.
  * Attachments via API are not supported by GitHub. The adapter raises
    UnsupportedOperation; callers should embed image/file URLs in the body
    or comment markdown directly. Capability flag reflects this.

Auth: bearer token from `gh auth token` via GhTokenProvider.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

import httpx

from ..auth import GhTokenProvider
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
    UnsupportedOperation,
)
from . import register

API = "https://api.github.com"

CLOSED_STATES = {State.DONE, State.CANCELLED}


class GitHubAdapter(Adapter):
    name = "github"

    def __init__(self, config: dict[str, Any]) -> None:
        repo = config.get("repo") or ""
        if "/" not in repo:
            raise BackendError("github.repo must be 'owner/name'")
        self._owner, self._repo = repo.split("/", 1)
        self._ai_user = User(handle=config.get("ai_user") or "")
        self._tokens = GhTokenProvider()
        # Field prefixes are loaded from config at runtime via the CLI; we
        # accept overrides via config for testability.
        self._prefix = {
            "state": "state:",
            "priority": "priority:",
            "parent": "parent:",
            "blocks": "blocks:",
            "blocked_by": "blocked-by:",
            **(config.get("field_prefixes") or {}),
        }
        self._client = httpx.Client(
            base_url=API,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=30.0,
        )

    # ------------------------- HTTP -------------------------

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}))
        headers.update(self._tokens.auth_header())
        if self.dry_run and method.upper() not in ("GET", "HEAD"):
            return _DryRunResponse(method, path, kwargs)
        r = self._client.request(method, path, headers=headers, **kwargs)
        if r.status_code == 404:
            raise IssueNotFound(path)
        if r.status_code == 401:
            self._tokens.invalidate()
            raise BackendError(f"GitHub auth rejected: {r.text}")
        if r.status_code >= 400:
            raise BackendError(f"GitHub {method} {path} → {r.status_code}: {r.text}")
        return r

    # ------------------------- introspection -------------------------

    def capability(self) -> Capability:
        return Capability(
            backend=self.name,
            native_state=False,         # closed/open only; full state simulated
            native_priority=False,
            native_parent_child=False,
            native_blocking_links=False,
            native_attachments=False,
            supports_dry_run=True,
            notes=(
                "State/priority/parent/blocks all simulated via prefixed labels. "
                "open/closed mirrors state. Attachments not supported by GitHub "
                "REST API — embed URLs in markdown directly."
            ),
        )

    def current_user(self) -> User:
        if self._ai_user.handle:
            return self._ai_user
        r = self._request("GET", "/user")
        data = r.json()
        return User(handle=data["login"], display_name=data.get("name") or "")

    # ------------------------- mapping helpers -------------------------

    def _from_gh(self, raw: dict) -> Issue:
        labels: list[str] = [l["name"] for l in raw.get("labels") or []]
        state = self._extract_prefixed(labels, self._prefix["state"], State, default=None)
        if state is None:
            state = State.DONE if raw["state"] == "closed" else State.TODO
        priority_str = self._extract_prefixed_str(labels, self._prefix["priority"])
        priority = Priority(priority_str) if priority_str else None

        links: list[Link] = []
        for label in labels:
            if label.startswith(self._prefix["parent"]):
                links.append(Link(type=LinkType.PARENT, target_id=label[len(self._prefix["parent"]):]))
            elif label.startswith(self._prefix["blocks"]):
                links.append(Link(type=LinkType.BLOCKS, target_id=label[len(self._prefix["blocks"]):]))
            elif label.startswith(self._prefix["blocked_by"]):
                links.append(Link(type=LinkType.BLOCKED_BY, target_id=label[len(self._prefix["blocked_by"]):]))

        plain_tags = [
            l for l in labels
            if not any(l.startswith(p) for p in self._prefix.values())
        ]

        assignee = None
        if raw.get("assignee"):
            assignee = User(handle=raw["assignee"]["login"])
        author = None
        if raw.get("user"):
            author = User(handle=raw["user"]["login"])

        return Issue(
            id=str(raw["number"]),
            title=raw["title"],
            description=raw.get("body") or "",
            state=state,
            priority=priority,
            tags=plain_tags,
            assignee=assignee,
            author=author,
            links=links,
            attachments=[],
            created_at=_parse_dt(raw.get("created_at")),
            updated_at=_parse_dt(raw.get("updated_at")),
            extra={"node_id": raw.get("node_id"), "html_url": raw.get("html_url")},
        )

    @staticmethod
    def _extract_prefixed_str(labels: list[str], prefix: str) -> str | None:
        for l in labels:
            if l.startswith(prefix):
                return l[len(prefix):]
        return None

    @classmethod
    def _extract_prefixed(cls, labels, prefix, enum_cls, default):
        s = cls._extract_prefixed_str(labels, prefix)
        if s is None:
            return default
        try:
            return enum_cls(s)
        except ValueError:
            return default

    def _build_labels(
        self,
        *,
        tags: Iterable[str] = (),
        state: State | None = None,
        priority: Priority | None = None,
        links: Iterable[Link] = (),
    ) -> list[str]:
        out = list(tags)
        if state is not None:
            out.append(f"{self._prefix['state']}{state.value}")
        if priority is not None:
            out.append(f"{self._prefix['priority']}{priority.value}")
        for link in links:
            if link.type == LinkType.PARENT:
                out.append(f"{self._prefix['parent']}{link.target_id}")
            elif link.type == LinkType.BLOCKS:
                out.append(f"{self._prefix['blocks']}{link.target_id}")
            elif link.type == LinkType.BLOCKED_BY:
                out.append(f"{self._prefix['blocked_by']}{link.target_id}")
            # CHILD links are reverse-lookups; not stored on the source issue.
        return out

    # ------------------------- issue CRUD -------------------------

    def create_issue(self, payload: IssueCreate) -> Issue:
        if payload.attachments:
            raise UnsupportedOperation("GitHub adapter cannot upload attachments")
        labels = self._build_labels(
            tags=payload.tags,
            state=payload.state,
            priority=payload.priority,
            links=payload.links,
        )
        body = {
            "title": payload.title,
            "body": payload.description or "",
            "labels": labels,
        }
        if payload.assignee:
            body["assignees"] = [payload.assignee.handle]
        r = self._request("POST", f"/repos/{self._owner}/{self._repo}/issues", json=body)
        if isinstance(r, _DryRunResponse):
            return _stub_issue(payload)
        issue = self._from_gh(r.json())
        if issue.state in CLOSED_STATES:
            self._set_open_state(issue.id, "closed")
        return issue

    def get_issue(self, issue_id: str) -> Issue:
        r = self._request("GET", f"/repos/{self._owner}/{self._repo}/issues/{issue_id}")
        return self._from_gh(r.json())

    def update_issue(self, issue_id: str, payload: IssueUpdate) -> Issue:
        current = self.get_issue(issue_id)
        body: dict[str, Any] = {}
        if payload.title is not None:
            body["title"] = payload.title
        if payload.description is not None:
            body["body"] = payload.description
        if payload.assignee is not None:
            body["assignees"] = [payload.assignee.handle]

        # Compute new labels.
        old_labels_full = self._all_labels(current)
        plain = set(current.tags)
        if payload.tags is not None:
            plain = set(payload.tags)
        plain.update(payload.tags_add)
        plain.difference_update(payload.tags_remove)

        new_state = payload.state if payload.state is not None else current.state
        new_priority = payload.priority if payload.priority is not None else current.priority
        new_labels = self._build_labels(
            tags=plain,
            state=new_state,
            priority=new_priority,
            links=current.links,
        )
        if set(new_labels) != set(old_labels_full):
            body["labels"] = new_labels

        if body:
            self._request(
                "PATCH",
                f"/repos/{self._owner}/{self._repo}/issues/{issue_id}",
                json=body,
            )

        if payload.state is not None:
            target = "closed" if new_state in CLOSED_STATES else "open"
            self._set_open_state(issue_id, target)

        return self.get_issue(issue_id)

    def delete_issue(self, issue_id: str) -> None:
        # GitHub REST has no delete; closing is the practical equivalent.
        self._set_open_state(issue_id, "closed")

    def query_issues(self, query: Query) -> list[Issue]:
        # We use the list endpoint with state=all and filter client-side.
        # GitHub's search API is more powerful but rate-limited; for our
        # volumes this is fine.
        params: dict[str, Any] = {"state": "all", "per_page": 100}
        # Translate trivial filters to query params for efficiency.
        labels = []
        for f in query.filters:
            if f.field == "tag" and f.op in ("eq", "contains"):
                labels.append(f.value)
            elif f.field == "state" and f.op == "eq":
                labels.append(f"{self._prefix['state']}{f.value}")
            elif f.field == "priority" and f.op == "eq":
                labels.append(f"{self._prefix['priority']}{f.value}")
            elif f.field == "assignee" and f.op == "eq":
                params["assignee"] = f.value
        if labels:
            params["labels"] = ",".join(labels)
        r = self._request("GET", f"/repos/{self._owner}/{self._repo}/issues", params=params)
        issues = [self._from_gh(raw) for raw in r.json() if "pull_request" not in raw]
        # Apply remaining filters client-side as a safety net.
        from .local_json import _match_filters
        out = [i for i in issues if _match_filters(i, query.filters)]
        if query.sort:
            field = query.sort.lstrip("-")
            reverse = query.sort.startswith("-")
            out.sort(key=lambda i: getattr(i, field) or "", reverse=reverse)
        start = query.offset or 0
        end = (start + query.limit) if query.limit else None
        return out[start:end]

    def _all_labels(self, issue: Issue) -> list[str]:
        return self._build_labels(
            tags=issue.tags,
            state=issue.state,
            priority=issue.priority,
            links=issue.links,
        )

    def _set_open_state(self, issue_id: str, target: str) -> None:
        self._request(
            "PATCH",
            f"/repos/{self._owner}/{self._repo}/issues/{issue_id}",
            json={"state": target},
        )

    # ------------------------- comments -------------------------

    def add_comment(self, issue_id: str, payload: CommentCreate) -> Comment:
        if payload.attachments:
            raise UnsupportedOperation("GitHub adapter cannot upload attachments")
        r = self._request(
            "POST",
            f"/repos/{self._owner}/{self._repo}/issues/{issue_id}/comments",
            json={"body": payload.body},
        )
        if isinstance(r, _DryRunResponse):
            return _stub_comment(issue_id, payload, self.current_user())
        return self._comment_from_gh(issue_id, r.json())

    def list_comments(self, issue_id: str) -> list[Comment]:
        r = self._request(
            "GET",
            f"/repos/{self._owner}/{self._repo}/issues/{issue_id}/comments",
            params={"per_page": 100},
        )
        return [self._comment_from_gh(issue_id, c) for c in r.json()]

    def get_comment(self, issue_id: str, comment_id: str) -> Comment:
        r = self._request(
            "GET",
            f"/repos/{self._owner}/{self._repo}/issues/comments/{comment_id}",
        )
        return self._comment_from_gh(issue_id, r.json())

    def delete_comment(self, issue_id: str, comment_id: str) -> None:
        self._request(
            "DELETE",
            f"/repos/{self._owner}/{self._repo}/issues/comments/{comment_id}",
        )

    def _comment_from_gh(self, issue_id: str, raw: dict) -> Comment:
        return Comment(
            id=str(raw["id"]),
            issue_id=issue_id,
            author=User(handle=raw["user"]["login"]) if raw.get("user") else self._ai_user,
            body=raw.get("body") or "",
            attachments=[],
            created_at=_parse_dt(raw["created_at"]),
            updated_at=_parse_dt(raw.get("updated_at")),
        )

    # ------------------------- attachments -------------------------

    def attach(
        self,
        issue_id: str,
        upload: AttachmentUpload,
        comment_id: str | None = None,
    ) -> AttachmentRef:
        raise UnsupportedOperation(
            "GitHub REST API does not support file uploads. Embed image/file "
            "URLs directly in the issue or comment body markdown."
        )

    # ------------------------- links -------------------------

    def add_link(self, issue_id: str, link: Link) -> Issue:
        if link.type == LinkType.CHILD:
            # Mirror: store as PARENT on the target.
            return self._mirror_child_link(issue_id, link, add=True)
        current = self.get_issue(issue_id)
        if link in current.links:
            return current
        new_links = [*current.links, link]
        labels = self._build_labels(
            tags=current.tags, state=current.state,
            priority=current.priority, links=new_links,
        )
        self._request(
            "PATCH",
            f"/repos/{self._owner}/{self._repo}/issues/{issue_id}",
            json={"labels": labels},
        )
        return self.get_issue(issue_id)

    def remove_link(self, issue_id: str, link: Link) -> Issue:
        if link.type == LinkType.CHILD:
            return self._mirror_child_link(issue_id, link, add=False)
        current = self.get_issue(issue_id)
        new_links = [l for l in current.links if l != link]
        if len(new_links) == len(current.links):
            return current
        labels = self._build_labels(
            tags=current.tags, state=current.state,
            priority=current.priority, links=new_links,
        )
        self._request(
            "PATCH",
            f"/repos/{self._owner}/{self._repo}/issues/{issue_id}",
            json={"labels": labels},
        )
        return self.get_issue(issue_id)

    def _mirror_child_link(self, issue_id: str, link: Link, *, add: bool) -> Issue:
        # Storing "child" actually means adding "parent" on the target.
        parent_link = Link(type=LinkType.PARENT, target_id=issue_id)
        if add:
            self.add_link(link.target_id, parent_link)
        else:
            self.remove_link(link.target_id, parent_link)
        return self.get_issue(issue_id)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class _DryRunResponse:
    """Stand-in response for dry-run mutations."""

    def __init__(self, method: str, path: str, kwargs: dict) -> None:
        self.method = method
        self.path = path
        self.kwargs = kwargs

    def json(self) -> dict:
        return {}


def _stub_issue(payload: IssueCreate) -> Issue:
    return Issue(
        id="dry-run",
        title=payload.title,
        description=payload.description,
        state=payload.state,
        priority=payload.priority,
        tags=list(payload.tags),
        assignee=payload.assignee,
        author=payload.author,
        links=list(payload.links),
    )


def _stub_comment(issue_id: str, payload: CommentCreate, default_author: User) -> Comment:
    from datetime import timezone
    return Comment(
        id="dry-run",
        issue_id=issue_id,
        author=payload.author or default_author,
        body=payload.body,
        created_at=datetime.now(timezone.utc),
    )


register("github", GitHubAdapter)
