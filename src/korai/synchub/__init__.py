"""Cross-device history sync through the blind hub.

Python port of the Go SDK's ``session/synchub`` package. It replicates
canonical :class:`~korai.session.Session` records between a user's devices by
shipping each conversation to the hub as one opaque, client-side encrypted
block and merging other devices' blocks back into the local store. The hub
holds only ciphertext addressed by an opaque namespace handle (``sync_id``); it
never receives the content key, so it cannot read a conversation, and it cannot
forge a write because every mutating call is Ed25519-signed by a key derived
from that same content key.

Everything on the wire is byte-compatible with the Go SDK and the browser
client: the same ``sync_id`` derivation, the same AES-256-GCM framing, the same
canonical signing payloads. A session written by any surface decrypts in the
others.

Sync is OFF by default. :func:`resolve_config` returns a disabled config unless
``KORAI_SYNC_ENABLED`` (or a settings block) turns it on AND a content key and
hub URL are present, and :func:`new_syncer` then returns ``None``, so a caller
can wire it unconditionally.

Storage is the caller's: the syncer talks to a :class:`SessionStore`
:class:`~typing.Protocol` (list / load / save / delete), so any persistence
plugs in. :class:`MemorySessionStore` is a working reference implementation.

Install the crypto primitives with the extra::

    pip install 'korai[sync]'

Example::

    from korai.synchub import MemorySessionStore, new_syncer, resolve_config

    config = resolve_config(account_token=await client.auth.access_token())
    syncer = new_syncer(config, MemorySessionStore())
    if syncer is not None:
        await syncer.sync()          # one push + one pull
        # or: asyncio.create_task(syncer.run())   for the background loop

The two credentials every hub request carries — the namespace handle in
``X-Korai-Sync-Id`` and the Korai account bearer in ``Authorization`` — stay in
separate headers on purpose; see :class:`SyncHubClient`.
"""

from korai.synchub._client import (
    MAX_BLOCK_BYTES,
    Manifest,
    ManifestEntry,
    SyncHubClient,
)
from korai.synchub._config import (
    DEFAULT_INTERVAL,
    MIN_INTERVAL,
    FileSettings,
    SyncConfig,
    parse_interval,
    resolve_config,
)
from korai.synchub._crypto import (
    CONTENT_KEY_LEN,
    ENCRYPTING_CODEC_NAME,
    EncryptingCodec,
    decode_content_key,
    derive_sync_id,
    derive_write_public_key,
    hash_ciphertext,
    load_content_key,
    nuke_payload,
    sign_sync_request,
    sync_canonical_payload,
    verify_sync_signature,
)
from korai.synchub._store import (
    MemorySessionStore,
    SessionNotFoundError,
    SessionStore,
)
from korai.synchub._syncer import (
    MANIFEST_LIMIT,
    SIZE_BUCKETS,
    CursorStore,
    FileCursorStore,
    MemoryCursorStore,
    NamespaceNukedError,
    NukeCallback,
    Syncer,
    SyncError,
    new_syncer,
    pad_to_bucket,
)

__all__ = [
    "CONTENT_KEY_LEN",
    "DEFAULT_INTERVAL",
    "ENCRYPTING_CODEC_NAME",
    "MANIFEST_LIMIT",
    "MAX_BLOCK_BYTES",
    "MIN_INTERVAL",
    "SIZE_BUCKETS",
    "CursorStore",
    "EncryptingCodec",
    "FileCursorStore",
    "FileSettings",
    "Manifest",
    "ManifestEntry",
    "MemoryCursorStore",
    "MemorySessionStore",
    "NamespaceNukedError",
    "NukeCallback",
    "SessionNotFoundError",
    "SessionStore",
    "SyncConfig",
    "SyncError",
    "SyncHubClient",
    "Syncer",
    "decode_content_key",
    "derive_sync_id",
    "derive_write_public_key",
    "hash_ciphertext",
    "load_content_key",
    "new_syncer",
    "nuke_payload",
    "pad_to_bucket",
    "parse_interval",
    "resolve_config",
    "sign_sync_request",
    "sync_canonical_payload",
    "verify_sync_signature",
]
