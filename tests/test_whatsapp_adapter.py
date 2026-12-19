"""Tests for the WhatsApp event source adapter."""

from pathlib import Path

import pytest

from open_shrimp.config import EventSourceConfig
from open_shrimp.conversation_reads import StagedAttachment
from open_shrimp.events.base import (
    Delivery,
    DeliveryOutcome,
    AttachmentRef,
    SupportsIngest,
)
from open_shrimp.events.whatsapp import (
    MAX_TEXT_CHARS,
    WhatsAppAdapter,
    build_event,
    format_sender,
    attachment_refs,
    message_text,
    resolve_sender_id,
    should_ingest,
)


def make_row(**overrides: object) -> dict:
    row = {
        "id": 1001,
        "key_id": "3EB0ABC",
        "from_me": 0,
        "timestamp": 1_770_000_000_000,
        "message_type": 0,
        "text": "hello",
        "chat_jid": "6591234567@s.whatsapp.net",
        "chat_subject": None,
        "sender_jid": None,
        "sender_name": "Alice",
    }
    row.update(overrides)
    return row


def make_source(name: str = "whatsapp") -> EventSourceConfig:
    return EventSourceConfig(name=name, type="whatsapp")


def outcome(status: Delivery = Delivery.DELIVERED) -> DeliveryOutcome:
    """What the sink hands back; only ``status`` is read by the adapter."""
    landed = status is Delivery.DELIVERED
    return DeliveryOutcome(
        status=status,
        event_id=7 if landed else None,
        thread_id=42 if landed else None,
        pickup_thread_id=None,
        deep_link=None,
    )


# --- sender identity -------------------------------------------------------


@pytest.mark.parametrize(
    "sender_jid",
    ["6598887777@s.whatsapp.net", "123456789012345@lid"],
)
def test_sender_id_prefers_the_row_sender(sender_jid):
    """Either form is a stable id — most LIDs resolve, but an unresolved one
    is still usable in trusted_senders."""
    assert resolve_sender_id(make_row(sender_jid=sender_jid)) == sender_jid


def test_direct_chat_without_a_row_sender_falls_back_to_the_chat():
    """In 1:1 chats the counterparty is the chat itself."""
    assert resolve_sender_id(make_row(sender_jid=None)) == "6591234567@s.whatsapp.net"


def test_group_row_without_a_sender_fails_closed():
    assert resolve_sender_id(make_row(sender_jid=None, chat_jid="12345-67890@g.us")) is None


def test_display_name_is_never_a_sender_id_fallback():
    row = make_row(sender_jid=None, chat_jid="", sender_name="Mallory")
    assert resolve_sender_id(row) is None


def test_format_sender_qualifies_group_messages():
    row = make_row(
        chat_jid="12345-67890@g.us",
        chat_subject="Book Club",
        sender_jid="6598887777@s.whatsapp.net",
        sender_name="Bob",
    )
    assert format_sender(row) == "group Book Club / Bob"


def test_display_name_does_not_inherit_the_trust_policy():
    """format_sender must not go through resolve_sender_id: a group row with
    no sender still has something to display, even though it has no trusted id."""
    row = make_row(sender_jid=None, chat_jid="12345-67890@g.us", sender_name=None)
    assert resolve_sender_id(row) is None
    assert format_sender(row) == "12345-67890@g.us"


def test_format_sender_falls_back_to_the_id_without_a_name():
    row = make_row(sender_name=None, sender_jid="6598887777@s.whatsapp.net")
    assert format_sender(row) == "6598887777@s.whatsapp.net"


# --- body rendering --------------------------------------------------------


def test_text_message_uses_its_body():
    assert message_text(make_row()) == "hello"


def test_media_rows_render_as_placeholders():
    assert message_text(make_row(message_type=1, text=None)) == "[image]"


def test_unknown_media_type_renders_generically():
    """message_text is total: should_ingest is what fails closed."""
    assert message_text(make_row(message_type=118, text=None)) == "[media]"


