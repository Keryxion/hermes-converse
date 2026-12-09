"""Agent tools that control the voice device whose conversation calls them."""

from __future__ import annotations

import asyncio
from asyncio import timeout
import json
import re
import threading
import time
import uuid
from typing import Any, Callable

TOOLSET = "converse_voice"
PLATFORMS = ("converse",)  # converse_voice defaults on for voice conversations only
GLOBAL_TOOLSET = "converse_global"  # on everywhere: tools that work from any conversation
TONES = ("confirm", "error")
TONE_TTL = 30  # seconds a tone may wait behind queued speech before it is stale
REVIEW_REASON_TIMEOUT = 20

SCHEMAS = {
    "correct_wake_device": {
        "name": "correct_wake_device",
        "description": (
            "Tune server wake selection when the person says another device should have answered. "
            "Give that device's exact name. Corrects this conversation's current wake election, "
            "including follow-up turns, and learns for future elections. Does not transfer the reply. "
            "Only claim it learned when result is ok; not_a_claimant lists the devices that competed."),
        "parameters": {"type": "object", "properties": {
            "device_name": {"type": "string", "description": "The device that should have answered, e.g. Living."}},
            "required": ["device_name"], "additionalProperties": False},
    },
    "client_diagnostics": {
        "name": "client_diagnostics",
        "description": (
            "Read fresh diagnostics from this conversation's voice client: version, build, microphone, "
            "wake detection, playback, etc"
            "Report errors as they are; do not substitute server logs."),
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "command": {
        "name": "command",
        "description": (
            "Voice devices only. Run a gateway command for this conversation (catalog names, aliases "
            "and plugin commands). The person approves every call. Returns the gateway reply for you to "
            "summarize. If denied, say it was not run and stop unless they ask again. "
            "Start over: name new, args []; it applies after your reply has played."),
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "Command name without a slash, such as new."},
            "args": {"type": "array", "items": {"type": "string"},
                     "description": "Command arguments, such as [here, 3] for compress; default []."}},
            "required": ["name"]},
    },
    "set_wake_word": {
        "name": "set_wake_word",
        "description": (
            "Voice devices only. Change this device's wake word. With no phrase, list the available "
            "phrases and the current one. With a listed phrase, switch: it is done only when the result "
            "is ok; otherwise the old wake word stays, so say it did not change."),
        "parameters": {"type": "object", "properties": {
            "phrase": {"type": "string", "description": "A listed phrase, such as Hey Arya."}}},
    },
    "controls": {
        "name": "controls",
        "description": ("Voice devices only. Read or immediately set this device's microphone mute and playback volume. "
                        "Muted devices cannot hear voice requests to unmute. Results are device reports, not guarantees; "
                        "if reported is false or a value differs, do not claim the change succeeded."),
        "parameters": {"type": "object", "properties": {
            "muted": {"type": "boolean", "description": "Mute or unmute the microphone immediately."},
            "volume": {"type": "number", "minimum": 0, "maximum": 1,
                       "description": "Playback volume from 0 (silent) to 1 (maximum)."}},
            "additionalProperties": False},
    },
    "announce": {
        "name": "announce",
        "description": (
            "Speak a message, after a chime, on every other connected voice device (\"announce dinner's "
            "ready\"); not on this one. The result counts devices reached; 0 means nobody heard it."),
        "parameters": {"type": "object", "properties": {
            "message": {"type": "string", "description": "What to say, worded for the listeners."}},
            "required": ["message"]},
    },
    "speak_this": {
        "name": "speak_this",
        "description": (
            "Voice devices only. Say exactly this text. From the first call in a turn, only text given "
            "to this tool is spoken. An empty string says nothing."),
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}},
                       "required": ["text"]},
    },
    "play_tone": {
        "name": "play_tone",
        "description": "Voice devices only. Play a tone: confirm (done) or error (could not do it).",
        "parameters": {"type": "object", "properties": {"tone": {"type": "string", "enum": list(TONES)}},
                       "required": ["tone"]},
    },
    "standby": {
        "name": "standby",
        "description": ("Voice devices only. Return the device to its wake word after this turn's speech. "
                        "Rarely needed: it stops listening by itself after a few seconds of silence. Call it "
                        "only when the person says they are done (\"that's all\", \"good night\"), "
                        "never just because a request is finished: they may add to it."),
        "parameters": {"type": "object", "properties": {}},
    },
    "report_false_wake": {
        "name": "report_false_wake",
        "description": (
            "Voice devices only. Debugging: record that this device woke by mistake. Call it when the person "
            "says they did not call you, or what the wake captured was plainly not meant for you. It also does "
            "what standby does. When the result is ok, say nothing."),
        "parameters": {"type": "object", "properties": {
            "reason": {"type": "string", "description": "Why the wake was false, in a few words."}}},
    },
    "request_review": {
        "name": "request_review",
        "description": (
            "Voice devices only. Mark this recorded conversation for investigation when the person says "
            "'please review this', 'save this for review', or asks to flag a voice problem for review. "
            "Include their reason when given inline. Without a reason this tool asks one short question "
            "and records the answer, or an empty reason if they do not answer. It does not end listening."),
        "parameters": {"type": "object", "properties": {
            "reason": {"type": "string", "description": "What the person wants investigated."}}},
    },
    "no_barge_in": {
        "name": "no_barge_in",
        "description": ("Voice devices only. For this turn only, sound at the microphone does not interrupt "
                        "you; the wake word or a device control does. Call it only when the person says you "
                        "keep cutting yourself off, or your replies keep being cut and what arrives next is "
                        "your own reply or nothing meant for you. Otherwise leave it."),
        "parameters": {"type": "object", "properties": {}},
    },
}


