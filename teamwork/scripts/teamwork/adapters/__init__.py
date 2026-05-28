"""Adapter implementations and registry."""

from __future__ import annotations

from typing import Callable

from .base import (
    Adapter,
    BackendError,
    CommentNotFound,
    IssueNotFound,
    UnsupportedOperation,
)

# Lazy registry — adapters are imported on demand so missing optional deps
# (httpx, az/gh CLIs) don't break the whole CLI.
_FACTORIES: dict[str, Callable[[dict], Adapter]] = {}


def register(name: str, factory: Callable[[dict], Adapter]) -> None:
    _FACTORIES[name] = factory


def build_adapter(name: str, config: dict, *, dry_run: bool = False) -> Adapter:
    if name not in _FACTORIES:
        # Trigger import side-effects.
        if name == "local_json":
            from . import local_json as _m  # noqa: F401
        elif name == "github":
            from . import github as _m  # noqa: F401
        elif name == "ado":
            from . import ado as _m  # noqa: F401
        else:
            raise BackendError(f"unknown backend: {name!r}")
    factory = _FACTORIES[name]
    adapter = factory(config)
    adapter.dry_run = dry_run
    return adapter


__all__ = [
    "Adapter",
    "BackendError",
    "IssueNotFound",
    "CommentNotFound",
    "UnsupportedOperation",
    "build_adapter",
    "register",
]
