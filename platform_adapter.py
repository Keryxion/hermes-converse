"""The ``converse`` gateway platform: a named device's voice turns run in the shared gateway runtime.

The WebSocket route stays on the API server (same URL, same API key). What changes is where a turn
executes: an utterance becomes a ``MessageEvent`` on this adapter, so the conversation is an ordinary
gateway session — the same admission, busy handling, scheduling (Cadence), background-process
notifications, compaction and web UI listing that Telegram or Slack conversations get.

How a turn maps onto the adapter contract:

* Admission: ``handle_message(event)``; ``on_processing_start`` / ``on_processing_complete`` bracket it.
* Speech: ``on_stream_delta`` plugin hooks carry the reply as it is generated. The final ``send``
  (marked ``notify``) completes anything the deltas did not carry, so a non-streaming provider or
  a transformed final is still spoken once.
* Barge-in: the person's next words go to ``handle_message`` while the run is still going, as a
  Telegram message typed mid-run does; Hermes's ``busy_input_mode`` decides what they do to it.
* ``cancel`` and ``stop``: ``interrupt_session_activity`` — the runner's interrupt monitor stops the agent.
* Output nobody asked for by voice (a Cadence wake, a finished background process, a
  ``send_message``) arrives through ``send`` with no voice turn in flight and is spoken through the
  hub, exactly like any other proactive output.
* Status chatter (busy acks, progress, error notices) is text for a screen; it is never spoken.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, Awaitable, Callable, Optional

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType, ProcessingOutcome
from .server_turn import ServerTurn

from .catchup import History
from . import command_catalog

from .approvals import Approvals


logger = logging.getLogger(__name__)

PLATFORM = "converse"
# A proactive reply is only worth speaking while it is fresh; the hub drops it afterwards.
OUTPUT_TTL = 60.0
SILENT = "[SILENT]"
COMMAND_TIMEOUT = 15.0


@dataclass
class TurnResult:
    reply: str
    error: Optional[str]  # what the client should hear about
    status: str  # completed | interrupted | cancelled | failed
    turn_id: Optional[str]
    after_playback: Optional[Callable[[], Awaitable[None]]] = None


@dataclass
class _VoiceTurn:
    """One utterance's turn in the gateway session."""

    event: MessageEvent
    on_delta: Callable[[str], None]
    session_key: str
    done: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)  # stop() gave up waiting
    started: bool = False
    stopped: bool = False
    outcome: Optional[ProcessingOutcome] = None
    final: Optional[str] = None
    streamed: str = ""  # the current model response's text already handed to TTS
    earlier: str = ""  # the last model response that carried text, once another has started
    exclusive: bool = False  # speak_this was called: only its text is spoken
    paragraph: bool = False  # a new model response: break the line before its first delta
    standby: bool = False  # the agent called standby
    tool_calls: int = 0
    reasoning_tokens: Optional[int] = None
    progress_at: float = 0.0  # monotonic time the agent last did anything
    detached: bool = False  # held on a pending approval after its device left; its speech is published
    held_text: str = ""
    admitted_id: str = ""  # the gateway's id for this input when its busy queue replayed it
    barged: bool = False  # the person spoke over it; the run goes on until their words reach Hermes
    heard: bool = False  # some of its audio had played when they did
    skip_stream: bool = False  # followed mid-response: that response answered the earlier words only
    after: Optional["_VoiceTurn"] = None  # the request admitted behind this run, which follows it
    after_playback: Optional[Callable[[], Awaitable[None]]] = None


@dataclass
class _Command:
    """A gateway command the plugin sent on the device's behalf; its reply is for the log."""

    event: MessageEvent
    done: asyncio.Event = field(default_factory=asyncio.Event)
    started: bool = False
    reply: Optional[str] = None
    inline: bool = False
    approved: bool = False  # the person approved this exact voice-tool invocation


