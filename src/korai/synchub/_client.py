"""HTTP client for the blind history-sync hub.

Python mirror of the Go SDK's ``session/synchub/client.go``. Same six routes,
same bodies, same two-credential header scheme.
"""

from __future__ import annotations

import base64
import json
from types import TracebackType
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field

from korai._errors import (
    KoraiAPIError,
    KoraiAuthError,
    KoraiBadRequestError,
    KoraiConnectionError,
    KoraiNotFoundError,
    KoraiPermissionError,
    KoraiRateLimitError,
    KoraiServerError,
    KoraiUnprocessableError,
    KoraiValidationError,
)
from korai.synchub._crypto import (
    derive_write_public_key,
    nuke_payload,
    sign_sync_request,
    sync_canonical_payload,
)

#: Cap on a single fetched ciphertext block, bounding memory against a hostile
#: or buggy hub. Whole-session blocks are small; 32 MiB is generous.
MAX_BLOCK_BYTES = 32 << 20


class ManifestEntry(BaseModel):
    """One item version advertised by the hub.

    ``tombstone`` marks a delete; ``block_hash`` is the content address of the
    item's ciphertext at that sequence.
    """

    item_id: str = ""
    block_hash: str = ""
    seq: int = 0
    byte_size: int = 0
    tombstone: bool = False


class Manifest(BaseModel):
    """A page of changed items since a cursor, plus the next cursor.

    It also carries the namespace-wide nuke marker: when ``nuked`` is true the
    hub asserts the whole namespace was ordered destroyed, and
    ``nuke_sig`` / ``nuke_pubkey`` are the holder-of-K_folder proof a client
    MUST verify before acting on it — otherwise a malicious hub could force
    every device to wipe its history.
    """

    entries: list[ManifestEntry] = Field(default_factory=list)
    next: int = 0
    nuked: bool = False
    nuke_sig: str = ""
    nuke_pubkey: str = ""