def _result(value: str) -> str:
    return json.dumps({"result": value})


def play_tone_on(hub: Any, conversation_id: str, tone: str) -> None:
    """Play *tone* in the conversation's reply audio: at this point of the running turn's reply,
    else after whatever the device has queued to say."""
    from .loop import Tone

    adapter = hub.gateway
    turn = adapter._turns.get(conversation_id) if adapter is not None else None
    if turn is not None and turn.started and turn.outcome is None and not turn.stopped and not turn.detached:
        turn.on_delta(Tone(tone))
    else:
        hub.publish(conversation_id, "", f"tone:{uuid.uuid4().hex}", expires_at=time.time() + TONE_TTL,
                    transient=True, tones=(tone,))


def make_handlers(hub: Any) -> dict[str, Callable[..., Any]]:
    def device() -> tuple[str, Any]:
        """("", attachment) for a voice device conversation, else (error result, None)."""
        from gateway.session_context import get_session_env

        if get_session_env("HERMES_SESSION_PLATFORM", "") != "converse":
            return "not_a_device", None
        attachment = hub.attachment(get_session_env("HERMES_SESSION_CHAT_ID", ""))
        if attachment is None:
            return "not_attached", None
        return "", attachment

    def turn_of(attachment: Any) -> Any:
        adapter = hub.gateway
        return adapter._turns.get(attachment.conversation_id) if adapter is not None else None

    def server_turn_of(attachment: Any) -> Any:
        adapter = hub.gateway
        return adapter._server_turns.get(attachment.conversation_id) if adapter is not None else None

    def voice_turn_available(turn):
        released = getattr(turn, 'released', None)
        unavailable = released is not None and released.is_set() and getattr(turn, 'after', None) is None
        return (turn.started and turn.outcome is None and not turn.stopped
                and not getattr(turn, 'barged', False) and not getattr(turn, 'detached', False) and not unavailable)

    def speak_this(args: dict, **kw: Any) -> str:
        error, attachment = device()
        if attachment is None:
            return _result(error)
        text = args.get("text")
        turn = turn_of(attachment)
        if turn is None or not turn.started or turn.outcome is not None:
            server_turn = server_turn_of(attachment)
            if server_turn is not None:
                server_turn.speak(text if isinstance(text, str) else "")
            return _result("ok")
        turn.exclusive = True
        if isinstance(text, str) and text.strip() and not turn.stopped:
            turn.on_delta("\n" + text + "\n")
        return _result("ok")

    def announce(args: dict, **kw: Any) -> str:
        from gateway.session_context import get_session_env

        message = args.get("message")
        if not isinstance(message, str) or not message.strip():
            return json.dumps({"error": "message must be the text to announce"})
        # Every attached device but the one whose conversation asked, when a device did.
        caller = (get_session_env("HERMES_SESSION_CHAT_ID", "")
                  if get_session_env("HERMES_SESSION_PLATFORM", "") == "converse" else "")
        return json.dumps({"result": "ok", "devices": hub.announce_all(message.strip(), but=caller)})

    def play_tone(args: dict, **kw: Any) -> str:
        error, attachment = device()
        if attachment is None:
            return _result(error)
        tone = args.get("tone")
        if tone not in TONES:
            return json.dumps({"error": "tone must be confirm or error"})
        play_tone_on(hub, attachment.conversation_id, tone)
        return _result("ok")

    def standby(args: dict, **kw: Any) -> str:
        error, attachment = device()
        if attachment is None:
            return _result(error)
        server_turn = server_turn_of(attachment)
        turn = server_turn or turn_of(attachment)
        if turn is not None:
            turn.standby = True
        if server_turn is None:
            attachment.session.unmute()
        return _result("ok")

    async def report_false_wake(args: dict, **kw: Any) -> str:
        error, attachment = device()
        if attachment is None:
            return _result(error)
        session = attachment.session
        voice_turn = turn_of(attachment)
        server_turn = server_turn_of(attachment)
        with session._state_lock:
            turn_id, claim_id = session._active_turn_id, session._wake_claim_id
            target = (session._wake_capture, turn_id)
        reason = args.get("reason")
        result = await session.report_false_wake(
            attachment.conversation_id, reason if isinstance(reason, str) else "", target=target)
        if result != "ok":
            return _result(result)
        with session._state_lock:
            if (hub.attachment(attachment.conversation_id) is not attachment
                    or session._active_turn_id != turn_id or session._wake_claim_id != claim_id
                    or turn_of(attachment) is not voice_turn or server_turn_of(attachment) is not server_turn):
                return _result("ok")  # The marker committed; its requester no longer owns the exchange.
            if server_turn is not None:
                server_turn.speak("")
                server_turn.standby = True
            elif voice_turn is not None and voice_turn_available(voice_turn):
                voice_turn.exclusive = voice_turn.standby = True
                session.unmute()
        return _result("ok")

    def no_barge_in(args: dict, **kw: Any) -> str:
        error, attachment = device()
        if attachment is None:
            return _result(error)
        server_turn = server_turn_of(attachment)
        if server_turn is not None:
            server_turn.no_barge_in = True
        else:
            attachment.session.ignore_microphone(muted=False)
        return _result("ok")

    async def correct_wake_device(args: dict, **kw: Any) -> str:
        error, attachment = device()
        if attachment is None:
            return _result(error)
        name = args.get("device_name")
        if not isinstance(name, str) or not name.strip():
            return _result("bad_device_name")
        if attachment.correct_wake is None:
            return _result("selection_disabled")
        from gateway.session_context import get_session_env
        turn_id = get_session_env("HERMES_SESSION_MESSAGE_ID", "")
        return json.dumps(await asyncio.wrap_future(attachment.correct_wake(name.strip(), turn_id)))

    async def request_review(args: dict, **kw: Any) -> str:
        error, attachment = device()
        if attachment is None:
            return _result(error)
        session = attachment.session
        reason = args.get("reason")
        reason = reason.strip() if isinstance(reason, str) else ""
        capture_id = getattr(session, '_diagnostic_capture_id', None)
        turn_id = session._active_turn_id
        if not any(r._queue is not None and not r._disarmed for r in session._diagnostic_recordings):
            return _result("recording_off")
        if not reason:
            async def ask():
                from .loop import Aside
                if session.answer_hook is not None:
                    return "busy", ""
                answer = asyncio.get_running_loop().create_future()
                def take(text):
                    if not answer.done():
                        answer.set_result(str(text))
                    return True
                previous_playback = session.playback_until
                accepted = guarded = False
                try:
                    turn = turn_of(attachment)
                    if turn is not None:
                        if not voice_turn_available(turn):
                            return "busy", ""
                        session.answer_hook, session.answer_taken = take, False
                        session.playback_until = float('inf')
                        guarded = True
                        delivered = asyncio.get_running_loop().create_future()
                        turn.on_delta(Aside("What should I look at?\n", delivered=delivered))
                        try:
                            if not await asyncio.wait_for(delivered, REVIEW_REASON_TIMEOUT):
                                return "busy", ""
                        except TimeoutError:
                            return "busy", ""
                        accepted = True
                    else:
                        started = asyncio.get_running_loop().create_future()
                        delivered = asyncio.get_running_loop().create_future()
                        def queued_start():
                            nonlocal previous_playback, guarded
                            if started.done() or session.answer_hook is not None:
                                return False  # The caller expired or another question owns the answer hook.
                            previous_playback = session.playback_until
                            session.answer_hook, session.answer_taken = take, False
                            session.playback_until = float('inf')
                            guarded = True
                            started.set_result(True)
                            return True
                        async def played():
                            if not delivered.done():
                                delivered.set_result(True)
                        def dropped():
                            if not started.done():
                                started.set_result(False)
                            if not delivered.done():
                                delivered.set_result(False)
                        result = hub.publish(attachment.conversation_id, "What should I look at?",
                                    f"review:{uuid.uuid4().hex}", expires_at=time.time() + REVIEW_REASON_TIMEOUT,
                                    transient=True, next_action="listen", after_playback=played,
                                    on_dequeue=queued_start, on_drop=dropped)
                        if result != "accepted":
                            return result, ""
                        try:
                            began = await asyncio.wait_for(started, REVIEW_REASON_TIMEOUT)
                        except TimeoutError:
                            return "busy", ""
                        if not began or not await delivered:
                            return "busy", ""
                        accepted = True
                    async with timeout(REVIEW_REASON_TIMEOUT):
                        return "accepted", await answer
                except TimeoutError:
                    return "accepted", ""
                finally:
                    if not accepted and guarded and session.playback_until == float('inf'):
                        session.playback_until = previous_playback
                    if session.answer_hook is take:
                        session.answer_hook = None
            result, reason = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(ask(), session._worker.get_loop()))
            if result != "accepted":
                return _result(result)
        return _result(await session.request_review(
            attachment.conversation_id, reason, capture_id=capture_id, turn_id=turn_id))

    async def controls(args: dict, **kw: Any) -> str:
        from .admin import _is_level

        error, attachment = device()
        if attachment is None or attachment.controls is None:
            return _result(error or "not_attached")
        if set(args) - {"muted", "volume"}:
            return json.dumps({"error": "unknown controls field"})
        if "muted" in args and not isinstance(args["muted"], bool):
            return json.dumps({"error": "muted must be a boolean"})
        if "volume" in args and not _is_level(args["volume"]):
            return json.dumps({"error": "volume must be a number from 0 to 1"})
        result = await asyncio.wrap_future(attachment.controls(args))
        return json.dumps(result)

    async def command(args: dict, **kw: Any) -> str:
        error, attachment = device()
        if attachment is None or attachment.command is None:
            return _result(error or "not_attached")
        name, argv = args.get("name"), args.get("args", [])
        if (not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_-]{1,40}", name)
                or not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv)):
            return _result("bad_command")
        from gateway.platforms.base_exec_approval import approval_timeout_seconds

        result = await asyncio.wrap_future(attachment.command(name, list(argv), approval_timeout_seconds()))
        if result == "denied":
            return json.dumps({"result": "denied", "message": (
                "The person did not approve this call. Acknowledge that it was not run and stop. "
                "Only ask again if the person explicitly renews the request.")})
        return _result(result)

    async def client_diagnostics(args: dict, **kw: Any) -> str:
        error, attachment = device()
        if attachment is None or attachment.diagnostics is None:
            return json.dumps({"error": error or "not_attached"})
        result = await asyncio.wrap_future(attachment.diagnostics())
        return json.dumps(result, ensure_ascii=False)

    async def set_wake_word(args: dict, **kw: Any) -> str:
        error, attachment = device()
        if attachment is None:
            return _result(error or "not_attached")
        if attachment.wake_word is None:  # the device sent no wake_word_format
            return json.dumps({"result": "failed", "error": "model_unavailable"})
        phrase = args.get("phrase")
        if phrase is not None and (not isinstance(phrase, str) or not phrase.strip()):
            return json.dumps({"error": "phrase must be a listed wake phrase"})
        result = await asyncio.wrap_future(attachment.wake_word(phrase.strip() if phrase else None))
        return json.dumps(result, ensure_ascii=False)

    return {"correct_wake_device": correct_wake_device, "announce": announce, "speak_this": speak_this,
            "play_tone": play_tone, "standby": standby,
            "no_barge_in": no_barge_in, "command": command, "client_diagnostics": client_diagnostics,
            "set_wake_word": set_wake_word, "controls": controls, "report_false_wake": report_false_wake,
            "request_review": request_review}