class ConverseAdapter(BasePlatformAdapter):
    """Gateway adapter for voice devices attached through ``/v1/audio/converse``."""

    def __init__(self, config: PlatformConfig, hub: Any, *, approval_choice: Callable[[], str]):
        super().__init__(config=config, platform=Platform(PLATFORM))
        self._hub = hub
        self._approval_choice = approval_choice
        self._lock = threading.Lock()  # stream hooks arrive on worker threads
        self._turns: dict[str, _VoiceTurn] = {}  # chat_id -> the voice turn in flight
        self._server_turns: dict[str, ServerTurn] = {}  # chat_id -> the server-started turn in flight
        self._processing: dict[str, int] = {}  # chat_id -> gateway turns being processed
        self._commands: dict[str, _Command] = {}  # chat_id -> the plugin's own command in flight
        self._command_context: ContextVar[Optional[_Command]] = ContextVar("converse_command", default=None)
        self._active: dict[str, str] = {}  # chat_id -> message id the gateway is processing
        # Voice turns the device gave up on that the gateway has not finished: message id -> turn.
        self._abandoned: dict[str, _VoiceTurn] = {}
        self._session_chats: dict[str, str] = {}  # session_id -> chat_id
        self.approvals = Approvals(self)

    # ── lifecycle ──
    async def connect(self, *, is_reconnect: bool = False) -> bool:
        self._hub.gateway = self
        self._mark_connected()
        self._wire_plugin_handlers(None)
        return True

    async def disconnect(self) -> None:
        if getattr(self._hub, "gateway", None) is self:
            self._hub.gateway = None
        self._mark_disconnected()

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": chat_id, "type": "dm", "chat_id": chat_id}

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        return None  # the socket's own ``thinking`` frames report progress

    def _should_auto_tts_for_chat(self, chat_id: str) -> bool:
        # The device speaks every reply itself. Hermes's ``voice.auto_tts`` would synthesize a second
        # copy as an attachment this adapter cannot send, and the device would hear
        # "Couldn't deliver the audio attachment" instead.
        return False

    def set_message_handler(self, handler) -> None:
        @wraps(handler)
        async def handle(event):
            turn = self._own(event)
            # Idle turns already have an adapter lifecycle. Hermes's shared busy
            # observer calls the handler without one, then sends the result itself.
            if turn is None or turn.started:
                return await handler(event)
            outcome = ProcessingOutcome.FAILURE
            try:
                response = await handler(event)
                if not turn.done.is_set() and not turn.stopped:
                    text, _ttl = self._unwrap_ephemeral(response)
                    self._finish_text(turn, text or "")
                outcome = ProcessingOutcome.SUCCESS
                # The voice callback consumed the final. Do not also publish it as
                # proactive output behind the voice turn that was waiting for it.
                return None
            except asyncio.CancelledError:
                outcome = ProcessingOutcome.CANCELLED
                raise
            finally:
                if not turn.done.is_set():
                    self._complete_voice_turn(turn, outcome)

        # BasePlatformAdapter recognizes the runner's session authority through
        # the bound handler. Preserve that identity so busy inputs still use its
        # durable queue rather than the legacy pending-message slot.
        handle.__self__ = getattr(handler, "__self__", None)
        super().set_message_handler(handle)

    # ── conversation identity ──
    def source_for(self, *, chat_id: str, title: str, recipient_id: str, device_name: str):
        return self.build_source(chat_id=chat_id, chat_name=title, chat_type="dm",
                                 user_id=recipient_id, user_name=device_name)

    async def bind(self, source: Any) -> str:
        """Make sure the gateway conversation for this chat exists; return its session key."""
        store = getattr(self, "_session_store", None)
        if store is None:
            raise RuntimeError("gateway session store unavailable")
        entry = await asyncio.to_thread(store.get_or_create_session, source, touch_activity=False)
        return entry.session_key

    async def forget_chat(self, chat_id: str) -> None:
        """Stop producers before deleting history, then verify the Hermes store is empty."""
        source = self.source_for(chat_id=chat_id, title="", recipient_id="", device_name="")
        key = self._source_session_key(source)
        self.approvals.forget(chat_id)
        await self.interrupt_session_activity(key, chat_id)
        detached = self._hub.detached.pop(chat_id, None)
        if detached is not None:
            await detached.client.stop()
            detached.session.stop()
            detached.driver.cancel()
            await asyncio.gather(detached.driver, return_exceptions=True)
        # A non-cooperative tool must settle before its history can be removed.
        async with asyncio.timeout(10):
            while self._processing.get(chat_id) or key in self._active_sessions:
                await asyncio.sleep(0.05)
        await asyncio.to_thread(self._delete_chat_history, key)

    def _delete_chat_history(self, key: str) -> None:
        store = self._session_store
        db = store._db_for_key(key)
        if db is None:
            raise RuntimeError("Hermes history unavailable")

        def rows():
            result, offset = [], 0
            while True:
                page = db.list_sessions_rich(
                    source="converse", session_key=key, limit=100, offset=offset,
                    include_children=True, include_archived=True, include_hidden=True,
                    project_compression_tips=False)
                result.extend(page)
                if len(page) < 100:
                    return result
                offset += len(page)

        ids = {row["id"] for row in rows()}
        current = store.peek_session_id(key)
        if current:
            ids.add(current)
        for sid in ids:
            targets = db.get_session_delete_targets(sid)
            db.delete_session(sid, sessions_dir=store.sessions_dir, exclude_active_write_guards=True)
            for target in {*targets, sid}:
                if db.get_session(target) is not None:
                    raise RuntimeError("Hermes history deletion incomplete")
                store.remove_by_session_id(target)
        if rows() or store.peek_session_id(key):
            raise RuntimeError("Hermes history deletion incomplete")

    async def run_command(self, source: Any, text: str, *, approved: bool = False) -> Optional[str]:
        """Run the gateway slash command *text* for the chat, as a chat user would. Its reply is
        returned, not spoken. None when no reply is available; an accepted queued command retains
        its reply capture until replay."""
        if source.chat_id in self._commands:
            return None  # do not overwrite another command's reply capture
        event = MessageEvent(text=text, message_type=MessageType.COMMAND, source=source,
                             message_id=f"command-{uuid.uuid4().hex}")
        command = _Command(event, approved=approved)
        command.inline = command.started = self._event_session_key(event) in self._active_sessions
        token = self._command_context.set(command)
        self._commands[source.chat_id] = command
        try:
            await self.handle_message(event)
            if command.inline:
                # Hermes dispatches recognized mid-run commands without a processing bracket.
                # An admitted plugin command can instead be queued: retain its capture until replay.
                if command.reply is None and event._gateway_accepted:
                    command.inline = command.started = False
                return command.reply
            if not event._gateway_accepted:
                logger.warning("converse: the gateway did not accept %r", text)
                return None
            await asyncio.wait_for(command.done.wait(), COMMAND_TIMEOUT)
            logger.info("converse: %s -> %s", text, " ".join((command.reply or "").split())[:200])
            return command.reply or ""
        except TimeoutError:
            logger.warning("converse: %r did not finish in %.0fs", text, COMMAND_TIMEOUT)
            return None
        finally:
            self._command_context.reset(token)
            if (self._commands.get(source.chat_id) is command
                    and (command.started or not event._gateway_accepted)):
                self._commands.pop(source.chat_id, None)

    async def send_slash_confirm(self, chat_id: str, title: str, message: str, session_key: str,
                                 confirm_id: str, metadata=None) -> SendResult:
        """Apply an already-given voice approval to Hermes's confirmation for this exact command."""
        from tools import slash_confirm

        command = self._command_context.get() or self._commands.get(chat_id)
        pending = slash_confirm.get_pending(session_key)
        if (command is not None and command.approved and command.started and not command.done.is_set()
                and command.event.source.chat_id == chat_id and self._event_session_key(command.event) == session_key
                and pending is not None and pending["confirm_id"] == confirm_id
                and pending["command"] == await asyncio.to_thread(
                    command_catalog.canonical, command.event.get_command())):
            command.approved = False  # one confirmation, never a persistent opt-out
            command.reply = await slash_confirm.resolve(session_key, confirm_id, "once")
            return SendResult(success=True)
        return await super().send_slash_confirm(chat_id, title, message, session_key, confirm_id, metadata)

    # ── turn bracket ──
    def _own(self, event: MessageEvent) -> Optional[_VoiceTurn]:
        source = getattr(event, "source", None)
        turn = self._turns.get(getattr(source, "chat_id", "") or "")
        for candidate in (turn, turn.after if turn is not None else None):
            if candidate is None:
                continue
            if candidate.event is event or (event.message_id and event.message_id in (
                    candidate.event.message_id, candidate.admitted_id)):
                return candidate
        for candidate in (turn, turn.after if turn is not None else None):
            # Some Hermes queue paths reconstruct the event with an admission id.
            # Keep ownership of a matching replay until it completes or is abandoned.
            if (candidate is not None and not candidate.started and not candidate.admitted_id
                    and event.message_id and not event.get_command() and event.text == candidate.event.text):
                candidate.admitted_id = str(event.message_id)
                return candidate
        return self._abandoned.get(event.message_id or "")

    def abandon(self, turn: _VoiceTurn) -> None:
        """The device moved on; the gateway still owns this turn. Its late output is not spoken."""
        if turn.done.is_set():
            return
        self._abandoned[str(turn.event.message_id)] = turn
        if turn.admitted_id:
            self._abandoned[turn.admitted_id] = turn
        while len(self._abandoned) > 256:
            self._abandoned.pop(next(iter(self._abandoned)))

    async def on_processing_start(self, event: MessageEvent) -> None:
        chat_id = event.source.chat_id
        with self._lock:
            self._processing[chat_id] = self._processing.get(chat_id, 0) + 1
            self._active[chat_id] = str(event.message_id or "")
        command = self._commands.get(chat_id)
        if command is not None and command.event.message_id == event.message_id:
            command.started = True
            self._command_context.set(command)
            return
        turn = self._own(event)
        if turn is None:
            self._server_turns[chat_id] = ServerTurn()
            return
        turn.started = True
        if turn.stopped:  # cancelled while it waited behind another turn
            await self.interrupt_session_activity(turn.session_key, chat_id)

    async def on_processing_complete(self, event: MessageEvent, outcome: ProcessingOutcome) -> None:
        chat_id = event.source.chat_id
        with self._lock:
            left = self._processing.get(chat_id, 0) - 1
            if left > 0:
                self._processing[chat_id] = left
            else:
                self._processing.pop(chat_id, None)
            if self._active.get(chat_id) == str(event.message_id or ""):
                self._active.pop(chat_id, None)
        command = self._commands.get(chat_id)
        if command is not None and command.event.message_id == event.message_id:
            command.done.set()
            self._commands.pop(chat_id, None)
            return
        turn = self._own(event)
        if turn is None:
            server_turn = self._server_turns.pop(chat_id, None)
            if server_turn is not None:
                server_turn.done.set()
        else:
            self._complete_voice_turn(turn, outcome)

    def _complete_voice_turn(self, turn: _VoiceTurn, outcome: ProcessingOutcome) -> None:
        chat_id = turn.event.source.chat_id
        turn.outcome = outcome
        turn.done.set()
        if turn.after is not None and self._turns.get(chat_id) is turn:
            self._turns[chat_id] = turn.after  # the request behind it runs next
        if turn.detached and turn.held_text.strip():
            self._hub.publish(chat_id, turn.held_text.strip(), f"held:{uuid.uuid4().hex}",
                              expires_at=time.time() + OUTPUT_TTL)
        elif turn.barged and not turn.heard and outcome is ProcessingOutcome.SUCCESS:
            # Nobody's words followed it and none of it was heard: it is delivered, as a Telegram
            # reply is, before the answer to what the person said.
            reply = (turn.final or "").strip()
            if reply and reply.upper() != SILENT:
                self._hub.publish(chat_id, reply, f"unheard:{turn.event.message_id}",
                                  expires_at=time.time() + OUTPUT_TTL, next_action="listen", unheard=True)
        for key in (str(turn.event.message_id or ""), turn.admitted_id):
            self._abandoned.pop(key, None)

    # ── outbound ──
    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[dict[str, Any]] = None) -> SendResult:
        # Interim sends are status, never speech.
        if (metadata or {}).get("_interim_send"):
            return SendResult(success=True, message_id=uuid.uuid4().hex)
        notify = bool((metadata or {}).get("notify"))
        command = self._command_context.get()
        if (command is not None and command.event.source.chat_id == chat_id
                and command.started and not command.done.is_set()):
            command.reply = content
            return SendResult(success=True, message_id=uuid.uuid4().hex)
        # A reply names the message it answers: Hermes can start the next queued event before
        # the earlier run's final send, so the chat's active message is only a fallback.
        if (reply_to or self._active.get(chat_id)) in self._abandoned:
            return SendResult(success=True, message_id=uuid.uuid4().hex)  # nobody is waiting for it
        turn = self._turns.get(chat_id)
        if (turn is not None and turn.started and turn.outcome is None
                and (reply_to is None or reply_to in (turn.event.message_id, turn.admitted_id))):
            # The voice turn's own output: its final completes the streamed speech.
            if notify and not turn.stopped:
                self._finish_text(turn, content or "")
            return SendResult(success=True, message_id=uuid.uuid4().hex)
        if not notify and self._processing.get(chat_id):
            return SendResult(success=True, message_id=uuid.uuid4().hex)  # status text, not speech
        server_turn = self._server_turns.get(chat_id)
        text = (server_turn.reply(content or "") if server_turn is not None else content or "").strip()
        next_action = "standby" if server_turn is not None and server_turn.standby else None
        no_barge_in = server_turn is not None and server_turn.no_barge_in
        after_playback = server_turn.after_playback if server_turn is not None else None
        if not text or text.upper() == SILENT:
            if next_action is None and not no_barge_in and after_playback is None:
                return SendResult(success=True, message_id=uuid.uuid4().hex)
            # A silent server-started turn still ends: its `turn_done` carries what the turn
            # asked for, and `no_barge_in` holds for it as for a spoken one.
            text = ""
        event_id = f"send:{uuid.uuid4().hex}"
        status = self._hub.publish(chat_id, text, event_id, expires_at=time.time() + OUTPUT_TTL,
                                   next_action=next_action, no_barge_in=no_barge_in,
                                   after_playback=after_playback)
        if status in ("accepted", "not_attached"):
            # The persistent channel accepts output even without a transport. Nothing is queued
            # for later speech; this receipt does not establish device delivery or playback.
            return SendResult(success=True, message_id=event_id)
        # Expired or saturated output still fails; do not hide an attached device's refusal.
        return SendResult(success=False, error=f"converse device {status}", retryable=status == "busy")

    @staticmethod
    def _finish_text(turn: _VoiceTurn, final: str) -> None:
        """Speak what the stream did not carry. After this the turn's speech is complete."""
        text = final.strip()
        turn.final = final
        if turn.exclusive:
            return
        if not text or text.upper() == SILENT:
            return
        if turn.skip_stream:  # none of this response was spoken
            turn.on_delta(final)
            return
        # Another model call can start between the reply's last delta and this send (Hermes's
        # background review does), so the reply may be the response before the current one.
        streamed = (turn.streamed if turn.streamed.strip() else turn.earlier).lstrip()
        if not streamed.strip():
            turn.on_delta(final)
            return
        for said in (streamed, streamed.rstrip()):
            if text.startswith(said):
                if text[len(said):].strip():
                    turn.on_delta(text[len(said):])
                return
        # Otherwise the final was transformed after streaming; what was said stands.

    # ── prompts a voice turn cannot answer ──
    async def _send_exec_approval_prompt(self, prompt: Any) -> SendResult:
        from tools.approval import resolve_gateway_approval

        choice = self._approval_choice()
        if choice == "ask":
            await self.approvals.begin(prompt)
            return SendResult(success=True, message_id=uuid.uuid4().hex)
        resolved = resolve_gateway_approval(prompt.session_key, choice, request_id=prompt.request_id)
        if not resolved and choice != "deny":
            resolve_gateway_approval(prompt.session_key, "deny", request_id=prompt.request_id)
        return SendResult(success=True, message_id=uuid.uuid4().hex)

    async def send_clarify(self, chat_id: str, question: str, choices: Optional[list], clarify_id: str,
                           session_key: str, metadata: Optional[dict[str, Any]] = None) -> SendResult:
        from tools.clarify_gateway import resolve_gateway_clarify

        resolve_gateway_clarify(clarify_id, "")  # a voice turn cannot answer a clarify form
        return SendResult(success=True, message_id=uuid.uuid4().hex)

    # ── plugin hooks (worker threads) ──
    def _turn_for_session(self, session_id: Any) -> Optional[_VoiceTurn]:
        if not isinstance(session_id, str) or not session_id:
            return None
        with self._lock:
            chat_id = self._session_chats.get(session_id)
            turns = list(self._turns.items())
        if chat_id is None:
            # First turn of a conversation, or compaction rotated the session id mid-turn.
            store = getattr(self, "_session_store", None)
            for candidate, turn in turns:
                if store is not None and store.peek_session_id(turn.session_key) == session_id:
                    chat_id = candidate
                    with self._lock:
                        self._session_chats[session_id] = candidate
                        if len(self._session_chats) > 1024:
                            self._session_chats.pop(next(iter(self._session_chats)))
                    break
        turn = self._turns.get(chat_id) if chat_id else None
        if turn is None or not turn.started or turn.outcome is not None:
            return None
        return turn

    def on_stream_start(self, *, session_id=None, **_: Any) -> None:
        turn = self._turn_for_session(session_id)
        if turn is not None:
            turn.progress_at = time.monotonic()
            if turn.streamed.strip():
                turn.earlier = turn.streamed
                turn.paragraph = not turn.skip_stream  # nothing to part from if that one was skipped
            turn.streamed = ""
            turn.skip_stream = False

    def on_stream_delta(self, *, delta=None, kind="text", session_id=None, **_: Any) -> None:
        turn = self._turn_for_session(session_id)
        if turn is None:
            return
        turn.progress_at = time.monotonic()  # reasoning counts as progress too
        if kind != "text" or not isinstance(delta, str) or not delta:
            return
        if turn.stopped or turn.final is not None or turn.exclusive:
            return
        turn.streamed += delta
        if not turn.skip_stream:
            if turn.paragraph:
                turn.paragraph = False
                turn.on_delta("\n\n")
            turn.on_delta(delta)

    def on_tool_call(self, *, session_id=None, **_: Any) -> None:
        turn = self._turn_for_session(session_id)
        if turn is not None:
            turn.tool_calls += 1
            turn.progress_at = time.monotonic()

    def on_tool_done(self, *, session_id=None, **_: Any) -> None:
        turn = self._turn_for_session(session_id)
        if turn is not None:
            turn.progress_at = time.monotonic()

    def on_api_request(self, *, session_id=None, usage=None, **_: Any) -> None:
        turn = self._turn_for_session(session_id)
        if turn is None:
            return
        turn.progress_at = time.monotonic()
        count = _reasoning_tokens(usage)
        if count is not None:
            turn.reasoning_tokens = (turn.reasoning_tokens or 0) + count


