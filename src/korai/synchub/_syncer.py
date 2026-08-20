"""Push/pull engine against the blind history-sync hub.

Python mirror of the Go SDK's ``session/synchub/sync.go``. It ships each local
conversation to the hub as one opaque, client-side encrypted block and pulls
other devices' blocks back, merging them into the local store. The hub stores
only ciphertext addressed by an opaque namespace handle; it never receives the
content key, so it cannot read anything.

Sync is OFF by default: with no configuration :func:`new_syncer` returns
``None`` and the package makes zero network calls.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

from korai._errors import KoraiConfigError, KoraiError
from korai.session import Session, marshal_session, merge_messages, unmarshal_session
from korai.synchub._client import Manifest, ManifestEntry, SyncHubClient
from korai.synchub._config import SyncConfig
from korai.synchub._crypto import (
    EncryptingCodec,
    derive_write_public_key,
    hash_ciphertext,
    nuke_payload,
    verify_sync_signature,
)
from korai.synchub._store import SessionStore

logger = logging.getLogger("korai.synchub")

#: Page size requested from the hub manifest.
MANIFEST_LIMIT = 500

#: Padding ladder shared with the Go and browser sync clients. Block plaintext
#: is padded up to the next bucket so the hub — which sees each block's
#: ciphertext length — cannot infer conversation length from the raw size. The
#: ladder should match the other surfaces for uniform metadata, but padding is
#: per-surface and reader-tolerant, so exact byte-agreement is not required.
SIZE_BUCKETS = (2048, 8192, 32768, 131072, 524288, 2097152)


class SyncError(KoraiError):
    """Raised when one sync pass could not complete every item.

    Per-item failures are logged and the item is left un-marked so it retries
    on the next pass; this reports that the pass as a whole was partial.
    """


class NamespaceNukedError(SyncError):
    """Raised when the hub advertises a cryptographically valid fleet-wide nuke.

    Terminal: a holder of K_folder ordered the whole history destroyed, so the
    caller should stop syncing — :meth:`Syncer.run` does so automatically —
    after any registered self-destruct callback has run.
    """


def pad_to_bucket(data: bytes) -> bytes:
    """Pad ``data`` with trailing ASCII spaces up to the next size bucket.

    Bytes already at or beyond the top bucket (2 MiB) are returned unchanged.
    Trailing spaces are legal JSON whitespace, so a padded canonical-JSON block
    still parses to the same value with no decode-side change.
    """
    for bucket in SIZE_BUCKETS:
        if len(data) <= bucket:
            return data.ljust(bucket, b" ")
    return data


def _content_hash(data: bytes) -> str:
    """Hex SHA-256 of plaintext bytes — the local change-detection key.

    Distinct from the ciphertext block hash sent to the hub: a fresh nonce
    changes the ciphertext on every encrypt, so only the plaintext hash can
    answer "did this conversation actually change?".
    """
    return hashlib.sha256(data).hexdigest()


def _now_rfc3339() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# ───────────────────────────────────────────────────────────────────────
# Cursor persistence
# ───────────────────────────────────────────────────────────────────────


@runtime_checkable
class CursorStore(Protocol):
    """Where the manifest cursor lives between passes.

    Pulled out of the syncer so nothing here assumes a filesystem: a consumer
    that keeps its sessions in a database keeps the cursor there too, in the
    same transaction if it wants to.
    """

    def load(self) -> int:
        """Return the last persisted cursor, or ``0`` when there is none."""
        ...

    def save(self, cursor: int) -> None:
        """Persist ``cursor`` for the next pass."""
        ...


class MemoryCursorStore:
    """A cursor held in memory: every process start re-pulls from zero.

    Merges are idempotent, so a replay is harmless — just wasted bandwidth.
    """

    def __init__(self, cursor: int = 0) -> None:
        self._cursor = cursor

    def load(self) -> int:
        return self._cursor

    def save(self, cursor: int) -> None:
        self._cursor = cursor


class FileCursorStore:
    """A cursor in a single file, kept private to the user (0600 in a 0700 dir).

    An unreadable cursor restarts from ``0`` rather than failing the pass — a
    corrupt bookkeeping file should cost a redundant pull, not the feature.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self._path = Path(path)

    def load(self) -> int:
        try:
            raw = self._path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return 0
        try:
            return int(raw)
        except ValueError:
            logger.warning("unreadable sync cursor at %s; restarting from 0", self._path)
            return 0

    def save(self, cursor: int) -> None:
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._path.write_text(str(cursor), encoding="utf-8")
        self._path.chmod(0o600)


