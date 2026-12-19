"""The phone round trip behind an on-demand conversation read.

A read exists only while a tool call waits on it, so requests live in memory:
``request_id -> _PendingRead``.  A bot restart ends the waiting turn too, so
there is nothing to persist.

One read, end to end:

1. :func:`request_read` registers the spec and sends a high-priority FCM data
   message ``{type: "conversation_read", request_id}`` to every active push
   device.  The payload carries the id alone, so chat names and JIDs never
   transit Google.
2. ``GET /api/reads/{id}`` (device-signed) returns the spec and claims the
   request for that device.  The first claim wins; another device gets 409.
3. ``POST /api/reads/{id}`` from the claimant carries the result or
   ``{error: ...}`` and resolves the waiting call.

An attachment read adds a step before 3: the claimant uploads each file,
untouched, to ``POST /api/reads/{id}/attachments/{message_id}`` in parts of
at most ``MAX_PART_BYTES``.  Each part is its own signed request, so neither
side holds more than a part in memory and a part that fails is sent again
from its offset.  The JSON answer then carries only image previews, and is
accepted only once every file it names is staged in full.  Staged files are
the caller's to move once the read returns; any the answer does not name, and
all of them when the read fails, are deleted here.

Two deadlines, and they expire separately.  The claim deadline runs from
creation to the GET, so a phone that is off fails in seconds.  The result
deadline runs from the claim to the POST and is sized for a cold snapshot of
the WhatsApp store.  A request past either deadline is gone, and the phone
gets 410 for it.

This lives beside the other companion-facing surfaces rather than in
``events/``, which owns adapters and holds no transport dependency; the
adapter reaches it through the ``ReadChannel`` it was built with.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import mimetypes
import re
import secrets
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiosqlite
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from open_shrimp.android_companion import (
    authenticate_android_request,
    list_active_android_push_devices,
)
from open_shrimp.events.base import ReadUnavailable
from open_shrimp.events.whatsapp import (
    ATTACHMENT_MISSING_REASONS,
    MAX_ATTACHMENT_BYTES,
)
from open_shrimp.review.auth import (
    AuthError,
    read_json_body,
    reject_oversized_body,
)
from open_shrimp.whatsapp_api import MAX_BATCH_BYTES, _validated_handover

logger = logging.getLogger(__name__)

CLAIM_TIMEOUT_SECONDS = 30.0
RESULT_TIMEOUT_SECONDS = 90.0
# An attachment read also uploads up to four files from a phone on a mobile
# link.  Still inside the three minutes Android gives the phone's short
# foreground service, counted from the push.
ATTACHMENTS_RESULT_TIMEOUT_SECONDS = 140.0

# What the phone may answer instead of a result, and what the agent is told.
_PHONE_ERRORS: dict[str, str] = {
    "not_allowed": "The phone's read allowlist refused this request.",
    "unavailable": "The phone could not read its message store.",
    "not_found": "The phone has no such conversation.",
}
_MAX_DETAIL_CHARS = 300

# The phone caps each re-encoded image at 512 KB; this only bounds what one
# malformed answer may hand the agent.
_MAX_IMAGE_BYTES = 1024 * 1024
_JPEG_MAGIC = b"\xff\xd8\xff"

# One part of an attachment upload.  Small enough to buffer for the
# signature check, and far under the request size a tunnel in front of the
# server will pass.
MAX_PART_BYTES = 8 * 1024 * 1024

# Where attachments wait between their upload and the tool that moves them.
STAGING_DIR = Path(tempfile.gettempdir()) / "openshrimp_read_attachments"

# A filename as the phone may name a file; anything else is dropped.
_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ ()-]{0,127}")
_MIME_TYPE = re.compile(r"[a-z]+/[A-Za-z0-9][A-Za-z0-9.+_-]{0,126}")


@dataclass
class StagedAttachment:
    """A message's file as far as its parts have arrived, staged on the host.

    ``received`` counts the bytes written from the start of the file; the
    upload is whole once it reaches ``size``.
    """

    path: Path
    mime_type: str
    name: str | None
    size: int
    received: int = 0


@dataclass
class _PendingRead:
    spec: dict[str, Any]
    result: asyncio.Future[dict[str, Any]]
    claimed: asyncio.Event = field(default_factory=asyncio.Event)
    claimed_by: str | None = None
    attachments: dict[str, StagedAttachment] = field(default_factory=dict)


_pending: dict[str, _PendingRead] = {}


def _phone_error(body: dict[str, Any]) -> ReadUnavailable:
    reason = _PHONE_ERRORS[body["error"]]
    detail = body.get("detail")
    if detail:
        reason = f"{reason} ({detail})"
    return ReadUnavailable(reason)


async def _push_to_devices(
    db: aiosqlite.Connection, push_sender: Any, request_id: str,
) -> None:
    """Wake every active push device; raise ``ReadUnavailable`` if none took it."""
    devices = await list_active_android_push_devices(db)
    if not devices:
        raise ReadUnavailable(
            "No paired phone has push registered, so nothing can answer reads."
        )
    statuses: list[str] = []
    for device in devices:
        try:
            delivery = await push_sender.send_read_request(
                device=device, request_id=request_id,
            )
        except Exception:
            logger.warning(
                "Read request push to device %s failed",
                device.get("device_id"), exc_info=True,
            )
            statuses.append("failed")
            continue
        statuses.append(delivery.status)
    if "sent" in statuses:
        return
    if all(status == "not_configured" for status in statuses):
        raise ReadUnavailable(
            "Push is not configured on this server (android_companion FCM "
            "settings), so the phone cannot be woken."
        )
    raise ReadUnavailable(
        f"The push to the phone failed ({', '.join(sorted(set(statuses)))})."
    )


async def request_read(
    spec: dict[str, Any],
    *,
    db: aiosqlite.Connection,
    push_sender: Any,
    claim_timeout: float = CLAIM_TIMEOUT_SECONDS,
    result_timeout: float | None = None,
) -> dict[str, Any]:
    """Send *spec* to the phone and return its validated result body.

    Raises ``ReadUnavailable`` for every failure: no device, push not
    configured or rejected, no claim inside *claim_timeout*, no result inside
    *result_timeout* of the claim, or an error answer from the phone.
    *result_timeout* defaults by op, longer for an attachment read.

    An attachment read's result carries each file's
    :class:`StagedAttachment`, which the caller then owns.
    """
    if result_timeout is None:
        result_timeout = (
            ATTACHMENTS_RESULT_TIMEOUT_SECONDS if spec["op"] == "attachments"
            else RESULT_TIMEOUT_SECONDS
        )
    loop = asyncio.get_running_loop()
    request_id = secrets.token_urlsafe(24)
    pending = _PendingRead(spec=spec, result=loop.create_future())
    _pending[request_id] = pending
    created = loop.time()
    try:
        await _push_to_devices(db, push_sender, request_id)
        remaining = claim_timeout - (loop.time() - created)
        try:
            await asyncio.wait_for(pending.claimed.wait(), max(remaining, 0))
        except TimeoutError:
            raise ReadUnavailable(
                f"No phone picked up the request within {claim_timeout:g} s. "
                "It may be off or offline."
            ) from None
        try:
            body = await asyncio.wait_for(
                asyncio.shield(pending.result), result_timeout,
            )
        except TimeoutError:
            raise ReadUnavailable(
                f"The phone took the request but sent no answer within "
                f"{result_timeout:g} s."
            ) from None
    finally:
        _pending.pop(request_id, None)
        if not pending.result.done():
            pending.result.cancel()
        _discard_unclaimed_attachments(pending)
    if "error" in body:
        raise _phone_error(body)
    return body


def _discard_unclaimed_attachments(pending: _PendingRead) -> None:
    """Delete every staged file the read's result does not hand on."""
    delivered = (
        pending.result.done()
        and not pending.result.cancelled()
        and pending.result.exception() is None
    )
    kept = {
        item["file"].path
        for item in (pending.result.result().get("files", []) if delivered else [])
    }
    for staged in pending.attachments.values():
        if staged.path not in kept:
            staged.path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Result validation
