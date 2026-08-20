"""Persistence boundary the syncer depends on.

Go's ``session.Store`` is an interface so the sync client works against the
JSONL file store, the SQLite store, or anything else a caller writes. The
Python equivalent is a :class:`typing.Protocol`: structural, so a consumer's
existing repository class satisfies it without importing or subclassing
anything from here.

The protocol is narrowed to exactly what the syncer calls — Go's ``Latest``
never appears in the sync path — so a consumer implements four methods, not a
whole store. :class:`MemorySessionStore` is a working reference implementation
used by the tests and useful as a starting point.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from korai.session import Session


class SessionNotFoundError(KeyError):
    """Raised by a store's ``load`` when no session has that id.

    A subclass of :class:`KeyError` so a store that simply indexes a dict
    satisfies the contract for free. The syncer treats it — and
    :class:`FileNotFoundError`, for file-backed stores — as "not present
    locally", which is a normal state during a first pull, not a failure.
    """


@runtime_checkable
class SessionStore(Protocol):
    """The persistence surface the syncer needs.

    Methods are synchronous because the stores this replaces (a directory of
    files, a SQLite table) are; the network half of the syncer is async and
    never blocks on them for long.
    """

    def list(self) -> list[Session]:
        """Return every stored session. Order is irrelevant to the syncer."""
        ...

    def load(self, session_id: str) -> Session:
        """Return one session.

        Raises:
            SessionNotFoundError: No session with that id (``FileNotFoundError``
                is equally acceptable from a file-backed store).
        """
        ...

    def save(self, session: Session) -> None:
        """Create or replace ``session``, keyed by ``session.id``."""
        ...

    def delete(self, session_id: str) -> None:
        """Remove a session. Must be idempotent.

        A tombstone can name a session this device never had, so deleting a
        missing id is a no-op rather than an error.
        """
        ...


class MemorySessionStore:
    """An in-memory :class:`SessionStore` — reference implementation and test double.

    Sessions are held by id in insertion order. Nothing is persisted, so a
    process restart starts from an empty history; use it for tests, for a
    short-lived process, or as the shape to copy when writing a real store.
    """

    def __init__(self, sessions: list[Session] | None = None) -> None:
        self._sessions: dict[str, Session] = {s.id: s for s in sessions or []}

    def list(self) -> list[Session]:
        return list(self._sessions.values())

    def load(self, session_id: str) -> Session:
        try:
            return self._sessions[session_id]
        except KeyError as exc:
            raise SessionNotFoundError(session_id) from exc

    def save(self, session: Session) -> None:
        self._sessions[session.id] = session

    def delete(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)


__all__ = ["MemorySessionStore", "SessionNotFoundError", "SessionStore"]
