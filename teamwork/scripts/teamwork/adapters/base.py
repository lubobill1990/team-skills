"""Adapter abstract base class.

Every backend implements this interface. The CLI and skill code talk only to
the ABC — adapters are interchangeable.

Method contract:
  * All methods raise IssueNotFound / CommentNotFound on missing IDs.
  * All methods raise BackendError for backend-side failures (network, auth,
    quota). The CLI translates these to a JSON error envelope.
  * Read methods return Issue/Comment models. Write methods return the new or
    updated model. Delete returns None on success.
  * Adapters never return None for "not found" — they raise.
  * `dry_run`: if True, mutations log what would happen but don't call the
    backend. Read methods ignore the flag.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Iterable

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
    Query,
    User,
)


class BackendError(Exception):
    """Backend-side failure (network, auth, quota, validation rejected)."""


class IssueNotFound(KeyError):
    pass


class CommentNotFound(KeyError):
    pass


class UnsupportedOperation(BackendError):
    """Adapter declined an op its capability flags don't cover."""


class Adapter(ABC):
    """Backend interface. Construct with the adapter-specific config dict
    parsed from config.yml plus a TokenProvider where applicable."""

    name: str          # short id, e.g. "local_json", "github", "ado"
    dry_run: bool = False

    # ------------------------- introspection -------------------------

    @abstractmethod
    def capability(self) -> Capability: ...

    @abstractmethod
    def current_user(self) -> User:
        """The 'AI' identity this adapter speaks as. Used as default
        author/assignee when callers don't specify one."""

    # ------------------------- issue CRUD -------------------------

    @abstractmethod
    def create_issue(self, payload: IssueCreate) -> Issue: ...

    @abstractmethod
    def get_issue(self, issue_id: str) -> Issue: ...

    @abstractmethod
    def update_issue(self, issue_id: str, payload: IssueUpdate) -> Issue: ...

    @abstractmethod
    def delete_issue(self, issue_id: str) -> None: ...

    @abstractmethod
    def query_issues(self, query: Query) -> list[Issue]:
        """Return issues matching `query`. Field projection is applied by the
        CLI layer after the adapter returns full Issues — adapters don't have
        to honor `query.fields` themselves (but may, for efficiency)."""

    # ------------------------- comments -------------------------

    @abstractmethod
    def add_comment(self, issue_id: str, payload: CommentCreate) -> Comment: ...

    @abstractmethod
    def list_comments(self, issue_id: str) -> list[Comment]: ...

    @abstractmethod
    def get_comment(self, issue_id: str, comment_id: str) -> Comment: ...

    @abstractmethod
    def delete_comment(self, issue_id: str, comment_id: str) -> None: ...

    # ------------------------- attachments -------------------------

    @abstractmethod
    def attach(
        self,
        issue_id: str,
        upload: AttachmentUpload,
        comment_id: str | None = None,
    ) -> AttachmentRef:
        """Upload an attachment and bind it to an issue (or one of its
        comments). Returns the persisted reference."""

    # ------------------------- links -------------------------

    @abstractmethod
    def add_link(self, issue_id: str, link: Link) -> Issue: ...

    @abstractmethod
    def remove_link(self, issue_id: str, link: Link) -> Issue: ...

    # ------------------------- bulk helpers (optional override) -------------------------

    def get_issues(self, ids: Iterable[str]) -> list[Issue]:
        """Default: per-id fetch. Adapters with batch APIs can override."""
        return [self.get_issue(i) for i in ids]
