"""Shared fixtures. Parametrize contract tests over every available adapter.

Real backends are gated on env vars:
  TEAMWORK_TEST_GITHUB_REPO=owner/repo   → run GitHub contract tests
  TEAMWORK_TEST_ADO_ORG=...               → run ADO contract tests
  TEAMWORK_TEST_ADO_PROJECT=...

local_json is always tested — it's the reference implementation.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Iterator

import pytest


def _adapter_specs():
    specs = [("local_json", {"data_dir": None, "project_id": "contract-test"})]
    gh_repo = os.environ.get("TEAMWORK_TEST_GITHUB_REPO")
    if gh_repo:
        specs.append(("github", {"repo": gh_repo, "ai_user": "ai-bot"}))
    ado_org = os.environ.get("TEAMWORK_TEST_ADO_ORG")
    ado_project = os.environ.get("TEAMWORK_TEST_ADO_PROJECT")
    if ado_org and ado_project:
        specs.append(("ado", {
            "organization": ado_org,
            "project": ado_project,
            "default_work_item_type": "Task",
            "ai_user": "ai-bot",
        }))
    return specs


@pytest.fixture(params=_adapter_specs(), ids=lambda s: s[0])
def adapter(request, tmp_path, monkeypatch):
    """Build the adapter under test. For local_json, redirect data into tmp_path."""
    name, config = request.param
    config = dict(config)

    if name == "local_json":
        # Point the skill_dir locator at tmp_path so we don't touch real data/.
        skill_dir = tmp_path / "skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text("test")
        (skill_dir / "config.yml").write_text("backend: local_json\nlocal_json:\n  data_dir: data\n")
        monkeypatch.setattr(
            "teamwork.config.find_skill_dir",
            lambda start=None: skill_dir,
        )
        # The adapter calls find_skill_dir() inside __init__, so the monkeypatch
        # is already in effect.
        config["data_dir"] = "data"
        config["project_id"] = "test"

    from teamwork.adapters import build_adapter
    return build_adapter(name, config)
