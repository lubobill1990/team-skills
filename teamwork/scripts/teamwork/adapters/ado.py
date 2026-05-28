"""Azure DevOps Work Items adapter via REST API.

Conventions:
  * Native state field is used for the high-level lifecycle (New/Active/
    Resolved/Closed/Removed), but the **fine-grained** normalized state is
    stored as a prefixed tag (state:in_progress, state:blocked, etc.). On
    read, the tag wins over the native field.
  * Native parent/child links are used (System.LinkTypes.Hierarchy-Forward
    / -Reverse). Blocked-by / blocks use Predecessor/Successor link types.
  * Priority maps to the native Microsoft.VSTS.Common.Priority numeric field
    AND a priority:* tag (so callers can query by tag uniformly).
  * Attachments use the ADO Attachments API: upload → get URL → add as a
    work-item relation of type AttachedFile.

Auth: bearer token from `az account get-access-token --resource <ADO id>`
via AzTokenProvider, refreshed on expiry.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import httpx

from ..auth import AzTokenProvider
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


# Map normalized State → native ADO State on write.
STATE_TO_ADO = {
    State.TODO: "New",
    State.IN_PROGRESS: "Active",
    State.BLOCKED: "Active",          # ADO has no Blocked; we lean on tag
    State.IN_REVIEW: "Active",
    State.DONE: "Closed",
    State.CANCELLED: "Removed",
}

# Priority → ADO numeric (1 = highest).
PRIORITY_TO_ADO = {
    Priority.CRITICAL: 1,
    Priority.HIGH: 2,
    Priority.MEDIUM: 3,
    Priority.LOW: 4,
}
ADO_TO_PRIORITY = {v: k for k, v in PRIORITY_TO_ADO.items()}

LINK_TYPE_TO_ADO = {
    LinkType.PARENT: "System.LinkTypes.Hierarchy-Reverse",
    LinkType.CHILD: "System.LinkTypes.Hierarchy-Forward",
    LinkType.BLOCKED_BY: "System.LinkTypes.Dependency-Reverse",
    LinkType.BLOCKS: "System.LinkTypes.Dependency-Forward",
}
ADO_TO_LINK_TYPE = {v: k for k, v in LINK_TYPE_TO_ADO.items()}


class AdoAdapter(Adapter):
    name = "ado"

    def __init__(self, config: dict[str, Any]) -> None:
        self._org = config.get("organization") or ""
        self._project = config.get("project") or ""
        if not self._org or not self._project:
            raise BackendError("ado.organization and ado.project are required")
        self._area = config.get("area_path") or self._project
        self._iter = config.get("iteration_path") or self._project
        self._wit = config.get("default_work_item_type") or "Task"
        self._ai_user = User(handle=config.get("ai_user") or "")
        self._tokens = AzTokenProvider()
        self._prefix = {
            "state": "state:",
            "priority": "priority:",
            "parent": "parent:",
            "blocks": "blocks:",
            "blocked_by": "blocked-by:",
            **(config.get("field_prefixes") or {}),
        }
        self._client = httpx.Client(
            base_url=f"https://dev.azure.com/{self._org}",
            headers={"Accept": "application/json"},
            timeout=30.0,
        )

    # ------------------------- HTTP -------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        content_type: str = "application/json",
        api_version: str = "7.1",
        **kwargs,
    ) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}))
        headers.update(self._tokens.auth_header())
        if "json" in kwargs or "content" in kwargs or method.upper() in ("POST", "PATCH", "PUT"):
            headers.setdefault("Content-Type", content_type)
        params = dict(kwargs.pop("params", {}) or {})
        params.setdefault("api-version", api_version)
        if self.dry_run and method.upper() not in ("GET", "HEAD"):
            return _DryRunResponse(method, path, kwargs)
        r = self._client.request(method, path, headers=headers, params=params, **kwargs)
        if r.status_code == 404:
            raise IssueNotFound(path)
        if r.status_code == 401:
            self._tokens.invalidate()
            raise BackendError(f"ADO auth rejected: {r.text}")
        if r.status_code >= 400:
            raise BackendError(f"ADO {method} {path} → {r.status_code}: {r.text}")
        return r

    # ------------------------- introspection -------------------------

    def capability(self) -> Capability:
        return Capability(
            backend=self.name,
            native_state=True,           # but augmented by state:* tags
            native_priority=True,
            native_parent_child=True,
            native_blocking_links=True,
            native_attachments=True,
            supports_dry_run=True,
            notes=(
                "Normalized state stored both as native State field and a "
                "state:* tag (tag wins on read). Parent/child uses Hierarchy "
                "link, blocks/blocked-by uses Dependency link."
            ),
        )

    def current_user(self) -> User:
        if self._ai_user.handle:
            return self._ai_user
        r = self._request(
            "GET",
            "/_apis/connectionData",
            params={"api-version": "7.1-preview.1"},
        )
        ident = r.json().get("authenticatedUser") or {}
        return User(
            handle=ident.get("properties", {}).get("Account", {}).get("$value")
            or ident.get("subjectDescriptor", "")
            or ident.get("id", ""),
            display_name=ident.get("providerDisplayName") or "",
        )

    # ------------------------- mapping helpers -------------------------

    def _from_ado(self, wi: dict) -> Issue:
        fields = wi.get("fields", {})
        tags_raw = fields.get("System.Tags") or ""
        all_tags = [t.strip() for t in tags_raw.split(";") if t.strip()]

        state_tag = _strip_prefix(all_tags, self._prefix["state"])
        try:
            state = State(state_tag) if state_tag else _native_state_to_normalized(fields.get("System.State"))
        except ValueError:
            state = _native_state_to_normalized(fields.get("System.State"))

        priority_tag = _strip_prefix(all_tags, self._prefix["priority"])
        priority: Priority | None = None
        if priority_tag:
            try:
                priority = Priority(priority_tag)
            except ValueError:
                priority = None
        if priority is None:
            native_p = fields.get("Microsoft.VSTS.Common.Priority")
            if native_p in ADO_TO_PRIORITY:
                priority = ADO_TO_PRIORITY[native_p]

        plain_tags = [
            t for t in all_tags
            if not any(t.startswith(p) for p in self._prefix.values())
        ]

        # Parse relations into links.
        links: list[Link] = []
        for rel in wi.get("relations") or []:
            rel_type = rel.get("rel")
            target_url = rel.get("url") or ""
            target_id = target_url.rsplit("/", 1)[-1]
            ltype = ADO_TO_LINK_TYPE.get(rel_type)
            if ltype and target_id.isdigit():
                links.append(Link(type=ltype, target_id=target_id))

        assignee = None
        a = fields.get("System.AssignedTo")
        if isinstance(a, dict):
            assignee = User(
                handle=a.get("uniqueName") or a.get("displayName") or "",
                display_name=a.get("displayName") or "",
            )

        author = None
        cb = fields.get("System.CreatedBy")
        if isinstance(cb, dict):
            author = User(
                handle=cb.get("uniqueName") or "",
                display_name=cb.get("displayName") or "",
            )

        attachments: list[AttachmentRef] = []
        for rel in wi.get("relations") or []:
            if rel.get("rel") == "AttachedFile":
                attrs = rel.get("attributes") or {}
                attachments.append(AttachmentRef(
                    id=(rel.get("url") or "").rsplit("/", 1)[-1],
                    filename=attrs.get("name") or "attachment",
                    url=rel.get("url") or "",
                    mime=attrs.get("resourceCreatedDate"),  # ADO doesn't expose mime
                    size=attrs.get("resourceSize"),
                ))

        return Issue(
            id=str(wi["id"]),
            title=fields.get("System.Title") or "",
            description=fields.get("System.Description") or "",
            state=state,
            priority=priority,
            tags=plain_tags,
            assignee=assignee,
            author=author,
            links=links,
            attachments=attachments,
            created_at=_parse_dt(fields.get("System.CreatedDate")),
            updated_at=_parse_dt(fields.get("System.ChangedDate")),
            extra={
                "work_item_type": fields.get("System.WorkItemType"),
                "url": wi.get("_links", {}).get("html", {}).get("href"),
            },
        )

    def _build_tags(
        self,
        tags: Iterable[str],
        state: State | None,
        priority: Priority | None,
    ) -> str:
        out = list(tags)
        if state is not None:
            out.append(f"{self._prefix['state']}{state.value}")
        if priority is not None:
            out.append(f"{self._prefix['priority']}{priority.value}")
        return "; ".join(out)

    @staticmethod
    def _patch(op: str, path: str, value: Any) -> dict:
        d = {"op": op, "path": path}
        if op != "remove":
            d["value"] = value
        return d

    # ------------------------- issue CRUD -------------------------

    def create_issue(self, payload: IssueCreate) -> Issue:
        ops: list[dict] = [
            self._patch("add", "/fields/System.Title", payload.title),
            self._patch("add", "/fields/System.Description", payload.description or ""),
            self._patch("add", "/fields/System.AreaPath", self._area),
            self._patch("add", "/fields/System.IterationPath", self._iter),
            self._patch("add", "/fields/System.State", STATE_TO_ADO.get(payload.state, "New")),
            self._patch("add", "/fields/System.Tags",
                        self._build_tags(payload.tags, payload.state, payload.priority)),
        ]
        if payload.priority is not None:
            ops.append(self._patch("add", "/fields/Microsoft.VSTS.Common.Priority",
                                   PRIORITY_TO_ADO[payload.priority]))
        if payload.assignee:
            ops.append(self._patch("add", "/fields/System.AssignedTo", payload.assignee.handle))

        wit = payload.extra.get("work_item_type") or self._wit
        r = self._request(
            "POST",
            f"/{self._project}/_apis/wit/workitems/${wit}",
            content_type="application/json-patch+json",
            json=ops,
        )
        if isinstance(r, _DryRunResponse):
            return _stub_issue(payload)
        issue = self._from_ado(r.json())

        # Upload attachments and add as relations.
        for upload in payload.attachments:
            self.attach(issue.id, upload)
        # Add links.
        for link in payload.links:
            self.add_link(issue.id, link)
        if payload.attachments or payload.links:
            return self.get_issue(issue.id)
        return issue

    def get_issue(self, issue_id: str) -> Issue:
        r = self._request(
            "GET",
            f"/{self._project}/_apis/wit/workitems/{issue_id}",
            params={"$expand": "relations"},
        )
        return self._from_ado(r.json())

    def update_issue(self, issue_id: str, payload: IssueUpdate) -> Issue:
        current = self.get_issue(issue_id)
        ops: list[dict] = []

        if payload.title is not None:
            ops.append(self._patch("replace", "/fields/System.Title", payload.title))
        if payload.description is not None:
            ops.append(self._patch("replace", "/fields/System.Description", payload.description))
        if payload.assignee is not None:
            ops.append(self._patch("replace", "/fields/System.AssignedTo", payload.assignee.handle))

        new_state = payload.state if payload.state is not None else current.state
        new_priority = payload.priority if payload.priority is not None else current.priority
        if payload.state is not None:
            ops.append(self._patch("replace", "/fields/System.State", STATE_TO_ADO.get(new_state, "New")))
        if payload.priority is not None:
            if new_priority is None:
                ops.append({"op": "remove", "path": "/fields/Microsoft.VSTS.Common.Priority"})
            else:
                ops.append(self._patch("replace", "/fields/Microsoft.VSTS.Common.Priority",
                                       PRIORITY_TO_ADO[new_priority]))

        plain = set(current.tags)
        if payload.tags is not None:
            plain = set(payload.tags)
        plain.update(payload.tags_add)
        plain.difference_update(payload.tags_remove)
        new_tags_str = self._build_tags(plain, new_state, new_priority)
        ops.append(self._patch("replace", "/fields/System.Tags", new_tags_str))

        if not ops:
            return current

        self._request(
            "PATCH",
            f"/{self._project}/_apis/wit/workitems/{issue_id}",
            content_type="application/json-patch+json",
            json=ops,
        )
        return self.get_issue(issue_id)

    def delete_issue(self, issue_id: str) -> None:
        self._request("DELETE", f"/{self._project}/_apis/wit/workitems/{issue_id}")

    def query_issues(self, query: Query) -> list[Issue]:
        # Build a WIQL query.
        clauses = [f"[System.TeamProject] = '{self._project}'"]
        for f in query.filters:
            if f.field == "state" and f.op == "eq":
                clauses.append(f"[System.Tags] CONTAINS '{self._prefix['state']}{f.value}'")
            elif f.field == "priority" and f.op == "eq":
                clauses.append(f"[Microsoft.VSTS.Common.Priority] = {PRIORITY_TO_ADO[Priority(f.value)]}")
            elif f.field == "assignee" and f.op == "eq":
                clauses.append(f"[System.AssignedTo] = '{f.value}'")
            elif f.field == "tag" and f.op in ("eq", "contains"):
                clauses.append(f"[System.Tags] CONTAINS '{f.value}'")
            elif f.field == "title" and f.op == "contains":
                v = str(f.value).replace("'", "''")
                clauses.append(f"[System.Title] CONTAINS '{v}'")
        wiql = "SELECT [System.Id] FROM WorkItems WHERE " + " AND ".join(clauses)
        r = self._request(
            "POST",
            f"/{self._project}/_apis/wit/wiql",
            json={"query": wiql},
        )
        ids = [str(item["id"]) for item in r.json().get("workItems") or []]
        if not ids:
            return []
        # Batch fetch.
        r = self._request(
            "GET",
            f"/{self._project}/_apis/wit/workitems",
            params={"ids": ",".join(ids), "$expand": "relations"},
        )
        items = [self._from_ado(wi) for wi in r.json().get("value") or []]
        # Client-side belt-and-suspenders filter for fields we couldn't push down.
        from .local_json import _match_filters
        items = [i for i in items if _match_filters(i, query.filters)]
        if query.sort:
            field = query.sort.lstrip("-")
            reverse = query.sort.startswith("-")
            items.sort(key=lambda i: getattr(i, field) or "", reverse=reverse)
        start = query.offset or 0
        end = (start + query.limit) if query.limit else None
        return items[start:end]

    # ------------------------- comments -------------------------

    def add_comment(self, issue_id: str, payload: CommentCreate) -> Comment:
        # ADO comments don't natively support attachments; we upload as
        # work-item attachments and inline them into the comment body.
        body = payload.body
        for upload in payload.attachments:
            ref = self.attach(issue_id, upload)
            body += f"\n\n![{ref.filename}]({ref.url})"
        r = self._request(
            "POST",
            f"/{self._project}/_apis/wit/workItems/{issue_id}/comments",
            api_version="7.1-preview.4",
            json={"text": body},
        )
        if isinstance(r, _DryRunResponse):
            return _stub_comment(issue_id, payload, self.current_user())
        return self._comment_from_ado(issue_id, r.json())

    def list_comments(self, issue_id: str) -> list[Comment]:
        r = self._request(
            "GET",
            f"/{self._project}/_apis/wit/workItems/{issue_id}/comments",
            api_version="7.1-preview.4",
        )
        return [self._comment_from_ado(issue_id, c) for c in r.json().get("comments") or []]

    def get_comment(self, issue_id: str, comment_id: str) -> Comment:
        r = self._request(
            "GET",
            f"/{self._project}/_apis/wit/workItems/{issue_id}/comments/{comment_id}",
            api_version="7.1-preview.4",
        )
        return self._comment_from_ado(issue_id, r.json())

    def delete_comment(self, issue_id: str, comment_id: str) -> None:
        self._request(
            "DELETE",
            f"/{self._project}/_apis/wit/workItems/{issue_id}/comments/{comment_id}",
            api_version="7.1-preview.4",
        )

    def _comment_from_ado(self, issue_id: str, c: dict) -> Comment:
        author = c.get("createdBy") or {}
        return Comment(
            id=str(c.get("id")),
            issue_id=issue_id,
            author=User(
                handle=author.get("uniqueName") or "",
                display_name=author.get("displayName") or "",
            ),
            body=c.get("text") or "",
            attachments=[],
            created_at=_parse_dt(c.get("createdDate")),
            updated_at=_parse_dt(c.get("modifiedDate")),
        )

    # ------------------------- attachments -------------------------

    def attach(
        self,
        issue_id: str,
        upload: AttachmentUpload,
        comment_id: str | None = None,
    ) -> AttachmentRef:
        # Upload bytes to the attachments store.
        data = upload.open_bytes()
        r = self._request(
            "POST",
            f"/{self._project}/_apis/wit/attachments",
            params={"fileName": upload.filename},
            content_type="application/octet-stream",
            content=data,
        )
        if isinstance(r, _DryRunResponse):
            return AttachmentRef(id="dry-run", filename=upload.filename, url="dry-run")
        info = r.json()
        att_url = info["url"]
        # Attach to the work item as a relation.
        self._request(
            "PATCH",
            f"/{self._project}/_apis/wit/workitems/{issue_id}",
            content_type="application/json-patch+json",
            json=[{
                "op": "add",
                "path": "/relations/-",
                "value": {
                    "rel": "AttachedFile",
                    "url": att_url,
                    "attributes": {"comment": "attached via task-cli"},
                },
            }],
        )
        return AttachmentRef(
            id=info.get("id") or att_url.rsplit("/", 1)[-1],
            filename=upload.filename,
            url=att_url,
            mime=upload.mime,
            size=len(data),
        )

    # ------------------------- links -------------------------

    def add_link(self, issue_id: str, link: Link) -> Issue:
        rel = LINK_TYPE_TO_ADO[link.type]
        target_url = f"https://dev.azure.com/{self._org}/_apis/wit/workItems/{link.target_id}"
        self._request(
            "PATCH",
            f"/{self._project}/_apis/wit/workitems/{issue_id}",
            content_type="application/json-patch+json",
            json=[{
                "op": "add",
                "path": "/relations/-",
                "value": {"rel": rel, "url": target_url},
            }],
        )
        return self.get_issue(issue_id)

    def remove_link(self, issue_id: str, link: Link) -> Issue:
        rel = LINK_TYPE_TO_ADO[link.type]
        # Need to find the relation index.
        r = self._request(
            "GET",
            f"/{self._project}/_apis/wit/workitems/{issue_id}",
            params={"$expand": "relations"},
        )
        relations = r.json().get("relations") or []
        idx = None
        for i, rl in enumerate(relations):
            if rl.get("rel") == rel and (rl.get("url") or "").endswith(f"/{link.target_id}"):
                idx = i
                break
        if idx is None:
            return self.get_issue(issue_id)
        self._request(
            "PATCH",
            f"/{self._project}/_apis/wit/workitems/{issue_id}",
            content_type="application/json-patch+json",
            json=[{"op": "remove", "path": f"/relations/{idx}"}],
        )
        return self.get_issue(issue_id)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _native_state_to_normalized(s: str | None) -> State:
    mapping = {
        "New": State.TODO,
        "Proposed": State.TODO,
        "To Do": State.TODO,
        "Active": State.IN_PROGRESS,
        "Committed": State.IN_PROGRESS,
        "Doing": State.IN_PROGRESS,
        "Resolved": State.IN_REVIEW,
        "In Review": State.IN_REVIEW,
        "Closed": State.DONE,
        "Done": State.DONE,
        "Removed": State.CANCELLED,
    }
    return mapping.get(s or "", State.TODO)


def _strip_prefix(tags: list[str], prefix: str) -> str | None:
    for t in tags:
        if t.startswith(prefix):
            return t[len(prefix):]
    return None


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class _DryRunResponse:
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


register("ado", AdoAdapter)
