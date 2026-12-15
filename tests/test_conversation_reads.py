"""Tests for the phone round trip behind an on-demand conversation read.

The registry, the two signed routes and the FCM fan-out.  Routes are driven
through an in-loop ASGI client, because the waiting ``request_read`` and the
route that resolves it must share one event loop, as they do in the bot.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric import ec

from tests.android_signing import android_headers, public_key_b64

from open_shrimp import conversation_reads
from open_shrimp.android_push import FcmPushSender, PushDeliveryResult
from open_shrimp.config import (
    Config,
    ContextConfig,
    ReviewConfig,
    TelegramConfig,
)
from open_shrimp.conversation_reads import request_read
from open_shrimp.db import init_db
from open_shrimp.events.base import ReadUnavailable
from open_shrimp.review.api import create_review_app

BOT_TOKEN = "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"
MUM = "6591234567@s.whatsapp.net"

LIST_SPEC = {
    "source": "whatsapp",
    "op": "list",
    "query": "Mum",
    "conversation_id": None,
    "after": None,
    "limit": 2,
}
READ_SPEC = {
    "source": "whatsapp",
    "op": "read",
    "query": None,
    "conversation_id": MUM,
    "after": 1764432000000,
    "limit": 50,
}
LIST_RESULT = {
    "chats": [
        {
            "jid": MUM,
            "name": "Mum",
            "phone": "6591234567",
            "last_activity": 1764500000000,
            "archived": False,
        }
    ],
    "omitted": 0,
}
READ_RESULT = {
    "chat": {"jid": MUM, "name": "Mum", "subject": None, "archived": False},
    "messages": [
        {"id": 7, "from_me": False, "timestamp": 1764500000000,
         "message_type": 0, "text": "Saturday lunch?"},
    ],
    "truncated": False,
}


class _Push:
    """A push sender that records every wake-up it was asked to send."""

    def __init__(self, status: str = "sent") -> None:
        self.status = status
        self.sent: list[tuple[str, str]] = []

    async def send_read_request(self, *, device: dict, request_id: str):
        self.sent.append((device["device_id"], request_id))
        return PushDeliveryResult(status=self.status)


class _Phone:
    """One paired device that signs its requests to the read routes."""

    def __init__(self, client: httpx.AsyncClient, device_id: str) -> None:
        self.client = client
        self.device_id = device_id
        self.key = ec.generate_private_key(ec.SECP256R1())
        self._nonce = 0

    def _headers(self, method: str, path: str, body: bytes) -> dict[str, str]:
        self._nonce += 1
        return android_headers(
            self.key,
            device_id=self.device_id,
            path=path,
            body=body,
            method=method,
            nonce=f"{self.device_id}-{self._nonce}",
        )

    async def get(self, request_id: str) -> httpx.Response:
        path = f"/api/reads/{request_id}"
        return await self.client.get(path, headers=self._headers("GET", path, b""))

    async def upload(
        self, request_id: str, image_id: str, data: bytes,
        mime: str = "image/jpeg", name: str | None = "IMG-20261201-WA0004.jpg",
    ) -> httpx.Response:
        path = f"/api/reads/{request_id}/originals/{image_id}?mime={mime}"
        if name is not None:
            path += f"&name={name}"
        return await self.client.post(
            path,
            content=data,
            headers={"content-type": mime, **self._headers("POST", path, data)},
        )

    async def post(self, request_id: str, body: Any) -> httpx.Response:
        path = f"/api/reads/{request_id}"
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return await self.client.post(
            path,
            content=raw,
            headers={
                "content-type": "application/json",
                **self._headers("POST", path, raw),
            },
        )


def _config() -> Config:
    return Config(
        telegram=TelegramConfig(token=BOT_TOKEN),
        allowed_users=[111222333],
        contexts={
            "default": ContextConfig(
                directory="/tmp/test-repo",
                description="Test context",
                allowed_tools=[],
            ),
        },
        default_context="default",
        review=ReviewConfig(host="127.0.0.1", port=8080),
    )


async def _pair(db, phone: _Phone) -> None:
    from open_shrimp.android_companion import create_pairing_code, pair_android_device

    code = await create_pairing_code(db)
    await pair_android_device(
        db,
        code=code["code"],
        device_id=phone.device_id,
        display_name=phone.device_id,
        public_key=public_key_b64(phone.key),
        push_provider="fcm",
        push_token=f"token-{phone.device_id}",
    )


@pytest_asyncio.fixture
async def rig(tmp_path: Path):
    """A review app with two paired, push-registered phones."""
    db = await init_db(tmp_path / "openshrimp.sqlite3")
    app = create_review_app(_config(), db)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    )
    pixel = _Phone(client, "pixel")
    tablet = _Phone(client, "tablet")
    await _pair(db, pixel)
    await _pair(db, tablet)
    # Pairing a device retires the others; a second active phone is what a
    # claim race needs.
    await db.execute("UPDATE android_companion_devices SET active = 1")
    await db.commit()
    yield SimpleNamespace(db=db, pixel=pixel, tablet=tablet, push=_Push())
    await client.aclose()
    await db.close()
    conversation_reads._pending.clear()


async def _started(rig, spec: dict, **timeouts: float) -> tuple[asyncio.Task, str]:
    """Start a read and return it with the request id the phone was sent."""
    task = asyncio.create_task(
        request_read(spec, db=rig.db, push_sender=rig.push, **timeouts)
    )
    for _ in range(200):
        if rig.push.sent:
            return task, rig.push.sent[0][1]
        await asyncio.sleep(0.005)
    raise AssertionError("no push was sent")


# --- the round trip ----------------------------------------------------------


@pytest.mark.asyncio
async def test_list_round_trip_returns_the_phone_answer(rig):
    task, request_id = await _started(rig, LIST_SPEC)

    got = await rig.pixel.get(request_id)
    assert got.status_code == 200
    assert got.json() == {"request_id": request_id, **LIST_SPEC}

    posted = await rig.pixel.post(request_id, LIST_RESULT)
    assert posted.status_code == 200
    assert posted.json() == {}
    assert await task == LIST_RESULT
    assert conversation_reads._pending == {}


@pytest.mark.asyncio
async def test_read_round_trip_returns_the_transcript_rows(rig):
    task, request_id = await _started(rig, READ_SPEC)
    assert (await rig.pixel.get(request_id)).status_code == 200
    assert (await rig.pixel.post(request_id, READ_RESULT)).status_code == 200
    result = await task
    assert result["chat"]["jid"] == MUM
    assert result["messages"][0]["text"] == "Saturday lunch?"


@pytest.mark.asyncio
async def test_read_of_a_lid_chat_accepts_the_resolved_jid(rig):
    lid_spec = {**READ_SPEC, "conversation_id": "123456789012345@lid"}
    task, request_id = await _started(rig, lid_spec)
    assert (await rig.pixel.get(request_id)).status_code == 200
    assert (await rig.pixel.post(request_id, READ_RESULT)).status_code == 200
    assert (await task)["chat"]["jid"] == MUM


@pytest.mark.asyncio
async def test_every_active_device_is_woken_with_one_unguessable_id(rig):
    task, request_id = await _started(rig, LIST_SPEC, claim_timeout=0.05)
    with pytest.raises(ReadUnavailable):
        await task
    assert sorted(device for device, _ in rig.push.sent) == ["pixel", "tablet"]
    assert {rid for _, rid in rig.push.sent} == {request_id}
    assert len(request_id) >= 32


@pytest.mark.asyncio
async def test_phone_error_becomes_read_unavailable(rig):
    task, request_id = await _started(rig, READ_SPEC)
    await rig.pixel.get(request_id)
    posted = await rig.pixel.post(
        request_id, {"error": "not_allowed", "detail": "chat is on the deny list"},
    )
    assert posted.status_code == 200
    with pytest.raises(ReadUnavailable) as exc:
        await task
    assert "allowlist" in exc.value.reason
    assert "deny list" in exc.value.reason


# --- deadlines ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_claim_deadline_fails_fast_when_no_phone_answers(rig):
    task, request_id = await _started(
        rig, LIST_SPEC, claim_timeout=0.05, result_timeout=30,
    )
    with pytest.raises(ReadUnavailable) as exc:
        await asyncio.wait_for(task, 2)
    assert "picked up" in exc.value.reason
    # Gone from the registry, so a late phone gets 410.
    assert (await rig.pixel.get(request_id)).status_code == 410


@pytest.mark.asyncio
async def test_claim_stops_the_claim_clock(rig):
    """A phone that claims in time may answer after the claim deadline."""
    task, request_id = await _started(
        rig, LIST_SPEC, claim_timeout=0.1, result_timeout=5,
    )
    assert (await rig.pixel.get(request_id)).status_code == 200
    await asyncio.sleep(0.3)  # three claim deadlines
    assert not task.done()
    assert (await rig.pixel.post(request_id, LIST_RESULT)).status_code == 200
    assert await task == LIST_RESULT


@pytest.mark.asyncio
async def test_result_deadline_runs_from_the_claim(rig):
    task, request_id = await _started(
        rig, LIST_SPEC, claim_timeout=5, result_timeout=0.05,
    )
    assert (await rig.pixel.get(request_id)).status_code == 200
    with pytest.raises(ReadUnavailable) as exc:
        await asyncio.wait_for(task, 2)
    assert "no answer" in exc.value.reason
    assert (await rig.pixel.post(request_id, LIST_RESULT)).status_code == 410


# --- claims --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claimant_may_fetch_the_spec_again(rig):
    task, request_id = await _started(rig, LIST_SPEC)
    first = await rig.pixel.get(request_id)
    second = await rig.pixel.get(request_id)
    assert second.status_code == 200
    assert second.json() == first.json()
    task.cancel()


@pytest.mark.asyncio
async def test_first_claim_wins_and_a_second_device_gets_409(rig):
    task, request_id = await _started(rig, LIST_SPEC)
    assert (await rig.tablet.get(request_id)).status_code == 200
    assert (await rig.pixel.get(request_id)).status_code == 409
    # Nor may the loser answer.
    assert (await rig.pixel.post(request_id, LIST_RESULT)).status_code == 409
    assert (await rig.tablet.post(request_id, LIST_RESULT)).status_code == 200
    assert await task == LIST_RESULT


@pytest.mark.asyncio
async def test_answer_before_claim_is_409(rig):
    task, request_id = await _started(rig, LIST_SPEC)
    assert (await rig.pixel.post(request_id, LIST_RESULT)).status_code == 409
    task.cancel()


@pytest.mark.asyncio
async def test_unknown_request_is_410(rig):
    assert (await rig.pixel.get("no-such-request")).status_code == 410
    assert (await rig.pixel.post("no-such-request", LIST_RESULT)).status_code == 410


@pytest.mark.asyncio
async def test_unsigned_get_is_refused(rig):
    task, request_id = await _started(rig, LIST_SPEC)
    response = await rig.pixel.client.get(f"/api/reads/{request_id}")
    assert response.status_code == 401
    task.cancel()


# --- malformed answers ---------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "body"),
    [
        (LIST_SPEC, {"chats": "nope", "omitted": 0}),
        (LIST_SPEC, {"chats": [{"jid": "nope"}], "omitted": 0}),
        (LIST_SPEC, {**LIST_RESULT, "omitted": -1}),
        (
            LIST_SPEC,
            {"chats": [LIST_RESULT["chats"][0]] * 3, "omitted": 0},
        ),  # more rows than the limit of 2
        (
            LIST_SPEC,
            {"chats": [{**LIST_RESULT["chats"][0], "last_activity": "today"}],
             "omitted": 0},
        ),
        (READ_SPEC, {**READ_RESULT, "chat": {"jid": "no-server"}}),
        (READ_SPEC, {**READ_RESULT, "messages": [{"text": "no id"}]}),
        (READ_SPEC, {"error": "on_fire"}),
        (READ_SPEC, b"[1, 2]"),
    ],
)
@pytest.mark.asyncio
async def test_malformed_answer_is_400_and_leaves_the_request_open(rig, spec, body):
    task, request_id = await _started(rig, spec)
    await rig.pixel.get(request_id)
    response = await rig.pixel.post(request_id, body)
    assert response.status_code == 400
    assert not task.done()
    # A corrected answer still lands.
    good = LIST_RESULT if spec is LIST_SPEC else READ_RESULT
    assert (await rig.pixel.post(request_id, good)).status_code == 200
    assert await task == good


# --- images ----------------------------------------------------------------------

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
ORIGINAL = b"\xff\xd8\xff\xe1" + bytes(range(256)) * 64
IMAGES_SPEC = {
    "source": "whatsapp",
    "op": "images",
    "query": None,
    "conversation_id": MUM,
    "after": None,
    "limit": 2,
    "message_ids": ["3EB0AA", "3EB0BB"],
}
IMAGES_RESULT = {
    "images": [
        {"id": "3EB0AA", "mime_type": "image/jpeg",
         "data": base64.b64encode(JPEG).decode()},
    ],
    "missing": [{"id": "3EB0BB", "reason": "not_downloaded"}],
}


@pytest.fixture
def originals_dir(tmp_path, monkeypatch) -> Path:
    staged = tmp_path / "originals"
    monkeypatch.setattr(conversation_reads, "ORIGINALS_DIR", staged)
    return staged


async def _claimed_images(rig) -> tuple[asyncio.Task, str]:
    task, request_id = await _started(rig, IMAGES_SPEC)
    assert (await rig.pixel.get(request_id)).status_code == 200
    return task, request_id


@pytest.mark.asyncio
async def test_images_round_trip_hands_on_the_untouched_original(rig, originals_dir):
    task, request_id = await _claimed_images(rig)
    got = await rig.pixel.get(request_id)
    assert got.json()["message_ids"] == ["3EB0AA", "3EB0BB"]

    assert (await rig.pixel.upload(request_id, "3EB0AA", ORIGINAL)).status_code == 200
    assert (await rig.pixel.post(request_id, IMAGES_RESULT)).status_code == 200
    result = await task

    [image] = result["images"]
    assert image["data"] == JPEG
    original = image["original"]
    assert original.path.read_bytes() == ORIGINAL
    assert original.mime_type == "image/jpeg"
    assert original.name == "IMG-20261201-WA0004.jpg"
    assert result["missing"] == [{"id": "3EB0BB", "reason": "not_downloaded"}]


@pytest.mark.asyncio
async def test_answer_naming_an_image_without_its_original_is_400(rig, originals_dir):
    task, request_id = await _claimed_images(rig)
    response = await rig.pixel.post(request_id, IMAGES_RESULT)
    assert response.status_code == 400
    assert "original" in response.json()["error"]
    assert not task.done()
    task.cancel()


@pytest.mark.parametrize(
    ("image_id", "mime"),
    [("3EB0CC", "image/jpeg"), ("3EB0AA", "text/html"), ("3EB0AA", "image/../x")],
)
@pytest.mark.asyncio
async def test_original_outside_the_spec_or_not_an_image_is_400(
    rig, originals_dir, image_id, mime,
):
    task, request_id = await _claimed_images(rig)
    response = await rig.pixel.upload(request_id, image_id, ORIGINAL, mime=mime)
    assert response.status_code == 400
    assert not originals_dir.exists() or not any(originals_dir.iterdir())
    task.cancel()


@pytest.mark.asyncio
async def test_unsafe_original_name_is_dropped(rig, originals_dir):
    task, request_id = await _claimed_images(rig)
    await rig.pixel.upload(request_id, "3EB0AA", ORIGINAL, name="..%2F..%2Fetc%2Fpasswd")
    await rig.pixel.post(request_id, IMAGES_RESULT)
    original = (await task)["images"][0]["original"]
    assert original.name is None
    assert original.path.parent == originals_dir


@pytest.mark.asyncio
async def test_original_from_another_device_is_409(rig, originals_dir):
    task, request_id = await _claimed_images(rig)
    response = await rig.tablet.upload(request_id, "3EB0AA", ORIGINAL)
    assert response.status_code == 409
    task.cancel()


@pytest.mark.asyncio
async def test_originals_of_a_failed_read_are_deleted(rig, originals_dir):
    task, request_id = await _started(
        rig, IMAGES_SPEC, claim_timeout=5, result_timeout=0.3,
    )
    await rig.pixel.get(request_id)
    assert (await rig.pixel.upload(request_id, "3EB0AA", ORIGINAL)).status_code == 200
    assert len(list(originals_dir.iterdir())) == 1
    with pytest.raises(ReadUnavailable):
        await asyncio.wait_for(task, 2)
    assert list(originals_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_an_original_the_answer_does_not_name_is_deleted(rig, originals_dir):
    task, request_id = await _claimed_images(rig)
    await rig.pixel.upload(request_id, "3EB0AA", ORIGINAL)
    await rig.pixel.upload(request_id, "3EB0BB", ORIGINAL)
    await rig.pixel.post(request_id, IMAGES_RESULT)
    kept = (await task)["images"][0]["original"].path
    assert list(originals_dir.iterdir()) == [kept]


@pytest.mark.asyncio
async def test_re_uploaded_original_replaces_the_first(rig, originals_dir):
    task, request_id = await _claimed_images(rig)
    await rig.pixel.upload(request_id, "3EB0AA", b"\xff\xd8\xff first")
    await rig.pixel.upload(request_id, "3EB0AA", ORIGINAL)
    await rig.pixel.post(request_id, IMAGES_RESULT)
    kept = (await task)["images"][0]["original"].path
    assert kept.read_bytes() == ORIGINAL
    assert list(originals_dir.iterdir()) == [kept]


def _image(**overrides: Any) -> dict:
    return {**IMAGES_RESULT["images"][0], **overrides}


@pytest.mark.parametrize(
    "body",
    [
        # An id left unanswered.
        {"images": [_image()], "missing": []},
        # An id nobody asked for.
        {"images": [_image(), _image(id="3EB0CC")], "missing": []},
        # The same id twice.
        {"images": [_image(), _image()], "missing": []},
        {**IMAGES_RESULT, "images": [_image(mime_type="image/png")]},
        {**IMAGES_RESULT, "images": [_image(data="not base64!")]},
        {**IMAGES_RESULT,
         "images": [_image(data=base64.b64encode(b"GIF89a").decode())]},
        {**IMAGES_RESULT,
         "images": [_image(data=base64.b64encode(JPEG * 20_000).decode())]},
        {**IMAGES_RESULT, "missing": [{"id": "3EB0BB", "reason": "lost"}]},
        {"images": "nope", "missing": []},
    ],
)
@pytest.mark.asyncio
async def test_malformed_images_answer_is_400(rig, originals_dir, body):
    task, request_id = await _claimed_images(rig)
    await rig.pixel.upload(request_id, "3EB0AA", ORIGINAL)
    assert (await rig.pixel.post(request_id, body)).status_code == 400
    assert not task.done()
    assert (await rig.pixel.post(request_id, IMAGES_RESULT)).status_code == 200
    assert (await task)["images"][0]["data"] == JPEG


# --- the push ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_push_device_is_unavailable_without_a_request(rig):
    await rig.db.execute("UPDATE android_companion_devices SET active = 0")
    await rig.db.commit()
    with pytest.raises(ReadUnavailable) as exc:
        await request_read(LIST_SPEC, db=rig.db, push_sender=rig.push)
    assert "No paired phone" in exc.value.reason
    assert rig.push.sent == []
    assert conversation_reads._pending == {}


@pytest.mark.asyncio
async def test_unconfigured_fcm_is_unavailable(rig):
    rig.push.status = "not_configured"
    with pytest.raises(ReadUnavailable) as exc:
        await request_read(LIST_SPEC, db=rig.db, push_sender=rig.push)
    assert "not configured" in exc.value.reason
    assert conversation_reads._pending == {}


@pytest.mark.asyncio
async def test_fcm_payload_is_the_request_id_alone():
    sender = FcmPushSender(_config())
    calls: list[dict] = []

    async def _post(**kwargs):
        calls.append(kwargs)
        return PushDeliveryResult(status="sent")

    sender._post_fcm_message = _post  # type: ignore[method-assign]
    result = await sender.send_read_request(
        device={"push_provider": "fcm", "push_token": "tok"},
        request_id="abc123",
    )
    assert result.status == "sent"
    assert calls == [{
        "token": "tok",
        "data": {"type": "conversation_read", "request_id": "abc123"},
        "high_priority": True,
    }]
