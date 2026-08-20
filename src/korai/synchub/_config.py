"""Resolved runtime configuration for the sync client.

Python mirror of the Go SDK's ``session/synchub/config.go``: the same enable
signal, the same environment variables, the same "enabled but incomplete is an
error, disabled is not" contract.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from korai._errors import KoraiConfigError
from korai.synchub._crypto import derive_sync_id, load_content_key

#: Background poll cadence, in seconds, when none is configured.
DEFAULT_INTERVAL = 30.0

#: Floor on the poll interval; a tighter one buys nothing and hammers the hub.
MIN_INTERVAL = 5.0

#: Multipliers for the duration suffixes Go's `time.ParseDuration` accepts, so
#: an interval written for the Go client ("30s", "2m") parses identically here.
_DURATION_UNITS = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1.0, "m": 60.0, "h": 3600.0}

_DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)(ns|us|ms|s|m|h)")

_TRUTHY = {"1", "t", "true", "y", "yes", "on"}
_FALSEY = {"0", "f", "false", "n", "no", "off"}


@dataclass
class SyncConfig:
    """Everything the syncer needs to run. The default instance is disabled.

    ``account_token`` is resolved by the CALLER, not here: it is a short-lived,
    refreshable credential owned by the app's auth layer, unlike the content
    key, which is long-lived key material this package loads itself. Empty ⇒
    every hub request comes back 401.
    """

    enabled: bool = False
    url: str = ""
    sync_id: str = ""
    key: bytes = b""
    account_token: str = ""
    interval: float = DEFAULT_INTERVAL
    cursor_path: str | None = None


@dataclass
class FileSettings:
    """The optional ``sync`` block of ``~/.korai/settings.json``.

    The content key is deliberately NOT read from settings — it comes only from
    ``KORAI_SYNC_KEY`` or ``~/.korai/sync.key`` — so a shared or committed
    settings file never carries key material.

    ``sync_id`` is accepted for backward compatibility but ignored: the
    namespace bearer is derived from the content key, so any device holding the
    same key targets the same namespace with no manual configuration.
    """

    enabled: bool = False
    url: str = ""
    sync_id: str = field(default="", metadata={"deprecated": True})
    interval: str = ""

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> FileSettings:
        """Read the block as it appears on disk (camelCase keys, as Go writes)."""
        return cls(
            enabled=bool(d.get("enabled", False)),
            url=str(d.get("url", "") or ""),
            sync_id=str(d.get("syncId", "") or ""),
            interval=str(d.get("interval", "") or ""),
        )


def parse_interval(text: str) -> float:
    """Parse a poll interval into seconds.

    Accepts a Go-style duration (``30s``, ``1m30s``) or a bare number of
    seconds (``30``), so one settings file drives the Go and Python clients
    alike.

    Raises:
        KoraiConfigError: The value is neither.
    """
    raw = text.strip()
    matches = _DURATION_RE.findall(raw)
    if matches and "".join(f"{n}{u}" for n, u in matches) == raw:
        return sum(float(n) * _DURATION_UNITS[u] for n, u in matches)
    try:
        return float(raw)
    except ValueError as exc:
        raise KoraiConfigError(
            f"sync interval {text!r}: want a duration like 30s or a number of seconds"
        ) from exc


def _lookup_bool(name: str) -> bool | None:
    """Read an optional boolean env var.

    ``None`` when unset, empty or unparseable, so an absent variable does not
    override a settings-file value.
    """
    raw = os.environ.get(name, "").strip().lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSEY:
        return False
    return None


def resolve_config(
    home: str | os.PathLike[str] | None = None,
    settings: FileSettings | None = None,
    *,
    account_token: str = "",
) -> SyncConfig:
    """Build a :class:`SyncConfig` from the settings block overlaid by env vars.

    Environment wins over the file: ``KORAI_SYNC_ENABLED`` overrides
    ``settings.enabled``, ``KORAI_SYNC_URL`` overrides ``settings.url``,
    ``KORAI_SYNC_INTERVAL`` overrides ``settings.interval``. The content key
    comes from :func:`~korai.synchub.load_content_key`, and the namespace
    bearer is derived from it.

    Sync is OFF by default: with no configuration this returns a disabled
    config and the syncer makes zero network calls.

    Args:
        home: Home directory holding ``.korai/``; defaults to the user's.
        settings: The parsed ``sync`` block, if the app keeps one.
        account_token: The Korai account bearer the hub requires.

    Raises:
        KoraiConfigError: Sync was switched on but a required value (URL or
            content key) is missing, or the interval is malformed. The caller
            can catch this, warn, and keep running without sync.
    """
    fs = settings or FileSettings()
    enabled = fs.enabled
    from_env = _lookup_bool("KORAI_SYNC_ENABLED")
    if from_env is not None:
        enabled = from_env
    if not enabled:
        return SyncConfig()

    url = os.environ.get("KORAI_SYNC_URL", "").strip() or fs.url

    interval = DEFAULT_INTERVAL
    raw_interval = os.environ.get("KORAI_SYNC_INTERVAL", "").strip() or fs.interval
    if raw_interval:
        interval = parse_interval(raw_interval)
    interval = max(interval, MIN_INTERVAL)

    key = load_content_key(home)
    if not url or key is None:
        raise KoraiConfigError(
            f"sync enabled but not fully configured (url={bool(url)} key={key is not None})"
        )

    root = Path(home if home is not None else Path.home()) / ".korai"
    return SyncConfig(
        enabled=True,
        url=url.rstrip("/"),
        sync_id=derive_sync_id(key),
        key=key,
        account_token=account_token,
        interval=interval,
        cursor_path=str(root / "sync-cursor"),
    )


__all__ = [
    "DEFAULT_INTERVAL",
    "MIN_INTERVAL",
    "FileSettings",
    "SyncConfig",
    "parse_interval",
    "resolve_config",
]