def register_converse_tool(ctx: Any, **kw: Any) -> None:
    """Register a tool in the converse_voice toolset, on for voice conversations only.

    Hermes enables a plugin toolset on every platform until a user chooses, and scopes it only when
    every tool in it names its platforms. A Hermes without ``default_platforms`` rejects the keyword;
    the tool then registers unscoped.
    """
    try:
        ctx.register_tool(toolset=TOOLSET, default_platforms=PLATFORMS, **kw)
    except TypeError:
        ctx.register_tool(toolset=TOOLSET, **kw)


def register_tools(ctx: Any, hub: Any) -> None:
    for name, handler in make_handlers(hub).items():
        kw = dict(name=name, schema=SCHEMAS[name], handler=handler, description=SCHEMAS[name]["description"],
                  emoji="🎙️", is_async=asyncio.iscoroutinefunction(handler))
        if name == "announce":
            ctx.register_tool(toolset=GLOBAL_TOOLSET, **kw)
        else:
            register_converse_tool(ctx, **kw)

    # Authorize a successful tool's deliberate silence before Hermes retries an empty completion.
    # Keep intent scoped to the exact agent turn, including server-started turns.
    silent_turns: dict[tuple[str, str], bool] = {}
    lock = threading.Lock()

    def post_tool_call(*, tool_name=None, args=None, result=None, session_id=None, turn_id=None, **kw):
        if tool_name == "report_false_wake":
            args = {"text": ""}  # an accepted report silences the turn, as speak_this("") does
        elif tool_name != "speak_this":
            return
        if not session_id or not turn_id or not isinstance(args, dict):
            return
        try:
            value = json.loads(result) if isinstance(result, str) else result
        except (ValueError, TypeError):
            return
        if not isinstance(value, dict) or value.get("result") != "ok" or not isinstance(args.get("text"), str):
            return
        key = (session_id, turn_id)
        with lock:
            silent_turns[key] = silent_turns.get(key, True) and not args["text"].strip()

    def accept_empty_reply(*, session_id=None, turn_id=None, platform=None, **kw):
        if platform != "converse" or not session_id or not turn_id:
            return None
        with lock:
            return True if silent_turns.get((session_id, turn_id)) is True else None

    def transform_llm_output(*, response_text="", session_id=None, turn_id=None, platform=None, **kw):
        if platform != "converse" or not session_id or not turn_id:
            return None
        with lock:
            silent = silent_turns.pop((session_id, turn_id), False)
        if silent and response_text == "(empty)":
            return "[SILENT]"
        return None

    def on_session_end(*, session_id=None, turn_id=None, **kw):
        with lock:
            silent_turns.pop((session_id, turn_id), None)

    register_hook = getattr(ctx, "register_hook", None)
    if register_hook is not None:
        register_hook("post_tool_call", post_tool_call)
        register_hook("accept_empty_reply", accept_empty_reply)
        register_hook("transform_llm_output", transform_llm_output)
        register_hook("on_session_end", on_session_end)
