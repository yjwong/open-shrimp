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

An image read adds a step before 3: the claimant uploads each image's
original file, untouched, to ``POST /api/reads/{id}/originals/{image_id}``.
The JSON answer then carries only small previews, and is accepted only once
every image it names has its original staged.  Staged originals are the
caller's to move once the read returns; any the answer does not name, and all
of them when the read fails, are deleted here.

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
from open_shrimp.events.whatsapp import IMAGE_MISSING_REASONS
from open_shrimp.review.auth import (
    AuthError,
    read_json_body,
    reject_oversized_body,
)
from open_shrimp.whatsapp_api import MAX_BATCH_BYTES, _validated_handover

logger = logging.getLogger(__name__)

CLAIM_TIMEOUT_SECONDS = 30.0
RESULT_TIMEOUT_SECONDS = 90.0
# An image read also uploads up to four original files from a phone on a
# mobile link.  Still inside the three minutes Android gives the phone's
# short foreground service, counted from the push.
IMAGES_RESULT_TIMEOUT_SECONDS = 140.0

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

# One original file.  Matches the largest file the companion will read.
MAX_ORIGINAL_BYTES = 32 * 1024 * 1024

# Where originals wait between their upload and the tool that moves them.
ORIGINALS_DIR = Path(tempfile.gettempdir()) / "openshrimp_read_originals"

# A filename as the phone may name an original; anything else is dropped.
_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


@dataclass(frozen=True)
class StagedOriginal:
    """An image's untouched file, staged on the host."""

    path: Path
    mime_type: str
    name: str | None


@dataclass
class _PendingRead:
    spec: dict[str, Any]
    result: asyncio.Future[dict[str, Any]]
    claimed: asyncio.Event = field(default_factory=asyncio.Event)
    claimed_by: str | None = None
    originals: dict[str, StagedOriginal] = field(default_factory=dict)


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
    *result_timeout* defaults by op, longer for an image read.

    An image read's result carries each image's :class:`StagedOriginal`,
    which the caller then owns.
    """
    if result_timeout is None:
        result_timeout = (
            IMAGES_RESULT_TIMEOUT_SECONDS if spec["op"] == "images"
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
        _discard_unclaimed_originals(pending)
    if "error" in body:
        raise _phone_error(body)
    return body


def _discard_unclaimed_originals(pending: _PendingRead) -> None:
    """Delete every staged original the read's result does not hand on."""
    delivered = (
        pending.result.done()
        and not pending.result.cancelled()
        and pending.result.exception() is None
    )
    kept = {
        image["original"].path
        for image in (pending.result.result().get("images", []) if delivered else [])
    }
    for original in pending.originals.values():
        if original.path not in kept:
            original.path.unlink(missing_ok=True)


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


def _validated_images(
    spec: dict[str, Any],
    body: dict[str, Any],
    originals: dict[str, StagedOriginal],
) -> dict[str, Any]:
    """The images answer, each preview's base64 decoded to bytes and each
    image joined to its staged original.

    Every requested id must be answered exactly once, as an image or as a
    missing one, so the agent hears about each id it asked for, and every
    image must have its original uploaded first.  The phone re-encodes each
    preview, so anything but a JPEG under the size cap is a phone that is not
    running this contract.
    """
    images = body.get("images")
    missing = body.get("missing")
    if not isinstance(images, list) or not isinstance(missing, list):
        raise AuthError(400, "images and missing must be lists")
    requested = spec["message_ids"]
    answered: list[str] = []
    decoded: list[dict[str, Any]] = []
    for image in images:
        if not isinstance(image, dict) or not isinstance(image.get("id"), str):
            raise AuthError(400, "each image must be a mapping with a string 'id'")
        if image.get("mime_type") != "image/jpeg":
            raise AuthError(400, "images[].mime_type must be image/jpeg")
        try:
            data = base64.b64decode(image.get("data"), validate=True)
        except (TypeError, ValueError) as exc:
            raise AuthError(400, "images[].data must be base64") from exc
        if not data.startswith(_JPEG_MAGIC) or len(data) > _MAX_IMAGE_BYTES:
            raise AuthError(
                400, f"images[].data must be a JPEG of at most {_MAX_IMAGE_BYTES} bytes",
            )
        original = originals.get(image["id"])
        if original is None:
            raise AuthError(400, f"image {image['id']!r} has no uploaded original")
        answered.append(image["id"])
        decoded.append({
            "id": image["id"], "mime_type": "image/jpeg", "data": data,
            "original": original,
        })
    for item in missing:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise AuthError(400, "each missing entry must be a mapping with a string 'id'")
        if item.get("reason") not in IMAGE_MISSING_REASONS:
            raise AuthError(
                400, f"missing[].reason must be one of {sorted(IMAGE_MISSING_REASONS)}",
            )
        answered.append(item["id"])
    if sorted(answered) != sorted(requested):
        raise AuthError(400, "images and missing must answer each requested id once")
    return {
        "images": decoded,
        "missing": [{"id": m["id"], "reason": m["reason"]} for m in missing],
    }


