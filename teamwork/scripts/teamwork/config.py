"""Skill config loader. Reads config.yml + .env and resolves the chosen backend."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

DEFAULT_FIELD_PREFIXES = {
    "state": "state:",
    "priority": "priority:",
    "parent": "parent:",
    "blocks": "blocks:",
    "blocked_by": "blocked-by:",
}


@dataclass
class SkillConfig:
    skill_dir: Path
    backend: str
    backend_config: dict[str, Any]
    field_prefixes: dict[str, str]
    states: list[str]
    priorities: list[str]
    raw: dict[str, Any]


def find_skill_dir(start: Path | None = None) -> Path:
    """Walk up from `start` looking for config.yml + SKILL.md."""
    cur = (start or Path(__file__).resolve().parent).resolve()
    for parent in [cur, *cur.parents]:
        if (parent / "config.yml").is_file() and (parent / "SKILL.md").is_file():
            return parent
    raise FileNotFoundError(
        "could not locate teamwork skill dir (looking for config.yml + SKILL.md)"
    )


def load_config(skill_dir: Path | None = None) -> SkillConfig:
    skill_dir = skill_dir or find_skill_dir()
    env_path = skill_dir / ".env"
    if env_path.is_file():
        load_dotenv(env_path)

    with (skill_dir / "config.yml").open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    backend = raw.get("backend") or "local_json"
    if backend not in raw:
        raise ValueError(
            f"config.yml selects backend={backend!r} but has no '{backend}:' section"
        )

    backend_config = dict(raw[backend] or {})
    # Allow env-var override of any string field via ${VAR}.
    backend_config = {k: _expand(v) for k, v in backend_config.items()}

    field_prefixes = {**DEFAULT_FIELD_PREFIXES, **(raw.get("field_prefixes") or {})}

    return SkillConfig(
        skill_dir=skill_dir,
        backend=backend,
        backend_config=backend_config,
        field_prefixes=field_prefixes,
        states=raw.get("states") or list(DEFAULT_FIELD_PREFIXES),
        priorities=raw.get("priorities") or ["low", "medium", "high", "critical"],
        raw=raw,
    )


def _expand(value: Any) -> Any:
    if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
        return os.environ.get(value[2:-1], "")
    return value
