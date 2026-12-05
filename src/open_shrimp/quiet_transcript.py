"""The Steps view of a quiet turn: everything ``/quiet`` keeps out of the chat.

A quiet topic posts only the agent's answer.  Its narration, reasoning, tool
calls and their output, and background-task reports collect here as one
markdown page, stored per turn and opened from the answer's "🔍 Steps"
button in the preview Mini App.

The transcript knows nothing about Telegram: ``stream.py`` decides when an
event belongs here, and this module decides how it reads.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from open_shrimp.markdown import rich_code_block, rich_code_span
from open_shrimp.tool_cards import BASH_NO_OUTPUT_NOTE, truncate_output

if TYPE_CHECKING:
    from open_shrimp.backend.policy import BackendPolicy

#: Cap on one tool input, reasoning stretch, or task report.  Output is
#: capped by ``truncate_output`` instead, which keeps the tail where a
#: failing build prints its error.
STEP_TEXT_MAX_CHARS = 8000
STEP_OUTPUT_MAX_LINES = 400

#: Past this size a turn's steps keep only their header lines.  A turn of a
#: few hundred tool calls would otherwise write a multi-megabyte row that the
#: Mini App then downloads whole.
TRANSCRIPT_MAX_CHARS = 500_000


class BufferBlock(Protocol):
    """The parts of a stream buffer block a transcript reads."""

    text: str
    rich: bool
    thinking: bool


def _clip(text: str) -> str:
    """Keep the head: an input or report states its point first."""
    if len(text) <= STEP_TEXT_MAX_CHARS:
        return text
    rest = len(text) - STEP_TEXT_MAX_CHARS
    return f"{text[:STEP_TEXT_MAX_CHARS]}\n… ({rest:,} more characters)"


def _quote_thinking(text: str) -> str:
    quoted = "\n".join(f"> {line}" for line in _clip(text).splitlines())
    return f"> 💭 *Thinking*\n>\n{quoted}"


@dataclass
class _PendingCall:
    """A tool call waiting on its result, kept unrendered so an error can
    still change its icon."""

    index: int
    icon: str
    title: str
    body: str


@dataclass
class QuietTranscript:
    """One quiet turn's hidden activity, rendered to markdown by ``take``."""

    _entries: list[str] = field(default_factory=list)
    _pending: dict[str, _PendingCall] = field(default_factory=dict)
    _size: int = 0
    # The newest agent text moved out of the buffer.  A turn that ends on a
    # tool call ("Done." then a topic rename) has nothing after it, so this
    # is the answer it posts instead.
    _last_text: str = ""

    @property
    def _full(self) -> bool:
        return self._size > TRANSCRIPT_MAX_CHARS

    def _append(self, entry: str) -> None:
        self._entries.append(entry)
        self._size += len(entry)

    def _drain(self, blocks: Iterable[BufferBlock], *, log_text: bool) -> str:
        """Log the reasoning in *blocks* and return their agent text."""
        texts: list[str] = []
        for block in blocks:
            text = block.text.strip()
            if not text or block.rich:
                continue
            if block.thinking:
                self._append(_quote_thinking(text))
                continue
            texts.append(text)
            if log_text:
                self._append(_clip(text))
        return "\n\n".join(texts)

    def stash(self, blocks: Iterable[BufferBlock]) -> None:
        """Move narration and reasoning out of the buffer into the steps.

        Rich blocks are skipped: a quiet turn builds none, so any present
        were made for a chat message and have no markdown form.  The caller
        clears the buffer.
        """
        text = self._drain(blocks, log_text=True)
        if text:
            self._last_text = text

    def settle(self, blocks: Iterable[BufferBlock], *, had_error: bool) -> str:
        """Return the turn's answer and log the reasoning around it.

        The answer is the text after the last tool call, or the newest
        narration when nothing followed it.  A failed turn has already
        posted its error, and narration under it would read as a reply.
        """
        answer = self._drain(blocks, log_text=False)
        if not answer and not had_error:
            answer = self._last_text
        return answer

    def tool_call(
        self,
        tool_use_id: str,
        tool_name: str,
        tool_input: dict[str, Any],
        policy: "BackendPolicy",
        cwd: str | None,
    ) -> None:
        if policy.is_host_bash(tool_name):
            icon, title = policy.host_bash_render()
        elif policy.is_bash_like(tool_name):
            icon, title = "💻", "Bash"
        else:
            icon, title = "🔧", tool_name
            summary = policy.summarize(tool_name, tool_input, cwd)
            if summary:
                title += f" — {rich_code_span(' '.join(summary.split()))}"

        body = ""
        if not self._full:
            if policy.is_bash_like(tool_name):
                body = rich_code_block(
                    _clip(str(tool_input.get("command") or "")), "bash",
                )
            elif tool_input:
                body = rich_code_block(
                    _clip(json.dumps(tool_input, indent=2, ensure_ascii=False)),
                    "json",
                )
        call = _PendingCall(len(self._entries), icon, title, body)
        self._append(self._render(call))
        self._pending[tool_use_id] = call

    def tool_result(
        self,
        tool_use_id: str,
        output: str,
        *,
        is_error: bool,
        suppress_body: bool,
    ) -> None:
        """Complete a call's entry with its output.

        With *suppress_body* a successful call keeps no output: the row
        already names what it returned, as a file read names the file.
        """
        call = self._pending.pop(tool_use_id, None)
        if call is None:
            return
        if is_error:
            call.icon = "⚠️"
        output = output.strip()
        if not output:
            call.body = "\n\n".join(filter(None, [call.body, BASH_NO_OUTPUT_NOTE]))
        elif (is_error or not suppress_body) and not self._full:
            clipped, _ = truncate_output(
                output,
                max_lines=STEP_OUTPUT_MAX_LINES,
                max_chars=STEP_TEXT_MAX_CHARS,
            )
            call.body = "\n\n".join(filter(None, [call.body, rich_code_block(clipped)]))
        old = self._entries[call.index]
        self._entries[call.index] = self._render(call)
        self._size += len(self._entries[call.index]) - len(old)

    @staticmethod
    def _render(call: _PendingCall) -> str:
        header = f"**{call.icon} {call.title}**"
        return f"{header}\n\n{call.body}" if call.body else header

    def task_started(self, description: str | None) -> None:
        self._append(f"**⏳ Started:** {description or 'Background task'}")

    def task_finished(
        self, status: str | None, description: str | None, report: str | None,
    ) -> None:
        entry = (
            f"**📋 {(status or 'finished').capitalize()}:** "
            f"{description or 'Background task'}"
        )
        if report and report.strip() and not self._full:
            entry += f"\n\n{_clip(report.strip())}"
        self._append(entry)

    def take(self) -> str:
        """Render the turn's steps and start the next turn's afresh.

        Empty when the turn did nothing but answer.
        """
        document = "\n\n---\n\n".join(self._entries)
        self._entries.clear()
        self._pending.clear()
        self._size = 0
        self._last_text = ""
        return document