def _validated_result(
    spec: dict[str, Any],
    body: dict[str, Any],
    originals: dict[str, StagedOriginal],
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
    if spec["op"] == "images":
        return _validated_images(spec, body, originals)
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
        result = _validated_result(pending.spec, body, pending.originals)
    except AuthError as e:
        return JSONResponse({"error": e.message}, status_code=e.status_code)
    pending.result.set_result(result)
    return JSONResponse({})


async def post_original_endpoint(request: Request) -> JSONResponse:
    """POST /api/reads/{request_id}/originals/{image_id} — one image's file.

    The body is the file's raw bytes.  Its MIME type and name ride in the
    query string, which the request signature covers; a header would not be.
    A second upload for the same id replaces the first, so a phone that lost
    the response can send it again.
    """
    try:
        reject_oversized_body(request, MAX_ORIGINAL_BYTES)
        device = await authenticate_android_request(request)
        pending = _live(request.path_params["request_id"])
        if pending.claimed_by != device["device_id"]:
            raise AuthError(409, "read request is not claimed by this device")
        image_id = request.path_params["image_id"]
        if pending.spec["op"] != "images" or image_id not in pending.spec["message_ids"]:
            raise AuthError(400, "this read did not ask for that image")
        mime_type = request.query_params.get("mime", "")
        if not mime_type.startswith("image/") or "/" in mime_type[len("image/"):]:
            raise AuthError(400, "mime must be an image/* type")
        name = request.query_params.get("name")
        if name is not None and not _SAFE_NAME.fullmatch(name):
            name = None
        # Authentication already buffered the body to hash it.
        data = await request.body()
        if not data or len(data) > MAX_ORIGINAL_BYTES:
            raise AuthError(400, f"an original is 1 to {MAX_ORIGINAL_BYTES} bytes")
    except AuthError as e:
        return JSONResponse({"error": e.message}, status_code=e.status_code)

    ORIGINALS_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    suffix = Path(name).suffix if name else (mimetypes.guess_extension(mime_type) or "")
    path = ORIGINALS_DIR / f"{secrets.token_hex(16)}{suffix}"
    await asyncio.to_thread(path.write_bytes, data)
    previous = pending.originals.get(image_id)
    pending.originals[image_id] = StagedOriginal(path=path, mime_type=mime_type, name=name)
    if previous is not None:
        previous.path.unlink(missing_ok=True)
    if pending.result.done():
        # The read ended while the file was being written.
        path.unlink(missing_ok=True)
        return JSONResponse({"error": "read request is unknown or expired"}, status_code=410)
    return JSONResponse({})


def create_read_routes() -> list[Route]:
    return [
        Route("/api/reads/{request_id}", get_read_endpoint, methods=["GET"]),
        Route("/api/reads/{request_id}", post_read_endpoint, methods=["POST"]),
        Route(
            "/api/reads/{request_id}/originals/{image_id}",
            post_original_endpoint,
            methods=["POST"],
        ),
    ]