# ───────────────────────────────────────────────────────────────────────
# Syncer
# ───────────────────────────────────────────────────────────────────────

#: A self-destruct hook, sync or async, invoked once on a verified nuke.
NukeCallback = Callable[[], Awaitable[None] | None]


class Syncer:
    """One-shot and background push/pull against the blind hub.

    Bookkeeping (which items are already converged, which blocks we already
    possess) is per-instance and in memory, so one :class:`Syncer` should drive
    one store.

    Args:
        config: A resolved, **enabled** :class:`~korai.synchub.SyncConfig`.
        store: The local session store to replicate.
        cursor: Where to persist the manifest cursor. Defaults to a
            :class:`FileCursorStore` at ``config.cursor_path`` when the config
            names one, otherwise an in-memory cursor.
        client: A pre-built hub client, e.g. one sharing the app's
            :class:`httpx.AsyncClient`. Built from ``config`` when omitted.

    Raises:
        KoraiConfigError: ``config`` is disabled.
    """

    def __init__(
        self,
        config: SyncConfig,
        store: SessionStore,
        *,
        cursor: CursorStore | None = None,
        client: SyncHubClient | None = None,
    ) -> None:
        if not config.enabled:
            raise KoraiConfigError("synchub: sync is not enabled in this config")
        self._cfg = config
        self._store = store
        self._codec = EncryptingCodec(config.key)
        self._client = client or SyncHubClient(
            config.url,
            config.sync_id,
            key=config.key,
            account_token=config.account_token,
        )
        if cursor is not None:
            self._cursor = cursor
        elif config.cursor_path:
            self._cursor = FileCursorStore(config.cursor_path)
        else:
            self._cursor = MemoryCursorStore()
        # item_id -> plaintext content hash last synced.
        self._pushed: dict[str, str] = {}
        # Ciphertext block hashes we already possess, pushed or merged.
        self._have: set[str] = set()
        self._on_nuke: NukeCallback | None = None

    @property
    def client(self) -> SyncHubClient:
        """The hub client, for the wipe/nuke calls that sit outside a pass."""
        return self._client

    def on_nuke(self, callback: NukeCallback | None) -> None:
        """Register a self-destruct hook for a verified fleet-wide nuke.

        Invoked once, before :class:`NamespaceNukedError` is raised, when a pull
        observes a valid nuke marker for this namespace. Wire it to crypto-shred
        K_folder and purge the local store. Optional: with no hook a verified
        nuke still surfaces as the exception for the caller to act on.
        """
        self._on_nuke = callback

    async def aclose(self) -> None:
        """Close the hub client's HTTP pool, if the syncer created it."""
        await self._client.aclose()

    async def run(self, stop: asyncio.Event | None = None) -> None:
        """Drive :meth:`sync` on a timer until cancelled.

        Start it as a task. Pass failures are logged and retried on the next
        tick; they never stop the loop — except a verified fleet-wide nuke,
        which is terminal: the loop returns after the self-destruct hook has
        run.

        Args:
            stop: Set it to end the loop cleanly; cancelling the task works too.
        """
        stop = stop or asyncio.Event()
        while not stop.is_set():
            try:
                await self.sync()
            except NamespaceNukedError:
                logger.warning("namespace nuked; stopping sync (%s)", self._cfg.sync_id)
                return
            except Exception as exc:
                logger.warning("sync pass failed: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._cfg.interval)
            except TimeoutError:
                continue

    async def sync(self) -> None:
        """Perform one push followed by one pull.

        Both halves run even if the first reports errors, so a broken push does
        not also block incoming history. When both fail the errors are raised
        together as an :class:`ExceptionGroup`.
        """
        push_error: Exception | None = None
        try:
            await self._push()
        except Exception as exc:
            push_error = exc
        try:
            await self._pull()
        except NamespaceNukedError:
            raise  # terminal: it outranks anything the push had to say
        except Exception as exc:
            if push_error is not None:
                raise ExceptionGroup("sync failed", [push_error, exc]) from None
            raise
        if push_error is not None:
            raise push_error

    # ── push ───────────────────────────────────────────────────────────

    async def _push(self) -> None:
        """Upload every local session whose plaintext changed since it was last
        synced, then tombstone sessions that have disappeared locally.

        Per-item errors are logged and the item is left un-marked so it retries
        on the next pass; the push never aborts on the first failure.
        """
        sessions = self._store.list()
        present = {s.id for s in sessions}
        failures = 0

        for sess in sessions:
            try:
                plaintext = marshal_session(sess)
            except (TypeError, ValueError) as exc:
                logger.warning("serializing session %s for push: %s", sess.id, exc)
                failures += 1
                continue
            content = _content_hash(plaintext)
            if self._pushed.get(sess.id) == content:
                continue
            blob = self._codec.encode(pad_to_bucket(plaintext))
            block_hash = hash_ciphertext(blob)
            try:
                await self._client.put_block(sess.id, block_hash, blob)
            except Exception as exc:
                logger.warning("pushing session block %s: %s", sess.id, exc)
                failures += 1
                continue
            self._pushed[sess.id] = content
            self._have.add(block_hash)  # our own block; no need to pull it back

        failures += await self._push_tombstones(present)
        if failures:
            raise SyncError(f"push: {failures} item(s) failed")

    async def _push_tombstones(self, present: set[str]) -> int:
        """Tombstone every id we previously synced that is no longer local.

        Detection is limited to ids synced by this instance: a deletion made
        while the process was not running is not seen, a documented v1 limit
        shared with the Go client.
        """
        gone = [item_id for item_id in self._pushed if item_id not in present]
        failures = 0
        for item_id in gone:
            try:
                await self._client.tombstone(item_id)
            except Exception as exc:
                logger.warning("tombstoning session %s: %s", item_id, exc)
                failures += 1
                continue
            self._pushed.pop(item_id, None)
        return failures

    # ── pull ───────────────────────────────────────────────────────────

    async def _pull(self) -> None:
        """Fetch manifest pages since the local cursor, merging blocks and
        applying tombstones.

        The cursor advances only after a page is fully processed, so a mid-page
        failure is retried next pass — merges are idempotent, so the replay is
        harmless.
        """
        cursor = self._cursor.load()
        while True:
            manifest = await self._client.manifest(cursor, MANIFEST_LIMIT)
            if manifest.nuked:
                if self._verify_nuke(manifest):
                    await self._handle_nuke()  # always raises
                # A malicious or buggy hub must NOT be able to force a wipe: an
                # unverifiable marker is logged and ignored, and normal manifest
                # processing continues.
                logger.warning(
                    "ignoring namespace nuke marker with invalid signature (%s)",
                    self._cfg.sync_id,
                )
            if not manifest.entries:
                return
            await self._apply_manifest(manifest.entries)
            if manifest.next <= cursor:
                return  # no forward progress; avoid an infinite loop
            cursor = manifest.next
            self._cursor.save(cursor)

    async def _apply_manifest(self, entries: list[ManifestEntry]) -> None:
        """Process one manifest page.

        Entries are grouped per item; if an item's most recent action (highest
        seq) is a tombstone, the item is deleted. Otherwise every not-yet-seen
        block for the item is merged — merging all of them, not just the
        highest-seq one, is what makes the append-only union correct when peers
        push overlapping histories. Union is commutative, so order does not
        matter; items are still walked in sorted order for test stability.
        """
        by_item: dict[str, list[ManifestEntry]] = {}
        for entry in entries:
            by_item.setdefault(entry.item_id, []).append(entry)

        failures = 0
        for item_id in sorted(by_item):
            items = sorted(by_item[item_id], key=lambda e: e.seq)
            if items[-1].tombstone:
                try:
                    self._apply_tombstone(item_id)
                except Exception as exc:
                    logger.warning("applying tombstone %s: %s", item_id, exc)
                    failures += 1
                continue
            for entry in items:
                if entry.tombstone:
                    continue
                try:
                    await self._apply_block(entry)
                except Exception as exc:
                    logger.warning(
                        "applying remote block %s (%s): %s", item_id, entry.block_hash, exc
                    )
                    failures += 1
        if failures:
            raise SyncError(f"pull: {failures} item(s) failed")

    async def _apply_block(self, entry: ManifestEntry) -> None:
        """Fetch, verify, decrypt and merge one remote session block.

        Blocks already possessed (pushed or previously merged) are skipped.
        Chat is append-only, so the merge is the union of message histories; a
        local session that already contains everything the block has is left
        untouched on disk.
        """
        if entry.block_hash in self._have:
            return

        blob = await self._client.get_block(entry.block_hash)
        got = hash_ciphertext(blob)
        if got != entry.block_hash:
            raise SyncError(f"block hash mismatch: manifest {entry.block_hash}, got {got}")
        remote = unmarshal_session(self._codec.decode(blob))

        local: Session | None
        try:
            local = self._store.load(entry.item_id)
        except (LookupError, FileNotFoundError):
            local = None

        self._have.add(entry.block_hash)

        merged = remote
        if local is not None:
            messages = merge_messages(local.messages, remote.messages)
            if len(messages) == len(local.messages):
                # Local already holds everything this block carries: nothing to
                # write, but record convergence so we do not re-push it.
                self._mark_synced(local)
                return
            merged = local
            merged.messages = messages
        if not merged.created:
            merged.created = _now_rfc3339()
        merged.updated = _now_rfc3339()
        self._store.save(merged)
        self._mark_synced(merged)

    def _apply_tombstone(self, item_id: str) -> None:
        """Delete a session locally and stop tracking it for push."""
        self._store.delete(item_id)
        self._pushed.pop(item_id, None)

    # ── nuke ───────────────────────────────────────────────────────────

    def _verify_nuke(self, manifest: Manifest) -> bool:
        """Return true only for a nuke marker this namespace's key really signed.

        The advertised pubkey must be OUR write key — anything else is a nuke
        ordered by (or forged for) a different key and is not ours to honour —
        and the signature must verify over the canonical NUKE payload. Either
        check failing means a malicious or buggy hub: the hub can serve
        arbitrary bytes but cannot forge the holder-of-key proof a real
        fleet-wide nuke requires.
        """
        if manifest.nuke_pubkey != derive_write_public_key(self._cfg.key):
            return False
        return verify_sync_signature(
            manifest.nuke_pubkey, nuke_payload(self._cfg.sync_id), manifest.nuke_sig
        )

    async def _handle_nuke(self) -> None:
        """Run the self-destruct hook, then signal that the namespace is gone.

        A hook failure propagates as itself rather than as
        :class:`NamespaceNukedError`, so the self-destruct is retried on the
        next pass instead of the loop stopping with the local data intact.
        """
        if self._on_nuke is not None:
            result = self._on_nuke()
            if inspect.isawaitable(result):
                await result
        raise NamespaceNukedError(f"synchub: namespace {self._cfg.sync_id} nuked")

    def _mark_synced(self, sess: Session) -> None:
        """Record a session's current plaintext hash so the next push skips it.

        Both sides have converged; without this the merged session would be
        re-pushed immediately, and the peer would merge and re-push in turn.
        """
        self._pushed[sess.id] = _content_hash(marshal_session(sess))


def new_syncer(
    config: SyncConfig,
    store: SessionStore,
    *,
    cursor: CursorStore | None = None,
    client: SyncHubClient | None = None,
) -> Syncer | None:
    """Build a :class:`Syncer`, or ``None`` when ``config`` is disabled.

    Lets a caller wire sync unconditionally and branch once::

        syncer = new_syncer(resolve_config(account_token=token), store)
        if syncer is not None:
            asyncio.create_task(syncer.run())
    """
    if not config.enabled:
        return None
    return Syncer(config, store, cursor=cursor, client=client)


__all__ = [
    "MANIFEST_LIMIT",
    "SIZE_BUCKETS",
    "CursorStore",
    "FileCursorStore",
    "MemoryCursorStore",
    "NamespaceNukedError",
    "NukeCallback",
    "SyncError",
    "Syncer",
    "new_syncer",
    "pad_to_bucket",
]