def test_document_placeholder_carries_the_filename():
    row = make_row(
        message_type=9, text=None, file_path="Media/Documents/q3-report.pdf"
    )
    assert message_text(row) == "[document: q3-report.pdf]"


def test_media_caption_is_appended_to_the_placeholder():
    row = make_row(message_type=1, text=None, caption="  at the beach  ")
    assert message_text(row) == "[image] at the beach"


def test_empty_text_row_yields_no_body():
    assert message_text(make_row(text="")) is None
    assert message_text(make_row(text="   ")) is None


def test_oversized_text_is_capped_in_both_the_body_and_the_stored_row():
    """The sink persists Event.raw verbatim, so capping only the rendered
    body would leave storage unbounded."""
    event = build_event("whatsapp", make_row(text="x" * (MAX_TEXT_CHARS + 500)))
    assert len(event.text) == MAX_TEXT_CHARS
    assert len(event.raw["text"]) == MAX_TEXT_CHARS


def test_small_rows_are_not_copied():
    row = make_row()
    assert build_event("whatsapp", row).raw is row


# --- ingest filter ---------------------------------------------------------


def test_own_outgoing_messages_are_dropped():
    assert not should_ingest(make_row(from_me=1))


def test_system_messages_are_dropped():
    """Type 7 is 5% of the database and is entirely noise."""
    assert not should_ingest(make_row(message_type=7))


def test_revoked_and_unknown_types_fail_closed():
    assert not should_ingest(make_row(message_type=15))
    assert not should_ingest(make_row(message_type=118))
    assert not should_ingest(make_row(message_type="junk"))


def test_rows_without_identity_are_dropped():
    assert not should_ingest(make_row(key_id=""))
    assert not should_ingest(make_row(chat_jid=None))


def test_ordinary_text_row_is_ingested():
    assert should_ingest(make_row())


# --- event mapping ---------------------------------------------------------


def test_build_event_maps_the_contract_fields():
    row = make_row(sender_jid="6598887777@s.whatsapp.net")
    event = build_event("whatsapp", row)
    assert event.source == "whatsapp"
    assert event.text == "hello"
    assert event.sender_id == "6598887777@s.whatsapp.net"
    assert event.dedup_key == "6591234567@s.whatsapp.net:3EB0ABC"
    assert event.raw is row


def test_build_event_carries_no_routing_refs():
    """Read-only: no reply route, and both refs surface to the agent as
    trusted metadata via routing_summary, so neither may be faked."""
    event = build_event("whatsapp", make_row())
    assert event.reply_ref is None
    assert event.context_ref is None


# --- adapter lifecycle and ingest -----------------------------------------


def test_adapter_advertises_the_ingest_capability():
    """The upload endpoint narrows to SupportsIngest rather than to the class."""
    assert isinstance(WhatsAppAdapter(make_source()), SupportsIngest)


@pytest.mark.asyncio
async def test_stop_makes_the_adapter_inert():
    adapter = WhatsAppAdapter(make_source())

    async def emit(event):
        return outcome()

    await adapter.start(emit)
    await adapter.stop()
    with pytest.raises(RuntimeError):
        await adapter.ingest([make_row()])


@pytest.mark.asyncio
async def test_ingest_emits_in_id_order_and_returns_the_watermark():
    seen = []

    async def emit(event):
        seen.append(event)
        return outcome()

    adapter = WhatsAppAdapter(make_source())
    await adapter.start(emit)
    try:
        cursor = await adapter.ingest(
            [
                make_row(id=1003, key_id="C", text="third"),
                make_row(id=1001, key_id="A", text="first"),
                make_row(id=1002, key_id="B", text="second"),
            ]
        )
    finally:
        await adapter.stop()

    assert [e.text for e in seen] == ["first", "second", "third"]
    assert cursor == 1003


@pytest.mark.asyncio
async def test_filtered_rows_still_advance_the_cursor():
    """Refusing to acknowledge a dropped row would stall the phone on it."""
    seen = []

    async def emit(event):
        seen.append(event)
        return outcome()

    adapter = WhatsAppAdapter(make_source())
    await adapter.start(emit)
    try:
        cursor = await adapter.ingest(
            [
                make_row(id=2001, message_type=7),
                make_row(id=2002, from_me=1),
                make_row(id=2003, message_type=15),
            ]
        )
    finally:
        await adapter.stop()

    assert seen == []
    assert cursor == 2003