# ---------------------------------------------------------------------------


def _validated_error(body: dict[str, Any]) -> dict[str, Any]:
    code = body.get("error")
    if code not in _PHONE_ERRORS:
        raise AuthError(400, f"error must be one of {sorted(_PHONE_ERRORS)}")
    detail = body.get("detail")
    if detail is not None and not isinstance(detail, str):
        raise AuthError(400, "detail must be a string")
    return {"error": code, "detail": (detail or "")[:_MAX_DETAIL_CHARS] or None}


def _optional_str(chat: dict, key: str) -> None:
    if chat.get(key) is not None and not isinstance(chat[key], str):
        raise AuthError(400, f"chats[].{key} must be a string or null")


def _validated_list(spec: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    chats = body.get("chats")
    if not isinstance(chats, list):
        raise AuthError(400, "chats must be a list")
    if len(chats) > spec["limit"]:
        raise AuthError(400, f"chats exceeds the requested limit of {spec['limit']}")
    for chat in chats:
        if not isinstance(chat, dict):
            raise AuthError(400, "each chat must be a mapping")
        jid = chat.get("jid")
        if not isinstance(jid, str) or "@" not in jid:
            raise AuthError(400, "chats[].jid must be a JID string")
        _optional_str(chat, "name")
        _optional_str(chat, "phone")
        last = chat.get("last_activity")
        if not isinstance(last, int) or isinstance(last, bool):
            raise AuthError(400, "chats[].last_activity must be epoch milliseconds")
        if not isinstance(chat.get("archived"), bool):
            raise AuthError(400, "chats[].archived must be a boolean")
    omitted = body.get("omitted")
    if not isinstance(omitted, int) or isinstance(omitted, bool) or omitted < 0:
        raise AuthError(400, "omitted must be a non-negative integer")
    return {"chats": chats, "omitted": omitted}


def _decoded_preview(preview: object) -> bytes | None:
    """A file's preview as JPEG bytes, or None when it has none."""
    if preview is None:
        return None
    if not isinstance(preview, dict) or preview.get("mime_type") != "image/jpeg":
        raise AuthError(400, "files[].preview must be null or an image/jpeg mapping")
    try:
        data = base64.b64decode(preview.get("data"), validate=True)
    except (TypeError, ValueError) as exc:
        raise AuthError(400, "files[].preview.data must be base64") from exc
    if not data.startswith(_JPEG_MAGIC) or len(data) > _MAX_IMAGE_BYTES:
        raise AuthError(
            400,
            f"files[].preview.data must be a JPEG of at most {_MAX_IMAGE_BYTES} bytes",
        )
    return data


def _validated_attachments(
    spec: dict[str, Any],
    body: dict[str, Any],
    attachments: dict[str, StagedAttachment],
) -> dict[str, Any]:
    """The attachments answer, each file joined to its staged upload and
    each preview's base64 decoded to bytes.

    Every requested id must be answered exactly once, as a file or as a
    missing one, so the agent hears about each id it asked for, and every
    file must be uploaded in full first.  The phone re-encodes each preview,
    so anything but a JPEG under the size cap is a phone that is not running
    this contract.
    """
    files = body.get("files")
    missing = body.get("missing")
    if not isinstance(files, list) or not isinstance(missing, list):
        raise AuthError(400, "files and missing must be lists")
    requested = spec["message_ids"]
    answered: list[str] = []
    decoded: list[dict[str, Any]] = []
    for item in files:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise AuthError(400, "each file must be a mapping with a string 'id'")
        staged = attachments.get(item["id"])
        if staged is None or staged.received != staged.size:
            raise AuthError(400, f"file {item['id']!r} is not uploaded in full")
        answered.append(item["id"])
        decoded.append({
            "id": item["id"],
            "file": staged,
            "preview": _decoded_preview(item.get("preview")),
        })
    for item in missing:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise AuthError(400, "each missing entry must be a mapping with a string 'id'")
        if item.get("reason") not in ATTACHMENT_MISSING_REASONS:
            raise AuthError(
                400,
                f"missing[].reason must be one of {sorted(ATTACHMENT_MISSING_REASONS)}",
            )
        answered.append(item["id"])
    if sorted(answered) != sorted(requested):
        raise AuthError(400, "files and missing must answer each requested id once")
    return {
        "files": decoded,
        "missing": [{"id": m["id"], "reason": m["reason"]} for m in missing],
    }


def _validated_result(
    spec: dict[str, Any],
    body: dict[str, Any],
    attachments: dict[str, StagedAttachment],
) -> dict[str, Any]:
    """The result in *body* for *spec*, or raise ``AuthError`` saying why not.

    A read's ``chat.jid`` is not compared with the requested id.  The phone
    answers with the chat's LID resolved through ``jid_map``, the identity its
    rows are attributed to, so a LID chat would never match the raw JID the
    listing handed out; and the signed phone is the party the allowlist trusts
    anyway, so the comparison would bind nothing it could not already set.
    """
    if "error" in body:
        return _validated_error(body)
    if spec["op"] == "list":
        return _validated_list(spec, body)
    if spec["op"] == "attachments":
        return _validated_attachments(spec, body, attachments)
    return _validated_handover(body)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _live(request_id: str) -> _PendingRead:
    pending = _pending.get(request_id)
    if pending is None or pending.result.done():
        raise AuthError(410, "read request is unknown or expired")
    return pending


async def get_read_endpoint(request: Request) -> JSONResponse:
    """GET /api/reads/{request_id} — claim the request and return its spec.

    Idempotent for the claimant, so a phone that lost the response can ask
    again.
    """
    try:
        device = await authenticate_android_request(request)
        request_id = request.path_params["request_id"]
        pending = _live(request_id)
        device_id = device["device_id"]
        if pending.claimed_by is None:
            pending.claimed_by = device_id
            pending.claimed.set()
        elif pending.claimed_by != device_id:
            raise AuthError(409, "read request was claimed by another device")
    except AuthError as e:
        return JSONResponse({"error": e.message}, status_code=e.status_code)
    return JSONResponse({"request_id": request_id, **pending.spec})


async def post_read_endpoint(request: Request) -> JSONResponse:
    """POST /api/reads/{request_id} — the claimant's result or error."""
    try:
        reject_oversized_body(request, MAX_BATCH_BYTES)
        device = await authenticate_android_request(request)
        pending = _live(request.path_params["request_id"])
        if pending.claimed_by != device["device_id"]:
            raise AuthError(409, "read request is not claimed by this device")
        body = await read_json_body(request)
        result = _validated_result(pending.spec, body, pending.attachments)
    except AuthError as e:
        return JSONResponse({"error": e.message}, status_code=e.status_code)
    pending.result.set_result(result)
    return JSONResponse({})


def _query_int(request: Request, key: str) -> int:
    raw = request.query_params.get(key, "")
    if not raw.isdigit():
        raise AuthError(400, f"{key} must be a non-negative integer")
    return int(raw)


def _write_part(path: Path, offset: int, data: bytes) -> None:
    """Write *data* at *offset* and cut the file there, so a part sent again
    replaces what it wrote the first time."""
    with path.open("r+b") as f:
        f.seek(offset)
        f.write(data)
        f.truncate()


def _staged_for_part(
    request: Request, pending: _PendingRead, message_id: str, offset: int,
) -> StagedAttachment:
    """The staging a part at *offset* writes into.

    The part at offset 0 starts the file afresh, replacing any earlier
    upload of it, and is the one that names its type, name and size.  A
    later part continues it: its offset may repeat bytes already written,
    which is how a phone that lost a response sends that part again, but it
    may not leave a gap.
    """
    if offset == 0:
        size = _query_int(request, "size")
        if not 1 <= size <= MAX_ATTACHMENT_BYTES:
            raise AuthError(400, f"size must be 1 to {MAX_ATTACHMENT_BYTES} bytes")
        mime_type = request.query_params.get("mime", "")
        if not _MIME_TYPE.fullmatch(mime_type):
            raise AuthError(400, "mime must be a type/subtype MIME type")
        name = request.query_params.get("name")
        if name is not None and not _SAFE_NAME.fullmatch(name):
            name = None
        STAGING_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        suffix = Path(name).suffix if name else (mimetypes.guess_extension(mime_type) or "")
        path = STAGING_DIR / f"{secrets.token_hex(16)}{suffix}"
        path.touch(mode=0o600)
        previous = pending.attachments.get(message_id)
        pending.attachments[message_id] = StagedAttachment(
            path=path, mime_type=mime_type, name=name, size=size,
        )
        if previous is not None:
            previous.path.unlink(missing_ok=True)
        return pending.attachments[message_id]
    staged = pending.attachments.get(message_id)
    if staged is None or offset > staged.received:
        received = 0 if staged is None else staged.received
        raise AuthError(400, f"a part may start at most at byte {received}")
    return staged


async def post_attachment_part_endpoint(request: Request) -> JSONResponse:
    """POST /api/reads/{request_id}/attachments/{message_id} — one part of a file.

    The body is the part's raw bytes, written at the ``offset`` the query
    string names.  The first part's query also carries the file's ``size``,
    ``mime`` and ``name``.  All of it rides in the query string, which the
    request signature covers; a header would not be.
    """
    try:
        reject_oversized_body(request, MAX_PART_BYTES)
        device = await authenticate_android_request(request)
        pending = _live(request.path_params["request_id"])
        if pending.claimed_by != device["device_id"]:
            raise AuthError(409, "read request is not claimed by this device")
        message_id = request.path_params["message_id"]
        if (
            pending.spec["op"] != "attachments"
            or message_id not in pending.spec["message_ids"]
        ):
            raise AuthError(400, "this read did not ask for that message")
        offset = _query_int(request, "offset")
        # Authentication already buffered the body to hash it.
        data = await request.body()
        if not 1 <= len(data) <= MAX_PART_BYTES:
            raise AuthError(400, f"a part is 1 to {MAX_PART_BYTES} bytes")
        staged = _staged_for_part(request, pending, message_id, offset)
        if offset + len(data) > staged.size:
            raise AuthError(400, f"the part runs past the file's {staged.size} bytes")
    except AuthError as e:
        return JSONResponse({"error": e.message}, status_code=e.status_code)

    try:
        await asyncio.to_thread(_write_part, staged.path, offset, data)
    except FileNotFoundError:
        # The read ended and its staging was deleted before the write began.
        return JSONResponse({"error": "read request is unknown or expired"}, status_code=410)
    staged.received = offset + len(data)
    if pending.result.done():
        # The read ended while the part was being written.
        staged.path.unlink(missing_ok=True)
        return JSONResponse({"error": "read request is unknown or expired"}, status_code=410)
    return JSONResponse({"received": staged.received})


def create_read_routes() -> list[Route]:
    return [
        Route("/api/reads/{request_id}", get_read_endpoint, methods=["GET"]),
        Route("/api/reads/{request_id}", post_read_endpoint, methods=["POST"]),
        Route(
            "/api/reads/{request_id}/attachments/{message_id}",
            post_attachment_part_endpoint,
            methods=["POST"],
        ),
    ]
