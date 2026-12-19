"""Adapter protocol for inbound event sources."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
from pathlib import Path
from typing import Protocol, runtime_checkable

from open_shrimp.events.types import Event


class Delivery(Enum):
    """What became of an emitted event.

    DUPLICATE and FAILED both leave every destination field None, but they are
    not interchangeable: a duplicate is already in a topic and is finished
    with, while a failure never reached one.  A caller holding a source-side
    watermark may retire the first and must not retire the second.
    """

    DELIVERED = auto()
    DUPLICATE = auto()
    FAILED = auto()


@dataclass
class DeliveryOutcome:
    """Where an emitted event landed.

    Every destination field is optional because delivery is best-effort: the
    sink never raises, and an event that was dropped reports Nones rather than
    an exception.  ``status`` is what distinguishes the reasons — read it,
    not the Nones.  Adapters that only push events ignore this; it exists for
    the ones whose caller is a request that must answer with a destination.
    """

    status: Delivery
    event_id: int | None  # persisted inbound_events row
    thread_id: int | None  # the source's inbox topic
    pickup_thread_id: int | None  # the spawned working topic, if any
    deep_link: str | None  # tg:// link to pickup_thread_id


EmitFn = Callable[[Event], Awaitable[DeliveryOutcome]]


class EventSourceAdapter(Protocol):
    """A live inbound event source.

    ``start(emit)`` makes the source live and must return promptly; ``stop()``
    makes it inert. ``emit`` is the sink's entry point; call it once per
    received event.

    An adapter that owns a connection also owns its lifecycle: reconnect with
    exponential backoff, log each failure, never crash the bot. A *passive*
    adapter — one fed by an authenticated push endpoint rather than by a
    connection of its own — has no lifecycle to own and may simply record
    ``emit``.
    """

    name: str

    async def start(self, emit: EmitFn) -> None: ...

    async def stop(self) -> None: ...


@runtime_checkable
class SupportsReply(Protocol):
    """Optional adapter capability: send a reply back to an event's origin.

    ``reply_ref`` is the adapter-specific routing dict the adapter itself
    put on the :class:`Event` at ingest time (e.g. the Lark ``message_id``
    to reply to, in-thread). Raise on failure — the caller surfaces the
    error to the agent as a tool error.
    """

    async def reply(self, reply_ref: dict, text: str) -> None: ...


@runtime_checkable
class SupportsIngest(Protocol):
    """Optional adapter capability: accept rows pushed in from outside.

    For a passive source the host never connects to, an authenticated upload
    endpoint hands rows here instead of the adapter fetching them. Returns the
    highest source-side watermark the pusher may retire — which is not the
    same as the highest row emitted, since a row the adapter declines is still
    finished with — or None when the batch advanced nothing.

    Never return an id whose row did not reach a topic. The pusher's watermark
    is the only restart-durable dedup a passive source has, so a row retired
    without being delivered is lost: there is no back-fill and it is never
    offered again.
    """

    async def ingest(self, rows: list[dict]) -> int | None: ...


@runtime_checkable
class SupportsHandover(Protocol):
    """Optional adapter capability: accept a first-party request to hand a
    conversation to the agent immediately.

    Distinct from :class:`SupportsIngest`: ingest is a feed the source drains
    against a watermark, and the host decides what to do with each row.  A
    handover is a single authenticated request that the conversation be worked
    on now, so it carries no cursor and its delivery outcome is the answer.

    The authentication is the caller's, not the payload's: an adapter marks
    the resulting event ``auto_pickup`` because of how the request arrived,
    and nothing inside *payload* may influence that.
    """

    async def handover(self, payload: dict) -> DeliveryOutcome: ...


@runtime_checkable
class SupportsContext(Protocol):
    """Optional adapter capability: fetch surrounding context for an event.

    ``context_ref`` is the adapter-specific dict the adapter put on the
    :class:`Event` at ingest (e.g. Lark ``chat_id`` + ``thread_id``).
    Returns a plain-text rendering of the extra context (e.g. recent thread
    messages) or None when nothing extra is available. The caller wraps the
    return value in the untrusted envelope, so the text must NOT embed
    instructions. Raise only on hard failure — the caller degrades to the
    base event content.
    """

    async def fetch_context(self, context_ref: dict) -> str | None: ...


class ReadUnavailable(Exception):
    """A conversation read that produced no content, and why, for the agent.

    Raised for every way a read can fail short of a bug: no phone answered,
    the phone refused (its allowlist), the store was missing, a deadline
    passed.  The tool layer turns it into an error result; it never escapes a
    tool handler.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ConversationRow:
    """One listed conversation.

    ``name`` is display text the source supplied and gates nothing.
    ``identifier`` is what tells two same-named conversations apart on an
    approval card: the phone number of a one-to-one chat, or the conversation
    id itself for a group or a chat with no number.
    """

    id: str
    name: str | None
    identifier: str
    kind: str  # "chat" or "group"
    last_activity: datetime | None
    archived: bool = False