@pytest.mark.asyncio
async def test_a_failed_emit_stops_the_batch_before_the_bad_row():
    seen = []

    async def emit(event):
        if event.text == "boom":
            raise RuntimeError("sink is down")
        seen.append(event)
        return outcome()

    adapter = WhatsAppAdapter(make_source())
    await adapter.start(emit)
    try:
        cursor = await adapter.ingest(
            [
                make_row(id=3001, key_id="A", text="fine"),
                make_row(id=3002, key_id="B", text="boom"),
                make_row(id=3003, key_id="C", text="later"),
            ]
        )
    finally:
        await adapter.stop()

    assert [e.text for e in seen] == ["fine"]
    assert cursor == 3001


@pytest.mark.asyncio
async def test_an_undelivered_row_stops_the_batch_at_the_row_before_it():
    """The sink reports failure rather than raising, so the status is the
    only signal that a row never reached a topic.  Retiring it would lose the
    message outright: there is no back-fill and the phone never re-offers it."""
    seen = []

    async def emit(event):
        if event.text == "dropped":
            return outcome(Delivery.FAILED)
        seen.append(event)
        return outcome()

    adapter = WhatsAppAdapter(make_source())
    await adapter.start(emit)
    try:
        cursor = await adapter.ingest(
            [
                make_row(id=4001, key_id="A", text="first"),
                make_row(id=4002, key_id="B", text="second"),
                make_row(id=4003, key_id="C", text="dropped"),
                make_row(id=4004, key_id="D", text="fourth"),
                make_row(id=4005, key_id="E", text="fifth"),
            ]
        )
    finally:
        await adapter.stop()

    assert [e.text for e in seen] == ["first", "second"]
    assert cursor == 4002


@pytest.mark.asyncio
async def test_a_re_sent_batch_of_duplicates_drains_in_full():
    """A duplicate is already in a topic and is finished with.  Stopping on it
    would deadlock the feed, because every row of a retry is one."""
    seen = []

    async def emit(event):
        seen.append(event)
        return outcome(Delivery.DUPLICATE)

    adapter = WhatsAppAdapter(make_source())
    await adapter.start(emit)
    try:
        cursor = await adapter.ingest(
            [
                make_row(id=4003, key_id="C", text="dropped"),
                make_row(id=4004, key_id="D", text="fourth"),
                make_row(id=4005, key_id="E", text="fifth"),
            ]
        )
    finally:
        await adapter.stop()

    assert len(seen) == 3
    assert cursor == 4005


@pytest.mark.asyncio
async def test_a_rejected_row_advances_even_when_a_later_row_fails():
    """The two rules compose: the allowlist rejection is retired because it is
    done with, and the undelivered row after it is not."""

    async def emit(event):
        return outcome(Delivery.FAILED)

    adapter = WhatsAppAdapter(make_source())
    await adapter.start(emit)
    try:
        cursor = await adapter.ingest(
            [
                make_row(id=5001, key_id="A", message_type=7),
                make_row(id=5002, key_id="B", text="dropped"),
            ]
        )
    finally:
        await adapter.stop()

    assert cursor == 5001


@pytest.mark.asyncio
async def test_ingest_before_start_is_an_error():
    adapter = WhatsAppAdapter(make_source())
    with pytest.raises(RuntimeError):
        await adapter.ingest([make_row()])


# ── Attachments ─────────────────────────────────────────────────────────────


def test_feed_event_keeps_the_bare_placeholder():
    row = make_row(message_type=1, text=None, caption="the menu")
    assert build_event("whatsapp", row).text == "[image] the menu"
    assert build_event("whatsapp", make_row(message_type=3, text=None)).text == "[video]"


