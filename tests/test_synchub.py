"""Tests for korai.synchub — hub client, syncer, and configuration.

The hub is stubbed by :class:`FakeHub`, an in-memory implementation of the six
sync routes served through an ``httpx.MockTransport``. It is deliberately a
real (if tiny) hub rather than a per-call mock, so a push and a pull can be
wired to the SAME instance and a two-device replication actually happens over
the wire the client speaks.

Byte-level compatibility with the Go and browser clients is pinned separately
in ``test_synchub_crypto.py``.
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import httpx
import pytest

from korai._errors import KoraiAuthError, KoraiConfigError, KoraiNotFoundError
from korai.session import Session, SessionMessage, TextBlock
from korai.synchub import (
    SIZE_BUCKETS,
    FileCursorStore,
    FileSettings,
    MemoryCursorStore,
    MemorySessionStore,
    NamespaceNukedError,
    SyncConfig,
    Syncer,
    SyncError,
    SyncHubClient,
    derive_sync_id,
    derive_write_public_key,
    hash_ciphertext,
    new_syncer,
    nuke_payload,
    pad_to_bucket,
    parse_interval,
    resolve_config,
    sign_sync_request,
    sync_canonical_payload,
    verify_sync_signature,
)

HUB_URL = "https://hub.test.korai.local"
ACCOUNT_TOKEN = "sk-korai-test"
KEY = bytes(range(32))
SYNC_ID = derive_sync_id(KEY)


def message(text: str, role: str = "user") -> SessionMessage:
    return SessionMessage(role=role, blocks=[TextBlock(text=text)])


def session(session_id: str, *texts: str) -> Session:
    return Session(
        id=session_id,
        created="2026-07-08T10:00:00Z",
        cwd="/home/user/project",
        model="auto",
        tool="korai-code-cli",
        messages=[message(t) for t in texts],
    )


class FakeHub:
    """An in-memory blind hub: opaque blocks, a sequence log, and a nuke flag."""

    def __init__(self) -> None:
        self.blocks: dict[str, bytes] = {}
        self.log: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []
        self.seq = 0
        self.nuked = False
        self.nuke_sig = ""
        self.nuke_pubkey = ""

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def client(self, **kwargs: Any) -> SyncHubClient:
        kwargs.setdefault("key", KEY)
        kwargs.setdefault("account_token", ACCOUNT_TOKEN)
        return SyncHubClient(
            HUB_URL,
            SYNC_ID,
            http=httpx.AsyncClient(transport=self.transport()),
            **kwargs,
        )

    def _next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        # The hub authenticates the account on every request and then forgets
        # it; a caller without one is refused outright.
        if not request.headers.get("Authorization"):
            return httpx.Response(401, json={"error": "account token required"})

        if request.method == "PUT" and path == "/v1/sync/blocks":
            body = json.loads(request.content)
            self.blocks[body["block_hash"]] = base64.b64decode(body["ciphertext"])
            entry = {
                "item_id": body["item_id"],
                "block_hash": body["block_hash"],
                "seq": self._next_seq(),
                "byte_size": len(self.blocks[body["block_hash"]]),
                "tombstone": False,
            }
            self.log.append(entry)
            return httpx.Response(200, json={"seq": entry["seq"]})

        if request.method == "GET" and path == "/v1/sync/manifest":
            since = int(request.url.params.get("since", "0"))
            entries = [e for e in self.log if e["seq"] > since]
            return httpx.Response(
                200,
                json={
                    "entries": entries,
                    "next": entries[-1]["seq"] if entries else since,
                    "nuked": self.nuked,
                    "nuke_sig": self.nuke_sig,
                    "nuke_pubkey": self.nuke_pubkey,
                },
            )

        if request.method == "GET" and path.startswith("/v1/sync/blocks/"):
            block_hash = path.removeprefix("/v1/sync/blocks/")
            if block_hash not in self.blocks:
                return httpx.Response(404, json={"error": "no such block"})
            return httpx.Response(200, content=self.blocks[block_hash])

        if request.method == "POST" and path == "/v1/sync/tombstone":
            body = json.loads(request.content)
            entry = {
                "item_id": body["item_id"],
                "block_hash": "",
                "seq": self._next_seq(),
                "byte_size": 0,
                "tombstone": True,
            }
            self.log.append(entry)
            return httpx.Response(200, json={"seq": entry["seq"]})

        if request.method == "DELETE" and path == "/v1/sync":
            self.blocks.clear()
            self.log.clear()
            return httpx.Response(204)

        if request.method == "POST" and path == "/v1/sync/nuke":
            self.nuked = True
            self.nuke_sig = request.headers.get("X-Korai-Sync-Sig", "")
            self.nuke_pubkey = request.headers.get("X-Korai-Sync-Pubkey", "")
            return httpx.Response(204)

        return httpx.Response(404, json={"error": f"no route {request.method} {path}"})


def make_syncer(
    hub: FakeHub, store: MemorySessionStore, *, interval: float = 5.0, **client_kwargs: Any
) -> Syncer:
    config = SyncConfig(
        enabled=True,
        url=HUB_URL,
        sync_id=SYNC_ID,
        key=KEY,
        account_token=ACCOUNT_TOKEN,
        interval=interval,
    )
    return Syncer(config, store, cursor=MemoryCursorStore(), client=hub.client(**client_kwargs))


# ───────────────────────────────────────────────────────────────────────
# Client transport
# ───────────────────────────────────────────────────────────────────────


async def test_every_request_carries_both_credentials() -> None:
    """The namespace handle and the account bearer travel in separate headers
    so the hub can verify the account and then discard it, leaving no
    account->namespace mapping."""
    hub = FakeHub()
    async with hub.client() as client:
        await client.put_block("item1", hash_ciphertext(b"cipher"), b"cipher")
        await client.manifest(0, 10)
        await client.get_block(hash_ciphertext(b"cipher"))
        await client.tombstone("item1")
        await client.wipe_remote()
        await client.post_nuke()

    assert len(hub.requests) == 6
    for request in hub.requests:
        assert request.headers["X-Korai-Sync-Id"] == SYNC_ID
        assert request.headers["Authorization"] == f"Bearer {ACCOUNT_TOKEN}"
        # The namespace handle never appears in a URL path.
        assert SYNC_ID not in request.url.path


async def test_mutating_requests_are_signed_reads_are_not() -> None:
    hub = FakeHub()
    block_hash = hash_ciphertext(b"cipher")
    async with hub.client() as client:
        await client.put_block("item1", block_hash, b"cipher")
        await client.manifest(0, 10)
        await client.tombstone("item1")
        await client.wipe_remote()
        await client.post_nuke()

    put, manifest, tombstone, delete, nuke = hub.requests
    pubkey = derive_write_public_key(KEY)
    signed = [
        (put, sync_canonical_payload("PUT", SYNC_ID, "item1", block_hash)),
        (tombstone, sync_canonical_payload("TOMBSTONE", SYNC_ID, "item1")),
        (delete, sync_canonical_payload("DELETE", SYNC_ID)),
        (nuke, nuke_payload(SYNC_ID)),
    ]
    for request, payload in signed:
        assert request.headers["X-Korai-Sync-Pubkey"] == pubkey
        assert verify_sync_signature(pubkey, payload, request.headers["X-Korai-Sync-Sig"])
    # A read proves nothing about key possession, so it carries no signature.
    assert "X-Korai-Sync-Sig" not in manifest.headers


async def test_unsigned_client_omits_signature_headers() -> None:
    hub = FakeHub()
    async with hub.client(key=None) as client:
        await client.put_block("item1", hash_ciphertext(b"c"), b"c")
    assert "X-Korai-Sync-Sig" not in hub.requests[0].headers


async def test_missing_account_token_is_refused() -> None:
    hub = FakeHub()
    async with hub.client(account_token="") as client:
        with pytest.raises(KoraiAuthError):
            await client.manifest()


async def test_hub_errors_map_to_typed_exceptions() -> None:
    hub = FakeHub()
    async with hub.client() as client:
        with pytest.raises(KoraiNotFoundError):
            await client.get_block("deadbeef")


# ───────────────────────────────────────────────────────────────────────
# Push / pull
# ───────────────────────────────────────────────────────────────────────


async def test_push_pull_replicates_between_two_devices() -> None:
    hub = FakeHub()
    alice_store = MemorySessionStore([session("sess_1", "Bonjour", "Salut")])
    bob_store = MemorySessionStore()
    alice = make_syncer(hub, alice_store)
    bob = make_syncer(hub, bob_store)

    await alice.sync()
    await bob.sync()

    replicated = bob_store.load("sess_1")
    assert [b.text for m in replicated.messages for b in m.blocks] == ["Bonjour", "Salut"]
    assert replicated.model == "auto"
    assert replicated.tool == "korai-code-cli"
    # `updated` is stamped locally on merge, never carried on the wire.
    assert replicated.updated


async def test_pull_merges_divergent_histories_as_a_union() -> None:
    hub = FakeHub()
    alice_store = MemorySessionStore([session("sess_1", "shared", "from-alice")])
    bob_store = MemorySessionStore([session("sess_1", "shared", "from-bob")])
    alice = make_syncer(hub, alice_store)
    bob = make_syncer(hub, bob_store)

    await alice.sync()
    await bob.sync()

    merged = bob_store.load("sess_1")
    # Local history first, then remote messages not already present.
    assert [b.text for m in merged.messages for b in m.blocks] == [
        "shared",
        "from-bob",
        "from-alice",
    ]


async def test_unchanged_session_is_not_re_pushed() -> None:
    hub = FakeHub()
    store = MemorySessionStore([session("sess_1", "Bonjour")])
    syncer = make_syncer(hub, store)

    await syncer.sync()
    await syncer.sync()
    puts = [r for r in hub.requests if r.method == "PUT"]
    assert len(puts) == 1

    # A new message changes the plaintext hash, so the next pass ships it.
    store.load("sess_1").messages.append(message("Encore"))
    await syncer.sync()
    assert len([r for r in hub.requests if r.method == "PUT"]) == 2


async def test_pull_does_not_ping_pong_after_a_merge() -> None:
    """A merged session is marked converged, so it is not immediately pushed
    back — otherwise two devices would trade the same block forever."""
    hub = FakeHub()
    alice = make_syncer(hub, MemorySessionStore([session("sess_1", "Bonjour")]))
    bob = make_syncer(hub, MemorySessionStore())

    await alice.sync()
    await bob.sync()
    puts_after_first_merge = len([r for r in hub.requests if r.method == "PUT"])
    await bob.sync()
    assert len([r for r in hub.requests if r.method == "PUT"]) == puts_after_first_merge


async def test_tombstone_propagates_to_the_other_device() -> None:
    hub = FakeHub()
    alice_store = MemorySessionStore([session("sess_1", "Bonjour")])
    bob_store = MemorySessionStore()
    alice = make_syncer(hub, alice_store)
    bob = make_syncer(hub, bob_store)

    await alice.sync()
    await bob.sync()
    assert bob_store.load("sess_1") is not None

    alice_store.delete("sess_1")
    await alice.sync()  # notices the id it synced is gone and tombstones it
    assert any(e["tombstone"] for e in hub.log)

    await bob.sync()
    with pytest.raises(KeyError):
        bob_store.load("sess_1")


async def test_block_hash_mismatch_is_rejected() -> None:
    """The manifest names a content address; a block that hashes to something
    else is a hub substituting bytes, not a session."""
    hub = FakeHub()
    alice = make_syncer(hub, MemorySessionStore([session("sess_1", "Bonjour")]))
    await alice.sync()

    bob_store = MemorySessionStore()
    bob = make_syncer(hub, bob_store)
    for block_hash in list(hub.blocks):
        hub.blocks[block_hash] = b"tampered"

    with pytest.raises(SyncError):
        await bob.sync()
    assert bob_store.list() == []


async def test_cursor_advances_and_skips_seen_entries() -> None:
    hub = FakeHub()
    cursor = MemoryCursorStore()
    alice = make_syncer(hub, MemorySessionStore([session("sess_1", "Bonjour")]))
    await alice.sync()

    bob_store = MemorySessionStore()
    bob = Syncer(
        SyncConfig(
            enabled=True,
            url=HUB_URL,
            sync_id=SYNC_ID,
            key=KEY,
            account_token=ACCOUNT_TOKEN,
        ),
        bob_store,
        cursor=cursor,
        client=hub.client(),
    )
    await bob.sync()
    assert cursor.load() == hub.log[-1]["seq"]

    before = len(hub.requests)
    await bob.sync()
    # Nothing new since the cursor: one manifest call, no block fetch.
    assert len([r for r in hub.requests[before:] if "/blocks/" in r.url.path]) == 0


# ───────────────────────────────────────────────────────────────────────
# Nuke
# ───────────────────────────────────────────────────────────────────────


async def test_verified_nuke_runs_the_hook_and_stops_the_sync() -> None:
    hub = FakeHub()
    store = MemorySessionStore([session("sess_1", "Bonjour")])
    syncer = make_syncer(hub, store)
    await syncer.sync()

    shredded: list[str] = []

    async def self_destruct() -> None:
        shredded.append("K_folder")

    syncer.on_nuke(self_destruct)
    async with hub.client() as nuker:
        await nuker.post_nuke()

    with pytest.raises(NamespaceNukedError):
        await syncer.sync()
    assert shredded == ["K_folder"]


async def test_run_loops_until_stopped_and_ends_on_a_nuke() -> None:
    hub = FakeHub()
    store = MemorySessionStore([session("sess_1", "Bonjour")])
    # A short interval keeps the test fast; the loop shape is unchanged.
    syncer = make_syncer(hub, store, interval=0.01)

    stop = asyncio.Event()
    task = asyncio.create_task(syncer.run(stop))
    await asyncio.sleep(0.05)
    assert hub.blocks  # the loop ran at least one pass
    stop.set()
    await asyncio.wait_for(task, timeout=1)

    async with hub.client() as nuker:
        await nuker.post_nuke()
    # A verified nuke is terminal: run returns instead of retrying next tick.
    await asyncio.wait_for(syncer.run(asyncio.Event()), timeout=1)


async def test_nuke_marker_signed_by_a_foreign_key_is_ignored() -> None:
    """A malicious hub can serve arbitrary bytes but cannot forge the
    holder-of-K_folder proof a real fleet-wide nuke requires."""
    hub = FakeHub()
    foreign_key = bytes(range(1, 33))
    hub.nuked = True
    hub.nuke_pubkey = derive_write_public_key(foreign_key)
    hub.nuke_sig = sign_sync_request(foreign_key, nuke_payload(SYNC_ID))

    syncer = make_syncer(hub, MemorySessionStore())
    await syncer.sync()  # logged and ignored, not raised


async def test_nuke_marker_with_our_pubkey_but_a_bad_signature_is_ignored() -> None:
    hub = FakeHub()
    hub.nuked = True
    hub.nuke_pubkey = derive_write_public_key(KEY)
    hub.nuke_sig = sign_sync_request(KEY, nuke_payload("some-other-namespace"))

    syncer = make_syncer(hub, MemorySessionStore())
    await syncer.sync()


async def test_wipe_remote_clears_the_namespace() -> None:
    hub = FakeHub()
    syncer = make_syncer(hub, MemorySessionStore([session("sess_1", "Bonjour")]))
    await syncer.sync()
    assert hub.blocks

    await syncer.client.wipe_remote()
    assert hub.blocks == {} and hub.log == []


# ───────────────────────────────────────────────────────────────────────
# Padding, cursor files, configuration
# ───────────────────────────────────────────────────────────────────────


def test_pad_to_bucket_rounds_up_and_stays_parseable() -> None:
    plaintext = b'{"id":"sess_1"}'
    padded = pad_to_bucket(plaintext)
    assert len(padded) == SIZE_BUCKETS[0]
    assert padded.startswith(plaintext)
    # Trailing spaces are legal JSON whitespace, so nothing decode-side changes.
    assert json.loads(padded) == {"id": "sess_1"}
    assert len(pad_to_bucket(b"x" * (SIZE_BUCKETS[0] + 1))) == SIZE_BUCKETS[1]
    assert len(pad_to_bucket(b"x" * SIZE_BUCKETS[0])) == SIZE_BUCKETS[0]
    # Beyond the top bucket the ladder stops: oversized blocks pass through.
    huge = b"x" * (SIZE_BUCKETS[-1] + 1)
    assert pad_to_bucket(huge) is huge


async def test_pushed_blocks_are_padded_to_a_bucket() -> None:
    hub = FakeHub()
    syncer = make_syncer(hub, MemorySessionStore([session("sess_1", "Bonjour")]))
    await syncer.sync()
    # base64 of (12-byte nonce + 2048 plaintext + 16-byte tag).
    (blob,) = hub.blocks.values()
    assert len(base64.b64decode(blob)) == 12 + SIZE_BUCKETS[0] + 16


def test_file_cursor_store_round_trip(tmp_path: Any) -> None:
    store = FileCursorStore(tmp_path / "nested" / "sync-cursor")
    assert store.load() == 0  # a missing cursor starts from zero
    store.save(42)
    assert FileCursorStore(tmp_path / "nested" / "sync-cursor").load() == 42

    (tmp_path / "nested" / "sync-cursor").write_text("not-a-number", encoding="utf-8")
    assert store.load() == 0  # corrupt bookkeeping costs a re-pull, not the pass


def test_resolve_config_is_disabled_by_default(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KORAI_SYNC_ENABLED", raising=False)
    monkeypatch.delenv("KORAI_SYNC_KEY", raising=False)
    config = resolve_config(tmp_path)
    assert not config.enabled
    assert new_syncer(config, MemorySessionStore()) is None


def test_resolve_config_derives_the_namespace_from_the_key(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KORAI_SYNC_ENABLED", "true")
    monkeypatch.setenv("KORAI_SYNC_KEY", KEY.hex())
    monkeypatch.setenv("KORAI_SYNC_URL", HUB_URL + "/")

    config = resolve_config(tmp_path, account_token=ACCOUNT_TOKEN)
    assert config.enabled
    assert config.url == HUB_URL  # trailing slash trimmed
    assert config.sync_id == SYNC_ID
    assert config.key == KEY
    assert config.account_token == ACCOUNT_TOKEN
    assert config.cursor_path == str(tmp_path / ".korai" / "sync-cursor")
    # A settings-file syncId is accepted for compatibility but never used.
    other = resolve_config(
        tmp_path, FileSettings(sync_id="stale-handle"), account_token=ACCOUNT_TOKEN
    )
    assert other.sync_id == SYNC_ID


def test_resolve_config_reads_the_key_file_when_no_env_var(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KORAI_SYNC_KEY", raising=False)
    monkeypatch.delenv("KORAI_SYNC_ENABLED", raising=False)
    monkeypatch.delenv("KORAI_SYNC_URL", raising=False)
    key_file = tmp_path / ".korai" / "sync.key"
    key_file.parent.mkdir(parents=True)
    key_file.write_text(KEY.hex() + "\n", encoding="utf-8")

    config = resolve_config(tmp_path, FileSettings(enabled=True, url=HUB_URL))
    assert config.sync_id == SYNC_ID


def test_resolve_config_rejects_enabled_but_incomplete(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KORAI_SYNC_ENABLED", "1")
    monkeypatch.setenv("KORAI_SYNC_KEY", KEY.hex())
    monkeypatch.delenv("KORAI_SYNC_URL", raising=False)
    with pytest.raises(KoraiConfigError):
        resolve_config(tmp_path)


def test_resolve_config_env_disable_beats_the_settings_file(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KORAI_SYNC_ENABLED", "false")
    assert not resolve_config(tmp_path, FileSettings(enabled=True, url=HUB_URL)).enabled


def test_resolve_config_clamps_the_poll_interval(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KORAI_SYNC_ENABLED", "1")
    monkeypatch.setenv("KORAI_SYNC_KEY", KEY.hex())
    monkeypatch.setenv("KORAI_SYNC_URL", HUB_URL)
    monkeypatch.setenv("KORAI_SYNC_INTERVAL", "1s")
    assert resolve_config(tmp_path).interval == 5.0


def test_parse_interval_accepts_go_durations_and_bare_seconds() -> None:
    assert parse_interval("30s") == 30.0
    assert parse_interval("1m30s") == 90.0
    assert parse_interval("500ms") == 0.5
    assert parse_interval("2h") == 7200.0
    assert parse_interval("45") == 45.0
    with pytest.raises(KoraiConfigError):
        parse_interval("soon")


def test_syncer_refuses_a_disabled_config() -> None:
    with pytest.raises(KoraiConfigError):
        Syncer(SyncConfig(), MemorySessionStore())