def _reasoning_tokens(usage: Any) -> Optional[int]:
    """Provider-reported reasoning tokens for one model call; None when not reported."""
    if not isinstance(usage, dict):
        return None
    details = usage.get("completion_tokens_details") or usage.get("output_tokens_details")
    for value in (usage.get("reasoning_tokens"), details.get("reasoning_tokens") if isinstance(details, dict) else None):
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


class GatewayTurns:
    """Run one socket's voice turns in its gateway conversation."""

    def __init__(self, adapter: ConverseAdapter, source: Any, session_key: str, *,
                 settle_timeout: float = 10.0) -> None:
        self._adapter = adapter
        self._source = source
        self._session_key = session_key
        self._chat_id = source.chat_id
        self._settle_timeout = settle_timeout
        self._turn: Optional[_VoiceTurn] = None
        self._following: Optional[_VoiceTurn] = None  # the earlier run the turn in flight follows

    @property
    def history(self) -> History:
        """The device conversation's messages in Hermes's session store."""
        return History(getattr(self._adapter, "_session_store", None), self._session_key)

    @property
    def message_key(self) -> Optional[str]:
        """The platform message id of the turn in flight, which Hermes stores with its user message."""
        return str(self._turn.event.message_id) if self._turn is not None else None

    def _run(self) -> Optional[_VoiceTurn]:
        """The run the turn in flight is hearing: an earlier one it follows, else its own."""
        following = self._following
        if following is not None and not following.done.is_set():
            return following
        return self._turn

    @property
    def tool_calls(self) -> int:
        run = self._run()
        return run.tool_calls if run is not None else 0

    @property
    def standby(self) -> bool:
        return any(t is not None and t.standby for t in (self._following, self._turn))

    @property
    def reasoning_tokens(self) -> Optional[int]:
        run = self._run()
        return run.reasoning_tokens if run is not None else None

    @property
    def last_progress(self) -> float:
        """Monotonic time the turn in flight last made progress; 0 before it has."""
        return max((t.progress_at for t in (self._following, self._turn) if t is not None), default=0.0)

    @property
    def settled(self) -> bool:
        return self._turn is None or self._turn.done.is_set()

    async def run_turn(self, *, text: str, on_delta: Callable[[str], None],
                       instructions: Optional[str] = None, turn_id: Optional[str] = None) -> TurnResult:
        adapter = self._adapter
        # The client's turn id is the message's platform id, so replay names the turn as live did.
        turn_id = turn_id or uuid.uuid4().hex
        event = MessageEvent(
            text=text, message_type=MessageType.TEXT, source=self._source, message_id=turn_id,
            channel_prompt=instructions,
            # Device input stays conversational, including text that starts with a slash.
            allow_gateway_control=False)
        turn = _VoiceTurn(event, on_delta, self._session_key)
        earlier, self._turn = self._run(), turn
        self._following = None
        if earlier is not None and not earlier.done.is_set():
            if earlier.barged:
                # The person spoke over a run that is still going. Their words go to Hermes while it
                # runs, as a Telegram message typed mid-run does, and this turn speaks what the
                # conversation says next: the run's next response, then this request's own run
                # if Hermes admits it as one.
                earlier.barged = False
                earlier.on_delta = on_delta
                earlier.skip_stream, earlier.paragraph = True, False
                earlier.after = turn
                self._following = earlier
            else:
                # A stopped turn the gateway has not finished. The gateway serializes the session,
                # so this request is admitted behind it instead of refusing the device.
                adapter.abandon(earlier)
        if self._following is None:
            adapter._turns[self._chat_id] = turn
        try:
            await adapter.handle_message(event)
            if (self._following is None and not event._gateway_accepted
                    and self._session_key not in adapter._active_sessions):
                turn.done.set()
                return TurnResult("", "the gateway did not accept the request", "failed", turn_id)
            following = self._following
            if following is not None:
                await self._wait(following.done, turn.released)
                if (following.done.is_set() and not turn.released.is_set()
                        and not (event._gateway_accepted or turn.started or turn.admitted_id)):
                    # Hermes folded the words into the run (busy_input_mode redirect or steer):
                    # its reply answers them.
                    turn.final, turn.outcome = following.final, following.outcome
                    turn.done.set()
            await self._wait(turn.done, turn.released)
        except asyncio.CancelledError:
            # The host abandoned the turn (deadline / socket closed): never leave it running.
            await asyncio.shield(self.stop())
            raise
        finally:
            if turn.done.is_set() and adapter._turns.get(self._chat_id) is turn:
                adapter._turns.pop(self._chat_id, None)
        if turn.barged:  # its run goes on; what it says next is spoken by whoever follows it
            return TurnResult("", None, "interrupted", turn_id)
        if turn.stopped or not turn.done.is_set():
            return TurnResult(turn.final or "", None, "interrupted", turn_id)
        if turn.outcome is ProcessingOutcome.SUCCESS or turn.final:
            return TurnResult(turn.final or "", None, "completed", turn_id, turn.after_playback)
        if turn.outcome is ProcessingOutcome.CANCELLED:
            return TurnResult("", "agent run was cancelled", "cancelled", turn_id)
        return TurnResult("", "agent run failed", "failed", turn_id)

    @staticmethod
    async def _wait(*events: asyncio.Event) -> None:
        waiters = [asyncio.ensure_future(e.wait()) for e in events]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()

    def release(self, heard: bool) -> None:
        """Barge-in: the person took the floor. Stop listening to the turn in flight without
        stopping its run, so the words they are saying reach Hermes while it runs. *heard*: some
        of the reply's audio had played. A run nobody's words follow is delivered when it ends,
        unless some of it was heard."""
        for turn in (self._following, self._turn):
            if turn is None or turn.done.is_set() or turn.stopped or turn.barged:
                continue
            turn.barged, turn.heard = True, heard
            turn.on_delta = lambda _text: None
            turn.released.set()

    async def wait_for_voice_turn(self) -> None:
        for turn in (self._adapter._server_turns.get(self._chat_id), self._following, self._turn):
            if turn is not None:
                await turn.done.wait()

    def configured_route(self):
        """Profile defaults for voice clients that did not request the model inventory."""
        runner = getattr(self._adapter._message_handler, "__self__", None)
        if not hasattr(runner, "config_path"):
            return {}
        from gateway.run import _load_gateway_config
        cfg = _load_gateway_config(config_path=runner.config_path).get("model")
        if isinstance(cfg, dict):
            return {"model": cfg.get("default") or cfg.get("model"), "provider": cfg.get("provider")}
        return {}

    def model_override(self):
        runner = getattr(self._adapter._message_handler, "__self__", None)
        live = getattr(runner, "_session_model_overrides", {}) or {}
        return live.get(self._session_key) or self._adapter._session_store.get_model_override(self._session_key) or {}

    async def apply_voice_default(self, model, provider):
        self._voice_default = (model, provider)
        if model and not await asyncio.to_thread(self.model_override):
            args = f"{model} --provider {provider}" if provider else model
            await self.run_command(f"/model {args} --session", stop=False)

    def current_model(self, default_route):
        from .reasoning import capability, gateway_levels, level

        override = self.model_override()
        # The configured voice model is applied as a session override, but is still the default.
        # ponytail: compared by name, so a `voice_model` alias Hermes renames reads as an override.
        voice_model, voice_provider = getattr(self, "_voice_default", (None, None))
        is_default = override.get("model") == voice_model and voice_provider in (None, override.get("provider"))
        chosen = None if is_default else override.get("model")
        if override.get("model"):
            model, provider = override["model"], override.get("provider")
        else:
            try:
                defaults = self.configured_route()
            except Exception:
                logger.debug("converse: profile model unavailable", exc_info=True)
                defaults = {}
            model = defaults.get("model") or default_route[0]
            provider = defaults.get("provider")
            if not provider and model == default_route[0]:
                provider = default_route[1]
        runner = getattr(self._adapter._message_handler, "__self__", None)
        resolve = getattr(runner, "_resolve_session_reasoning_config", None)
        peek = getattr(runner, "_peek_session_state", None)
        support, levels = capability(model, provider) if resolve and peek else ("unknown", gateway_levels())
        state = peek(self._session_key) if peek else None
        preference = level(state.conversation.reasoning_override) if state else None
        effective = level(resolve(source=self._source, session_key=self._session_key, model=model or "")) if resolve else None
        return {"model": model, "provider": provider, "model_override": chosen, "reasoning_support": support, "reasoning_levels": levels,
                "reasoning_override": preference, "reasoning_level": effective,
                "pending": False}

    def commands(self) -> list[dict[str, Any]]:
        """The gateway commands this device may name in a ``command`` frame."""
        return command_catalog.catalog()

    def canonical_command(self, name: str) -> Optional[str]:
        """The canonical name of command or alias *name*; None when the gateway has no such command."""
        return command_catalog.canonical(name)

    def session_id(self) -> Optional[str]:
        """Hermes's current session for this device route, including after a reset."""
        return self._adapter._session_store.peek_session_id(self._session_key)

    async def run_command(self, text: str, *, stop: bool = True, approved: bool = False) -> Optional[str]:
        """Run a command, stopping the turn first unless called from its own voice tool."""
        if stop:
            await self.stop()
        return await self._adapter.run_command(self._source, text, approved=approved)

    async def stop(self) -> None:
        """Interrupt the turn in flight (``cancel``, socket close) and wait — bounded — for it to settle."""
        turn = self._turn
        if turn is None or turn.done.is_set():
            return
        if self._adapter.approvals.on_stop(self._chat_id):
            # The device left with an approval pending: the turn keeps waiting for it.
            turn.detached = True
            turn.on_delta = lambda text, _t=turn: setattr(_t, "held_text", _t.held_text + text)
            return
        turn.stopped = True
        following = self._following
        if following is not None and not following.done.is_set():
            following.stopped = True
        if turn.started or following is not None:
            await self._adapter.interrupt_session_activity(self._session_key, self._chat_id)
        try:
            if following is not None and not turn.started:
                await asyncio.wait_for(following.done.wait(), self._settle_timeout)
                if not (turn.event._gateway_accepted or turn.started or turn.admitted_id):
                    turn.done.set()  # its words went into the run that just ended
            await asyncio.wait_for(turn.done.wait(), self._settle_timeout)
        except TimeoutError:
            logger.warning("converse: turn %s did not settle after stop; detaching", turn.event.message_id)
            self._adapter.abandon(turn)
            turn.released.set()