@pytest.mark.parametrize(
    ("message_type", "line"),
    [
        (1, "[image id=3EB0ABC]"),
        (2, "[voice note id=3EB0ABC]"),
        (3, "[video id=3EB0ABC]"),
        (13, "[gif id=3EB0ABC]"),
        (20, "[sticker id=3EB0ABC]"),
    ],
)
def test_transcript_line_names_the_file_by_key_id(message_type, line):
    row = make_row(message_type=message_type, text=None)
    assert message_text(row, attachment_ids=True) == line


def test_a_document_keeps_its_name_beside_the_id():
    row = make_row(
        message_type=9, text=None, file_path="Media/WhatsApp Documents/invoice.pdf",
    )
    assert message_text(row, attachment_ids=True) == "[document: invoice.pdf id=3EB0ABC]"
    assert message_text(row) == "[document: invoice.pdf]"


@pytest.mark.parametrize("message_type", [4, 5])
def test_contacts_and_locations_have_no_file_to_offer(message_type):
    row = make_row(message_type=message_type, text=None)
    assert "id=" not in message_text(row, attachment_ids=True)
    assert attachment_refs([row]) == []


def test_file_without_an_identity_is_drawn_but_not_offered():
    row = make_row(message_type=1, text=None, key_id=None)
    assert message_text(row, attachment_ids=True) == "[image]"
    assert attachment_refs([row]) == []


def test_transcript_rows_take_their_chat_from_the_transcript():
    """The phone's transcript rows carry no chat_jid of their own."""
    photo = make_row(message_type=1, text=None, chat_jid=None)
    assert message_text(photo, attachment_ids=True) == "[image id=3EB0ABC]"
    assert attachment_refs([photo]) == []
    assert attachment_refs([photo], "120363012345678901@g.us") == [
        AttachmentRef("120363012345678901@g.us", "3EB0ABC", "image"),
    ]
    adapter = WhatsAppAdapter(make_source())
    handover = {
        "chat": {"jid": "120363012345678901@g.us"},
        "messages": [photo],
        "truncated": False,
    }
    assert adapter.event_attachments(handover) == [
        AttachmentRef("120363012345678901@g.us", "3EB0ABC", "image"),
    ]


def test_event_attachments_reads_a_feed_row_and_a_handover():
    adapter = WhatsAppAdapter(make_source())
    photo = make_row(message_type=1, text=None)
    assert adapter.event_attachments(photo) == [
        AttachmentRef("6591234567@s.whatsapp.net", "3EB0ABC", "image"),
    ]
    handover = {
        "chat": {"jid": "6591234567@s.whatsapp.net"},
        "messages": [
            make_row(id=1),
            photo,
            make_row(id=3, key_id="3EB0DOC", message_type=9),
            make_row(id=4, key_id="3EB0PIN", message_type=5),
        ],
        "truncated": False,
    }
    assert adapter.event_attachments(handover) == [
        AttachmentRef("6591234567@s.whatsapp.net", "3EB0ABC", "image"),
        AttachmentRef("6591234567@s.whatsapp.net", "3EB0DOC", "document"),
    ]


@pytest.mark.asyncio
async def test_read_attachments_maps_the_phone_answer():
    specs: list[dict] = []

    async def channel(spec: dict) -> dict:
        specs.append(spec)
        return {
            "files": [{
                "id": "A",
                "file": StagedAttachment(
                    path=Path("/staged/a"), mime_type="video/mp4",
                    name="VID-1.mp4", size=1234, received=1234,
                ),
                "preview": None,
            }],
            "missing": [{"id": "B", "reason": "too_large"}],
        }

    adapter = WhatsAppAdapter(make_source(), channel)
    read = await adapter.read_attachments("6591234567@s.whatsapp.net", ["A", "B"])
    assert specs[0]["op"] == "attachments"
    assert specs[0]["source"] == "whatsapp"
    assert specs[0]["message_ids"] == ["A", "B"]
    [clip] = read.attachments
    assert clip.attachment_id == "A"
    assert clip.preview is None
    assert clip.path == Path("/staged/a")
    assert clip.mime_type == "video/mp4"
    assert clip.name == "VID-1.mp4"
    assert clip.size == 1234
    assert "256 MB" in read.missing["B"]