@dataclass(frozen=True)
class ConversationList:
    """Conversations matching a query, most recent first.

    ``omitted`` counts the matches beyond the requested limit.  ``platform``
    names the service on an approval card ("WhatsApp"), independent of what
    the operator called the source.
    """

    platform: str
    rows: list[ConversationRow]
    omitted: int


@dataclass(frozen=True)
class AttachmentRef:
    """One message with a file, as a transcript or event named it.

    ``attachment_id`` is what the rendered text shows the agent; the pair of
    it and ``conversation_id`` is what the source needs to find the file
    again.  ``kind`` is the placeholder's word for it ("image", "video",
    "document"), shown beside the id.
    """

    conversation_id: str
    attachment_id: str
    kind: str


@dataclass(frozen=True)
class ConversationRead:
    """One conversation's messages, rendered as a transcript.

    ``truncated`` is True when messages exist that the limit left out.
    ``attachments`` are the messages with files the transcript shows by id.
    """

    conversation_id: str
    name: str | None
    text: str
    truncated: bool
    attachments: tuple[AttachmentRef, ...] = ()


@dataclass(frozen=True)
class FetchedAttachment:
    """One message's file, untouched on disk, and a preview if it is an image.

    ``path`` is the file exactly as the source holds it, staged on the host;
    whoever receives this owns it and must move or delete it.  ``preview``
    is a downscaled JPEG small enough for a tool result, present only for an
    image the source could decode.
    """

    attachment_id: str
    path: Path
    mime_type: str
    name: str | None
    size: int
    preview: bytes | None = None


@dataclass(frozen=True)
class AttachmentRead:
    """What a fetch of several attachments produced.

    Every requested id lands in exactly one of the two: ``missing`` maps an
    id to the sentence saying why it has no file.
    """

    attachments: list[FetchedAttachment]
    missing: dict[str, str]


# Sends one read spec to whatever answers for the source and returns the
# answer's body.  The adapter owns the spec and result shapes; the channel
# owns delivery and deadlines, and raises ReadUnavailable when no answer
# arrives.  Injected so ``events/`` keeps no transport dependency.
ReadChannel = Callable[[dict], Awaitable[dict]]


@runtime_checkable
class SupportsRead(Protocol):
    """Optional adapter capability: list and read conversations on demand.

    Content is fetched only when an agent asks and a person approved, never
    pushed.  Both methods raise :class:`ReadUnavailable` rather than return
    partial results, and the caller wraps what they return in the untrusted
    envelope: names, group subjects and messages are all written by other
    people.
    """

    async def list_conversations(
        self, query: str | None, limit: int
    ) -> ConversationList: ...

    async def read_conversation(
        self, conversation_id: str, after: datetime | None, limit: int
    ) -> ConversationRead: ...


@runtime_checkable
class SupportsAttachments(Protocol):
    """Optional adapter capability: fetch the files messages carried.

    Event text and transcripts stand a file in with a placeholder; the bytes
    stay at the source until an agent asks for named ones.
    ``event_attachments`` finds the files a stored event's ``raw`` payload
    names, so the tool layer can accept exactly those ids.
    ``read_attachments`` raises :class:`ReadUnavailable` when the source
    cannot answer at all, and reports a single file it could not produce in
    ``AttachmentRead.missing``.

    ``max_attachments_per_read`` is the most ids one ``read_attachments``
    call may name; callers enforce it.
    """

    max_attachments_per_read: int

    def event_attachments(self, raw: dict) -> list[AttachmentRef]: ...

    async def read_attachments(
        self, conversation_id: str, attachment_ids: list[str]
    ) -> AttachmentRead: ...
