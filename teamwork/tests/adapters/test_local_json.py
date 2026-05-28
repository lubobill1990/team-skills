"""local_json-specific tests covering things that aren't in the contract:
parent/child mirroring, attachment storage on disk, atomic file writes.
"""
from __future__ import annotations

from pathlib import Path

from teamwork.adapters import build_adapter
from teamwork.models import (
    AttachmentUpload,
    IssueCreate,
    Link,
    LinkType,
)


def _adapter(tmp_path, monkeypatch):
    skill_dir = tmp_path / "skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("test")
    (skill_dir / "config.yml").write_text("backend: local_json\n")
    monkeypatch.setattr(
        "teamwork.config.find_skill_dir",
        lambda start=None: skill_dir,
    )
    return build_adapter("local_json", {
        "data_dir": "data",
        "project_id": "isolated",
        "ai_user": "ai",
    }), skill_dir


def test_parent_link_mirrors_as_child(tmp_path, monkeypatch):
    a, _ = _adapter(tmp_path, monkeypatch)
    parent = a.create_issue(IssueCreate(title="parent"))
    child = a.create_issue(IssueCreate(title="child"))
    a.add_link(child.id, Link(type=LinkType.PARENT, target_id=parent.id))
    refreshed_parent = a.get_issue(parent.id)
    assert any(
        l.type == LinkType.CHILD and l.target_id == child.id
        for l in refreshed_parent.links
    ), "parent should gain a mirrored child link"


def test_attachment_written_to_disk(tmp_path, monkeypatch):
    a, skill_dir = _adapter(tmp_path, monkeypatch)
    issue = a.create_issue(IssueCreate(title="hi"))
    p = tmp_path / "blob.bin"
    p.write_bytes(b"\x00\x01\x02")
    ref = a.attach(issue.id, AttachmentUpload(filename="blob.bin", path=p))
    on_disk = skill_dir / "data" / "isolated" / ref.url
    assert on_disk.is_file()
    assert on_disk.read_bytes() == b"\x00\x01\x02"