def register_platform(ctx: Any, hub: Any) -> bool:
    """Register the platform and its stream hooks. False when this Hermes cannot host it."""
    from .settings import load_settings

    def factory(config: PlatformConfig) -> ConverseAdapter:
        return ConverseAdapter(config, hub,
                               approval_choice=lambda: load_settings(ctx.get_config).approval_choice)

    try:
        ctx.register_platform(
            name=PLATFORM, label="Converse", adapter_factory=factory,
            check_fn=lambda: True, is_connected=lambda config: True,
            # Every event comes from a socket that already presented the API key.
            trusted_inbound=True,
            # Text status is for a screen. Speech comes from the stream hooks and the final reply.
            display_tier="minimal",
            display_overrides={"streaming": False, "busy_steer_ack_enabled": False},
            emoji="🎙️", allow_update_command=False, pii_safe=True)
    except (AttributeError, TypeError):
        logger.warning("converse: this Hermes cannot register the converse platform", exc_info=True)
        return False

    def forward(name: str) -> Callable[..., None]:
        def hook(**kwargs: Any) -> None:
            adapter = getattr(hub, "gateway", None)
            if adapter is not None:
                getattr(adapter, name)(**kwargs)
        return hook

    hub.gateway_expected = True
    ctx.register_hook("on_stream_start", forward("on_stream_start"))
    ctx.register_hook("on_stream_delta", forward("on_stream_delta"))
    ctx.register_hook("pre_tool_call", forward("on_tool_call"))
    ctx.register_hook("post_tool_call", forward("on_tool_done"))
    ctx.register_hook("post_api_request", forward("on_api_request"))
    return True
