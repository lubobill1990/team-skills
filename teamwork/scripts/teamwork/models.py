"""Normalized data model shared across all adapters.

The model is the lingua franca: every adapter accepts and returns these types.
Backends translate to/from native field names internally.

Design notes:
  * IDs are opaque strings. The skill must not parse them.
  * State and Priority are normalized vocabularies (see config.yml). Adapters
    map them onto native fields where possible, otherwise simulate via labels
    using the field-prefix convention.
  * Attachments are uploaded by the adapter; callers pass a local path or
    bytes plus a filename. Adapters return a uniform AttachmentRef on read.
  * Comments are first-class objects with their own id and author.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# Vocabularies
# ---------------------------------------------------------------------------


class State(str, Enum):
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    BLOCKED = "blocked"
    IN_REVIEW = "in_review"
    DONE = "done"
    CANCELLED = "cancelled"


class Priority(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class LinkType(str, Enum):
    PARENT = "parent"          # this issue's parent
    CHILD = "child"            # this issue's child (reverse of parent)
    BLOCKS = "blocks"          # this issue blocks the target
    BLOCKED_BY = "blocked_by"  # this issue is blocked by the target


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------


class User(BaseModel):
    """Opaque user reference. `handle` is whatever the backend uses (login,
    email, UPN). `display_name` is best-effort, may be empty."""
    model_config = ConfigDict(frozen=True)

    handle: str
    display_name: str = ""


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


class AttachmentUpload(BaseModel):
    """Payload supplied by the caller when attaching a file.

    Exactly one of `path` or `data` must be set."""

    filename: str
    mime: str | None = None
    path: Path | None = None
    data: bytes | None = None

    def open_bytes(self) -> bytes:
        if self.data is not None:
            return self.data
        if self.path is not None:
            return self.path.read_bytes()
        raise ValueError("AttachmentUpload requires either path or data")


class AttachmentRef(BaseModel):
    """Adapter-returned reference to a stored attachment."""

    id: str
    filename: str
    url: str               # resolvable URL or relative path (local-json)
    mime: str | None = None
    size: int | None = None


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------


class Comment(BaseModel):
    id: str
    issue_id: str
    author: User
    body: str
    attachments: list[AttachmentRef] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime | None = None


class CommentCreate(BaseModel):
    body: str
    author: User | None = None         # default → adapter's ai_user
    attachments: list[AttachmentUpload] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------


class Link(BaseModel):
    """A relationship from one issue to another."""
    model_config = ConfigDict(frozen=True)

    type: LinkType
    target_id: str


# ---------------------------------------------------------------------------
# Issues
# ---------------------------------------------------------------------------


class Issue(BaseModel):
    """The unified issue/work-item type returned by every adapter."""

    id: str
    title: str
    description: str = ""
    state: State = State.TODO
    priority: Priority | None = None
    tags: list[str] = Field(default_factory=list)   # excluding field-prefix tags
    assignee: User | None = None
    author: User | None = None
    links: list[Link] = Field(default_factory=list)
    attachments: list[AttachmentRef] = Field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # Backend-specific extras we don't model. e.g. ado work item type, github
    # node id. Opaque to the skill but preserved through round-trips.
    extra: dict[str, Any] = Field(default_factory=dict)


class IssueCreate(BaseModel):
    title: str
    description: str = ""
    state: State = State.TODO
    priority: Priority | None = None
    tags: list[str] = Field(default_factory=list)
    assignee: User | None = None
    author: User | None = None
    links: list[Link] = Field(default_factory=list)
    attachments: list[AttachmentUpload] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)


class IssueUpdate(BaseModel):
    """Partial update. Unset fields are left alone.

    `tags_add`/`tags_remove` are mutually preferred over `tags` (which would
    replace the whole list) — but we accept all three so callers can express
    either intent.
    """

    title: str | None = None
    description: str | None = None
    state: State | None = None
    priority: Priority | None = None
    tags: list[str] | None = None
    tags_add: list[str] = Field(default_factory=list)
    tags_remove: list[str] = Field(default_factory=list)
    assignee: User | None = None
    extra: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Query
# ---------------------------------------------------------------------------


FilterOp = Literal["eq", "ne", "in", "contains"]


class Filter(BaseModel):
    field: str             # one of: state, priority, assignee, author, tag, title
    op: FilterOp = "eq"
    value: Any


class Query(BaseModel):
    filters: list[Filter] = Field(default_factory=list)
    fields: list[str] | None = None    # projection; None = all fields
    sort: str | None = None            # e.g. "-updated_at"
    limit: int | None = None
    offset: int = 0


# ---------------------------------------------------------------------------
# Capabilities
# ---------------------------------------------------------------------------


class Capability(BaseModel):
    """What an adapter natively supports vs. simulates via tag/label prefixes.

    `simulated` means the adapter still accepts and returns the field, but it's
    encoded as a label/tag rather than stored natively. Callers don't need to
    care which mode is used — both round-trip correctly.
    """

    backend: str
    native_state: bool = False
    native_priority: bool = False
    native_parent_child: bool = False
    native_blocking_links: bool = False
    native_attachments: bool = True
    supports_dry_run: bool = True
    notes: str = ""
