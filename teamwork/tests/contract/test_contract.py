"""Contract tests — every adapter must satisfy these.

We deliberately exercise behavior that's portable across backends:
  * round-trip through state, priority, tags
  * comments
  * field-prefix simulation (when not native, the adapter still returns the
    normalized value)
  * link semantics (parent/child mirroring, blocks/blocked-by)
  * filter and projection
"""

from __future__ import annotations

import pytest

from teamwork.adapters import IssueNotFound, UnsupportedOperation
from teamwork.models import (
    AttachmentUpload,
    CommentCreate,
    Filter,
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
# Capabilities
# ---------------------------------------------------------------------------


def test_capability_includes_backend_name(adapter):
    cap = adapter.capability()
    assert cap.backend == adapter.name


def test_current_user_returns_user(adapter):
    u = adapter.current_user()
    assert u.handle  # non-empty


# ---------------------------------------------------------------------------
# CRUD round-trip
# ---------------------------------------------------------------------------


def test_create_then_get_round_trips_core_fields(adapter):
    created = adapter.create_issue(IssueCreate(
        title="Hello world",
        description="A test issue",
        state=State.IN_PROGRESS,
        priority=Priority.HIGH,
        tags=["bug", "ux"],
    ))
    assert created.id
    fetched = adapter.get_issue(created.id)
    assert fetched.title == "Hello world"
    assert fetched.description == "A test issue"
    assert fetched.state == State.IN_PROGRESS
    assert fetched.priority == Priority.HIGH
    assert set(fetched.tags) >= {"bug", "ux"}
    adapter.delete_issue(created.id)


def test_update_changes_state_and_tags(adapter):
    issue = adapter.create_issue(IssueCreate(title="t1", state=State.TODO, tags=["a"]))
    updated = adapter.update_issue(
        issue.id,
        IssueUpdate(state=State.DONE, tags_add=["b"], tags_remove=["a"]),
    )
    assert updated.state == State.DONE
    assert "b" in updated.tags
    assert "a" not in updated.tags
    adapter.delete_issue(issue.id)


def test_get_missing_raises(adapter):
    with pytest.raises(IssueNotFound):
        adapter.get_issue("99999999")


def test_delete_then_get_raises(adapter):
    issue = adapter.create_issue(IssueCreate(title="bye"))
    adapter.delete_issue(issue.id)
    # GitHub adapter "deletes" by closing — it'll still be fetchable but DONE.
    if adapter.name == "github":
        fetched = adapter.get_issue(issue.id)
        assert fetched.state == State.DONE
    else:
        with pytest.raises(IssueNotFound):
            adapter.get_issue(issue.id)


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------


def test_comment_lifecycle(adapter):
    issue = adapter.create_issue(IssueCreate(title="commented"))
    c = adapter.add_comment(issue.id, CommentCreate(body="first comment"))
    assert c.body == "first comment"
    assert c.author.handle
    listing = adapter.list_comments(issue.id)
    assert any(x.id == c.id for x in listing)
    adapter.delete_comment(issue.id, c.id)
    adapter.delete_issue(issue.id)


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


def test_attachment_or_unsupported(adapter, tmp_path):
    issue = adapter.create_issue(IssueCreate(title="with attachment"))
    file_path = tmp_path / "note.txt"
    file_path.write_text("hello attachment")
    upload = AttachmentUpload(filename="note.txt", path=file_path)
    cap = adapter.capability()
    if not cap.native_attachments:
        with pytest.raises(UnsupportedOperation):
            adapter.attach(issue.id, upload)
    else:
        ref = adapter.attach(issue.id, upload)
        assert ref.filename == "note.txt"
        assert ref.url
    adapter.delete_issue(issue.id)


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------


def test_parent_child_link_round_trip(adapter):
    parent = adapter.create_issue(IssueCreate(title="parent"))
    child = adapter.create_issue(IssueCreate(title="child"))
    adapter.add_link(child.id, Link(type=LinkType.PARENT, target_id=parent.id))
    fetched = adapter.get_issue(child.id)
    assert any(
        l.type == LinkType.PARENT and l.target_id == parent.id
        for l in fetched.links
    )
    adapter.remove_link(child.id, Link(type=LinkType.PARENT, target_id=parent.id))
    adapter.delete_issue(child.id)
    adapter.delete_issue(parent.id)


def test_blocks_link(adapter):
    a = adapter.create_issue(IssueCreate(title="A"))
    b = adapter.create_issue(IssueCreate(title="B"))
    adapter.add_link(a.id, Link(type=LinkType.BLOCKS, target_id=b.id))
    fetched = adapter.get_issue(a.id)
    assert any(
        l.type == LinkType.BLOCKS and l.target_id == b.id for l in fetched.links
    )
    adapter.delete_issue(a.id)
    adapter.delete_issue(b.id)


# ---------------------------------------------------------------------------
# Query & projection
# ---------------------------------------------------------------------------


def test_query_filters_by_state(adapter):
    a = adapter.create_issue(IssueCreate(title="todo-1", state=State.TODO))
    b = adapter.create_issue(IssueCreate(title="done-1", state=State.DONE))
    todo_results = adapter.query_issues(Query(filters=[
        Filter(field="state", op="eq", value="todo"),
    ]))
    todo_ids = {i.id for i in todo_results}
    assert a.id in todo_ids
    assert b.id not in todo_ids
    adapter.delete_issue(a.id)
    adapter.delete_issue(b.id)


def test_query_filter_by_tag(adapter):
    issue = adapter.create_issue(IssueCreate(title="tagged", tags=["ctest-tag"]))
    res = adapter.query_issues(Query(filters=[
        Filter(field="tag", op="contains", value="ctest-tag"),
    ]))
    assert any(i.id == issue.id for i in res)
    adapter.delete_issue(issue.id)
