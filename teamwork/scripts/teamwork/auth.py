"""Token providers — supply HTTP Authorization headers to adapters.

Design:
  * GhTokenProvider shells out to `gh auth token`. Tokens are long-lived; we
    cache for the process lifetime and refresh on demand.
  * AzTokenProvider shells out to `az account get-access-token` for the ADO
    AAD resource. Tokens last ~1 hour, so we cache with an expiry and refresh
    a minute early.
  * Both providers honor environment overrides (GITHUB_TOKEN / ADO_ACCESS_TOKEN)
    for CI or debugging. If the override is set, no CLI is invoked.

PAT support was deliberately omitted — auto-fetched OAuth/AAD tokens cover
both backends without manual token management.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone

ADO_AAD_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"  # Azure DevOps app id


class AuthError(Exception):
    pass


class TokenProvider(ABC):
    @abstractmethod
    def auth_header(self) -> dict[str, str]: ...


class GhTokenProvider(TokenProvider):
    """Reads GITHUB_TOKEN, else shells out to `gh auth token`."""

    def __init__(self) -> None:
        self._cached: str | None = None

    def _fetch(self) -> str:
        env = os.environ.get("GITHUB_TOKEN")
        if env:
            return env.strip()
        try:
            r = subprocess.run(
                ["gh", "auth", "token"],
                capture_output=True,
                text=True,
                check=True,
            )
        except FileNotFoundError as e:
            raise AuthError(
                "gh CLI not found. Install GitHub CLI and run `gh auth login`, "
                "or set GITHUB_TOKEN."
            ) from e
        except subprocess.CalledProcessError as e:
            raise AuthError(
                f"gh auth token failed (exit {e.returncode}): {e.stderr.strip()}. "
                "Run `gh auth login` first."
            ) from e
        token = r.stdout.strip()
        if not token:
            raise AuthError("gh auth token returned empty output")
        return token

    def auth_header(self) -> dict[str, str]:
        if self._cached is None:
            self._cached = self._fetch()
        return {"Authorization": f"Bearer {self._cached}"}

    def invalidate(self) -> None:
        self._cached = None


class AzTokenProvider(TokenProvider):
    """Reads ADO_ACCESS_TOKEN, else shells out to
    `az account get-access-token --resource <ADO resource id>`.

    Caches the token until ~60s before its `expiresOn` timestamp, then
    re-shells. The shell call is ~200ms which is fine for our usage."""

    def __init__(self, resource: str | None = None) -> None:
        self._resource = resource or os.environ.get("ADO_AAD_RESOURCE") or ADO_AAD_RESOURCE
        self._token: str | None = None
        self._expires_at: float = 0.0

    def _fetch(self) -> tuple[str, float]:
        env = os.environ.get("ADO_ACCESS_TOKEN")
        if env:
            # Override mode: assume it's valid for the session.
            return env.strip(), time.time() + 3600

        try:
            r = subprocess.run(
                ["az", "account", "get-access-token", "--resource", self._resource],
                capture_output=True,
                text=True,
                check=True,
            )
        except FileNotFoundError as e:
            raise AuthError(
                "az CLI not found. Install Azure CLI and run `az login`, or "
                "set ADO_ACCESS_TOKEN."
            ) from e
        except subprocess.CalledProcessError as e:
            raise AuthError(
                f"az get-access-token failed (exit {e.returncode}): "
                f"{e.stderr.strip()}. Run `az login` first."
            ) from e

        payload = json.loads(r.stdout)
        token = payload["accessToken"]
        # `expiresOn` is local-time string "YYYY-MM-DD HH:MM:SS.ffffff".
        # `expires_on` (preferred when present) is an int unix timestamp.
        if "expires_on" in payload:
            expires_at = float(payload["expires_on"])
        else:
            dt = datetime.strptime(payload["expiresOn"], "%Y-%m-%d %H:%M:%S.%f")
            expires_at = dt.replace(tzinfo=timezone.utc).timestamp()
        return token, expires_at

    def auth_header(self) -> dict[str, str]:
        # Refresh 60s before expiry so an in-flight request doesn't hit a
        # token that expires mid-call.
        if self._token is None or time.time() > self._expires_at - 60:
            self._token, self._expires_at = self._fetch()
        return {"Authorization": f"Bearer {self._token}"}

    def invalidate(self) -> None:
        self._token = None
        self._expires_at = 0.0