class SyncHubClient:
    """Async HTTP client for the blind sync hub.

    Every request carries two credentials, in separate headers because they
    answer different questions:

    ``X-Korai-Sync-Id``
        WHICH namespace — the opaque handle derived from K_folder, never in a
        URL path.
    ``Authorization``
        WHETHER the caller may sync — a Korai account token. The hub requires
        one (a free account suffices); without it the product still works, but
        only locally.

    They stay separate so the hub can verify the account per request and then
    discard it, leaving no account→namespace mapping anywhere. Folding the
    account into the namespace bearer would make that impossible.

    Mutating calls additionally carry an Ed25519 signature over a canonical
    payload, proving the sender holds K_folder — a bearer ``sync_id`` alone
    would let anyone who learned it forge or replay writes. The hub still sees
    only ciphertext and opaque hashes.

    Args:
        base_url: Origin of the hub; the ``/v1/sync`` prefix is appended here.
        sync_id: The namespace handle, from
            :func:`~korai.synchub.derive_sync_id`.
        key: The 32-byte content key K_folder, used to sign mutating requests.
            When ``None`` those requests go out unsigned and the hub refuses
            them — useful only for low-level transport tests.
        account_token: The Korai account bearer the hub requires.
        http: An existing :class:`httpx.AsyncClient` to send on (its transport,
            pool and mocks apply). One is created and owned here when omitted.
        timeout: Per-request timeout for the client created when ``http`` is
            omitted.
    """

    def __init__(
        self,
        base_url: str,
        sync_id: str,
        *,
        key: bytes | None = None,
        account_token: str | None = None,
        http: httpx.AsyncClient | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._base = base_url.rstrip("/") + "/v1/sync"
        self._sync_id = sync_id
        self._key = key
        self._account_token = (account_token or "").strip()
        self._owns_http = http is None
        self._http = http if http is not None else httpx.AsyncClient(timeout=timeout)

    @property
    def sync_id(self) -> str:
        """The namespace this client is bound to."""
        return self._sync_id

    async def aclose(self) -> None:
        """Close the underlying HTTP pool, if this client created it."""
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> SyncHubClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    # ── routes ─────────────────────────────────────────────────────────

    async def put_block(self, item_id: str, block_hash: str, ciphertext: bytes) -> int:
        """Upload one ciphertext block for ``item_id``; returns its sequence.

        ``block_hash`` must be ``hex(sha256(ciphertext))``; the hub is
        idempotent by it, so re-uploading the same bytes is safe.
        """
        body = {
            "item_id": item_id,
            "block_hash": block_hash,
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        }
        payload = sync_canonical_payload("PUT", self._sync_id, item_id, block_hash)
        out = await self._request("PUT", "/blocks", json_body=body, sig_payload=payload)
        return int(out.get("seq", 0)) if isinstance(out, dict) else 0

    async def manifest(self, since: int = 0, limit: int = 0) -> Manifest:
        """Fetch items changed after ``since``, up to ``limit`` entries.

        ``limit <= 0`` omits the parameter and lets the hub choose the page
        size.
        """
        params: dict[str, str] = {"since": str(since)}
        if limit > 0:
            params["limit"] = str(limit)
        out = await self._request("GET", "/manifest", params=params)
        return Manifest.model_validate(out if isinstance(out, dict) else {})

    async def get_block(self, block_hash: str) -> bytes:
        """Fetch the raw ciphertext bytes for a content hash."""
        response = await self._send("GET", "/blocks/" + quote(block_hash, safe=""))
        if response.status_code >= 400:
            self._raise_for_status(response)
        data = response.content
        if len(data) > MAX_BLOCK_BYTES:
            raise KoraiValidationError(
                f"block {block_hash} is {len(data)} bytes, over the {MAX_BLOCK_BYTES}-byte cap"
            )
        return data

    async def tombstone(self, item_id: str) -> int:
        """Record a delete for ``item_id``; returns its sequence."""
        payload = sync_canonical_payload("TOMBSTONE", self._sync_id, item_id)
        out = await self._request(
            "POST", "/tombstone", json_body={"item_id": item_id}, sig_payload=payload
        )
        return int(out.get("seq", 0)) if isinstance(out, dict) else 0

    async def wipe_remote(self) -> None:
        """Delete the entire namespace on the hub: every block and tombstone.

        Idempotent — a second call, or a call against an already-empty
        namespace, still succeeds. It backs the duress wipe's remote-purge
        step; callers treat a network failure as non-fatal because the local
        crypto-shred already makes the ciphertext unreadable.
        """
        payload = sync_canonical_payload("DELETE", self._sync_id)
        await self._request("DELETE", "", sig_payload=payload, expect_body=False)

    async def post_nuke(self) -> None:
        """Mark the whole namespace fleet-wide nuked.

        Signs the canonical NUKE marker with the derived write key, so the hub
        — and every peer that later pulls the manifest — can prove the wipe was
        ordered by a holder of K_folder rather than forged by the hub. Like
        :meth:`wipe_remote` it is best-effort: a caller shreds K_folder locally
        straight after, which already renders the ciphertext unreadable.
        """
        await self._request(
            "POST", "/nuke", sig_payload=nuke_payload(self._sync_id), expect_body=False
        )

    # ── transport ──────────────────────────────────────────────────────

    def _sig_headers(self, payload: str) -> dict[str, str]:
        """Ed25519 write-signature headers for ``payload``.

        Empty when no content key is configured (unsigned transport, which the
        hub rejects — see the class doc).
        """
        if not self._key:
            return {}
        return {
            "X-Korai-Sync-Pubkey": derive_write_public_key(self._key),
            "X-Korai-Sync-Sig": sign_sync_request(self._key, payload),
        }

    async def _send(
        self,
        method: str,
        path: str,
        *,
        json_body: Any | None = None,
        params: dict[str, str] | None = None,
        sig_payload: str | None = None,
    ) -> httpx.Response:
        """Issue one request carrying both credentials plus any signature.

        See the class doc for why the namespace and the account travel in
        separate headers.
        """
        headers = {"X-Korai-Sync-Id": self._sync_id}
        if self._account_token:
            headers["Authorization"] = f"Bearer {self._account_token}"
        if sig_payload is not None:
            headers.update(self._sig_headers(sig_payload))
        try:
            return await self._http.request(
                method,
                self._base + path,
                json=json_body,
                params=params,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise KoraiConnectionError(
                status_code=0, message=f"network error: {exc}", body=None
            ) from exc

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any | None = None,
        params: dict[str, str] | None = None,
        sig_payload: str | None = None,
        expect_body: bool = True,
    ) -> Any:
        """Send a JSON request and return the decoded body (``None`` when the
        route answers with an empty body)."""
        response = await self._send(
            method, path, json_body=json_body, params=params, sig_payload=sig_payload
        )
        if response.status_code >= 400:
            self._raise_for_status(response)
        if not expect_body or not response.content:
            return None
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            raise KoraiAPIError(
                status_code=response.status_code,
                body=response.text,
                message=f"hub returned a non-JSON body for {method} {path}: {exc}",
            ) from exc

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Convert a 4xx/5xx hub response into the SDK's typed exception."""
        body: Any
        try:
            body = response.json()
        except json.JSONDecodeError:
            # Bound the snippet: an error body is context, not a payload.
            body = response.text[:512]
        status = response.status_code
        cls: type[KoraiAPIError]
        if status == 400:
            cls = KoraiBadRequestError
        elif status == 401:
            cls = KoraiAuthError
        elif status == 403:
            cls = KoraiPermissionError
        elif status == 404:
            cls = KoraiNotFoundError
        elif status == 422:
            cls = KoraiUnprocessableError
        elif status == 429:
            cls = KoraiRateLimitError
        elif status >= 500:
            cls = KoraiServerError
        else:
            cls = KoraiAPIError
        raise cls(status_code=status, body=body)


__all__ = ["MAX_BLOCK_BYTES", "Manifest", "ManifestEntry", "SyncHubClient"]
