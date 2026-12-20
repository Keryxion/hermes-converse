"""A socket end to end with its voice turns running in a gateway conversation."""

from __future__ import annotations

import asyncio
import time

import pytest

from hermes_converse.named import DeviceStore
from tests.test_arbitrate_integration import _patch
from tests.test_route import API_KEY, Harness, _collect_turn, _speech_then_silence_pcm, _start_msg

NOTIFY = {"notify": True}


async def _connect(client, **start):
    ws = await client.ws_connect("/v1/audio/converse")
    start.setdefault("assistant_name", "Arya")
    start.setdefault("device_name", "Den Echo")
    await ws.send_str(_start_msg(key=API_KEY, transcripts=True, **{k: v for k, v in start.items() if v}))
    return ws, await ws.receive_json(timeout=3)


async def _say(ws):
    for chunk in _speech_then_silence_pcm():
        await ws.send_bytes(chunk)
    return await _collect_turn(ws)


async def test_voice_turn_runs_in_the_gateway_conversation(tmp_path, monkeypatch):
    fake = _patch(monkeypatch)
    async with Harness(fake, device_store=DeviceStore(tmp_path / "devices.db")) as client:
        ws, ready = await _connect(client)
        assert ready["type"] == "ready" and ready["device_name"] == "Den Echo" and ready["recipient_id"]
        frames, pcm = await _say(ws)
        kinds = [f["type"] for f in frames]
        assert kinds[:3] == ["state", "thinking", "transcript"] and "speaking" in kinds and kinds[-1] == "turn_done"
        assert pcm
        spoken = next(f for f in frames if f["type"] == "transcript" and f["role"] == "assistant")
        assert spoken["text"] == "Hello."
        await ws.close()
    (turn,) = fake.turns
    assert turn["text"] == "hello" and turn["status"] == "completed"
    assert turn["chat_name"] == "Arya: Den Echo" and turn["user_name"] == "Den Echo"
    assert turn["user_id"] == ready["recipient_id"]
    assert "Your name is Arya" in turn["instructions"] and '"device_name": "Den Echo"' in turn["instructions"]


async def test_typed_runs_in_gateway_without_microphone(tmp_path, monkeypatch):
    fake = _patch(monkeypatch)
    async with Harness(fake, device_store=DeviceStore(tmp_path / "devices.db")) as client:
        ws, ready = await _connect(client)
        await ws.send_json({"type": "typed", "text": "  Send diagnostic report  "})
        frames, pcm = await _collect_turn(ws)
        assert pcm
        assert any(f["type"] == "transcript" and f["role"] == "user"
                   and f["text"] == "Send diagnostic report" for f in frames)
        assert frames[-1]["type"] == "turn_done"
        await ws.close()
    (turn,) = fake.turns
    assert turn["text"] == "Send diagnostic report"
    assert turn["user_id"] == ready["recipient_id"]
    assert turn["reply_expected"] is None  # typed to the assistant: Hermes owes a reply


async def test_typed_ignores_unusable_text_and_keeps_socket(monkeypatch):
    fake = _patch(monkeypatch)
    async with Harness(fake) as client:
        ws, _ = await _connect(client)
        await ws.send_json({"type": "typed"})
        for text in [None, 5, False, [], {}, "", "  "]:
            await ws.send_json({"type": "typed", "text": text})
        await ws.send_json({"type": "typed", "text": "hello"})
        frames, _ = await _collect_turn(ws)
        assert all(f["type"] not in {"error", "typed_ack", "text_ack"} for f in frames)
        await ws.close()
    assert [turn["text"] for turn in fake.turns] == ["hello"]


async def test_typed_has_no_custom_size_limit_or_deduplication(monkeypatch):
    fake = _patch(monkeypatch)
    async with Harness(fake) as client:
        ws, _ = await _connect(client)
        text = "🙂" * 32769
        for _ in range(2):
            await ws.send_json({"type": "typed", "text": text})
            await _collect_turn(ws)
        await ws.close()
    assert [turn["text"] for turn in fake.turns] == [text, text]


async def test_typed_waits_for_active_turn(monkeypatch):
    fake = _patch(monkeypatch)
    fake.hang = True
    async with Harness(fake) as client:
        ws, _ = await _connect(client)
        for chunk in _speech_then_silence_pcm():
            await ws.send_bytes(chunk)
        while not fake.turns:
            await ws.receive_json(timeout=3)
        await ws.send_json({"type": "typed", "text": "follow up"})
        # The command response fences the typed frame's arrival while speech is still running.
        await ws.send_json({"type": "commands"})
        while (await ws.receive_json(timeout=3))["type"] != "commands":
            pass
        assert len(fake.turns) == 1
        fake.hang = False
        await _collect_turn(ws)
        await _collect_turn(ws)
        await ws.close()
    assert [turn["text"] for turn in fake.turns] == ["hello", "follow up"]
    assert [turn["reply_expected"] for turn in fake.turns] == [False, None]  # spoken, then typed


async def test_reconnect_keeps_the_same_gateway_conversation(tmp_path, monkeypatch):
    fake = _patch(monkeypatch)
    async with Harness(fake, device_store=DeviceStore(tmp_path / "devices.db")) as client:
        ws, first = await _connect(client)
        await _say(ws)
        await ws.close()
        ws, second = await _connect(client)
        assert second["recipient_id"] == first["recipient_id"]
        await ws.close()
    assert len(fake.store.ids) == 1


async def test_scheduled_reply_is_spoken_on_the_attached_device(tmp_path, monkeypatch):
    fake = _patch(monkeypatch)
    harness = Harness(fake, device_store=DeviceStore(tmp_path / "devices.db"))
    async with harness as client:
        ws, _ = await _connect(client)
        chat_id = next(iter(fake.store.ids)).rsplit(":", 1)[-1]
        sent = await harness.adapter.send(chat_id, "Your timer is done.", metadata=NOTIFY)
        assert sent.success
        frames, pcm = await _collect_turn(ws)
        assert pcm and frames[-1] == {"type": "turn_done", "turn_id": frames[-1]["turn_id"],
                                      "next_action": "standby"}
        assert any(f["type"] == "transcript" and f["text"] == "Your timer is done." for f in frames)
        await ws.close()
        gone = await harness.adapter.send(chat_id, "Anyone?", metadata=NOTIFY)
        assert gone.success and gone.error is None
        ws, _ = await _connect(client)
        with pytest.raises(asyncio.TimeoutError):
            await ws.receive_json(timeout=0.1)
        await ws.close()


async def test_closing_the_socket_keeps_the_turn_in_the_gateway(tmp_path, monkeypatch):
    fake = _patch(monkeypatch)
    fake.hang = True
    harness = Harness(fake, device_store=DeviceStore(tmp_path / "devices.db"))
    async with harness as client:
        ws, _ = await _connect(client)
        for chunk in _speech_then_silence_pcm():
            await ws.send_bytes(chunk)
        while not fake.turns:
            await asyncio.sleep(0.01)
        await ws.close()
        for _ in range(100):
            if harness.route.hub.detached:
                break
            await asyncio.sleep(0.01)
        assert harness.route.hub.detached and not fake.stopped
        fake.hang = False
        for _ in range(100):
            if fake.turns[0]["status"] == "completed":
                break
            await asyncio.sleep(0.01)
        assert fake.turns[0]["status"] == "completed"


async def test_a_socket_cannot_name_its_own_conversation(tmp_path, monkeypatch):
    """There is no client-chosen conversation: the names alone select it."""
    fake = _patch(monkeypatch)
    async with Harness(fake, device_store=DeviceStore(tmp_path / "devices.db")) as client:
        _, refused = await _connect(client, conversation_id="voice_nope")
        assert refused == {"type": "error", "error": "bad_start"}
    assert not fake.store.ids


async def test_device_is_refused_when_the_platform_is_not_hosted(tmp_path, monkeypatch):
    fake = _patch(monkeypatch)
    harness = Harness(fake, device_store=DeviceStore(tmp_path / "devices.db"))
    async with harness as client:
        await harness.adapter.disconnect()
        _, refused = await _connect(client)
        assert refused == {"type": "error", "error": "conversation_unavailable"}


async def test_reconnecting_during_a_turn_is_told_where_it_stands(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    path = tmp_path / "CONVERSE.md"
    path.write_text("Before reconnect.", encoding="utf-8")
    fake = _patch(monkeypatch)
    fake.hang, fake.tool_calls = True, 2
    harness = Harness(fake, device_store=DeviceStore(tmp_path / "devices.db"))
    async with harness as client:
        ws, _ = await _connect(client)
        for chunk in _speech_then_silence_pcm():
            await ws.send_bytes(chunk)
        live = []
        while not any(f["type"] == "transcript" and f["role"] == "assistant" for f in live):
            live.append(await ws.receive_json(timeout=3))
        turn_id = live[0]["turn_id"]
        user = next(f for f in live if f["type"] == "transcript" and f["role"] == "user")
        await ws.close()
        for _ in range(100):
            if harness.route.hub.detached:
                break
            await asyncio.sleep(0.01)
        path.write_text("After reconnect.", encoding="utf-8")
        ws, ready = await _connect(client)
        assert ready["type"] == "ready"
        # The replay names the turn as live did, and holds its user message only.
        replayed = await ws.receive_json(timeout=3)
        assert replayed == {**user, "replay": True}
        so_far = await ws.receive_json(timeout=3)
        assert so_far == {"type": "transcript", "role": "assistant", "turn_id": turn_id,
                          "text": "Hello.", "replay": True}
        state = await ws.receive_json(timeout=3)
        assert (state["type"], state["state"], state["turn_id"]) == ("state", "thinking", turn_id)
        thinking = await ws.receive_json(timeout=3)
        assert (thinking["type"], thinking["turn_id"], thinking["tool_calls"]) == ("thinking", turn_id, 2)
        fake.hang = False
        rest, _ = await _collect_turn(ws)
        closing = next(f for f in rest if f["type"] == "transcript")
        assert closing["text"] == "" and closing["message_id"] and closing["turn_id"] == turn_id
        assert rest[-1] == {"type": "turn_done", "turn_id": turn_id}
        (resumed,) = fake.turns
        assert "Before reconnect." in resumed["instructions"]
        await _say(ws)
        assert "After reconnect." in fake.turns[1]["instructions"]
        assert "Before reconnect." not in fake.turns[1]["instructions"]
        await ws.close()


async def test_opus_the_server_cannot_set_up_is_audio_unavailable(tmp_path, monkeypatch):
    fake = _patch(monkeypatch)

    def missing():
        raise OSError("Opus audio requires the system libopus library")
    monkeypatch.setattr("hermes_converse.opus._library", missing)
    async with Harness(fake, device_store=DeviceStore(tmp_path / "devices.db")) as client:
        ws, refused = await _connect(client, audio_format="opus")
        assert refused == {"type": "error", "error": "audio_unavailable"}
        assert (await ws.receive(timeout=3)).data == 4503
        _, ready = await _connect(client)  # PCM16 is unaffected
        assert ready["type"] == "ready" and ready["output"]["format"] == "pcm16"


async def test_say_sends_no_transcript(tmp_path, monkeypatch):
    fake = _patch(monkeypatch)
    async with Harness(fake, device_store=DeviceStore(tmp_path / "devices.db")) as client:
        ws, _ = await _connect(client)
        await ws.send_json({"type": "say", "text": "Say hey Arya to talk to me."})
        frames, pcm = await _collect_turn(ws)
        assert pcm and [f["type"] for f in frames if f["type"] == "transcript"] == []
        assert frames[-1]["next_action"] == "standby"
        await ws.close()


@pytest.mark.parametrize("fresh_piece", [False, True])
async def test_reconnect_during_paced_reply_only_speaks_fresh_text(tmp_path, monkeypatch, fresh_piece):
    """Real sockets replace a driver while it holds an old PCM chunk for pacing."""
    from aiohttp import web
    from hermes_converse import loop, speech

    fake = _patch(monkeypatch)
    fake.hang, fake.after_hang = True, ("Fresh.",) if fresh_piece else ()
    old_first = b"\x11\x11" * 48000  # oversized: the remainder must wait after its first packet
    old_pending, fresh = b"\x22\x22" * 240, b"\x33\x33" * 240

    class Streamer:
        sample_rate = 24000

        def stream(self, text):
            yield from [fresh] if "Fresh" in text else [old_first, old_pending]

    monkeypatch.setattr(speech, "streaming_provider", lambda cfg: Streamer())
    monkeypatch.setattr(loop, "MAX_AUDIO_LEAD_SECONDS", 1.0)
    harness = Harness(fake, device_store=DeviceStore(tmp_path / "devices.db"))
    async with harness as client:
        ws, first = await _connect(client)
        for chunk in _speech_then_silence_pcm():
            await ws.send_bytes(chunk)
        while True:
            message = await ws.receive(timeout=3)
            if message.type == web.WSMsgType.BINARY:
                assert message.data == old_first[:48000]  # one-second budget, then a paced remainder
                break
        # The first PCM packet filled the lead; the rest of this oversized chunk is paced.
        await asyncio.sleep(0.05)
        replacement, ready = await _connect(client)
        assert ready["recipient_id"] == first["recipient_id"]
        replay = []
        while not replay or replay[-1]["type"] != "thinking":
            replay.append(await replacement.receive_json(timeout=3))
        assert any(f.get("replay") and f.get("text") == "Hello." for f in replay)
        assert any(f.get("state") == "thinking" for f in replay)
        fake.hang = False
        frames, pcm = await _collect_turn(replacement)
        assert pcm == ([fresh] if fresh_piece else [])
        fresh_index = len(frames)
        if fresh_piece:
            fresh_index = next(i for i, f in enumerate(frames)
                               if f["type"] == "transcript" and f.get("text", "").endswith("Fresh."))
        assert not any(f["type"] == "speaking" or f.get("state") == "speaking"
                       for f in frames[:fresh_index])
        assert sum(f["type"] == "speaking" for f in frames) == fresh_piece
        assert frames[-1]["type"] == "turn_done"
        assert len(fake.turns) == 1 and fake.turns[0]["status"] == "completed"
        await replacement.close()
        await ws.close()


async def test_detached_completion_keeps_full_normalized_turn_log(tmp_path, monkeypatch):
    import json
    from hermes_converse import _server_recording as recording
    from tests.test_recording_privacy import configure
    configure(monkeypatch, tmp_path)
    fake = _patch(monkeypatch)
    fake.deltas = ('  <think>private reasoning</think>Before the client disconnects.', ' buffered')
    fake.after_hang = (' during detach.', ' After.')
    fake.hang = True
    harness = Harness(fake, device_store=DeviceStore(tmp_path / 'devices.db'))
    async with harness as client:
        ws, _ = await _connect(client)
        for chunk in _speech_then_silence_pcm():
            await ws.send_bytes(chunk)
        async with asyncio.timeout(5):
            while True:
                frame = await ws.receive_json()
                if frame.get('type') == 'transcript' and frame.get('role') == 'assistant':
                    assert frame['text'].strip() == 'Before the client disconnects.'
                    break
        await ws.close()
        async with asyncio.timeout(5):
            while not harness.route.hub.detached:
                await asyncio.sleep(.01)
        entry = next(iter(harness.route.hub.detached.values()))
        fake.hang = False
        async with asyncio.timeout(5):
            while not (recording.ROOT / 'turns.jsonl').exists():
                await asyncio.sleep(.01)
        await entry.relay.wait_recordings()
        rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
        assert len(rows) == 1
        assert rows[0]['transcript'] == 'hello'
        assert rows[0]['reply'] == 'Before the client disconnects. buffered during detach. After.'
        assert rows[0]['capture_id']
        assert len(list(recording.ROOT.glob('input-*.jsonl'))) == 1


async def test_client_standby_report_starts_wake_deadline(monkeypatch):
    fake = _patch(monkeypatch)
    harness = Harness(fake)
    async with harness as client:
        ws, _ = await _connect(client)
        session = next(iter(harness.route.hub._attachments.values())).session
        session._wake_capture = {'capture_id': 'a' * 32, 'claim_id': 'wake'}
        session.set_quiet_interval(.03)
        session._account_received_silence()
        assert session._wake_report_deadline is None
        reported = asyncio.Event()
        end_exchange = session.end_exchange
        def observe_standby(turn_id=None):
            end_exchange(turn_id)
            reported.set()
        monkeypatch.setattr(session, 'end_exchange', observe_standby)
        await ws.send_json({'type': 'state', 'state': 'standby'})
        async with asyncio.timeout(3):
            while session._wake_report_deadline is None:
                await asyncio.sleep(.01)
        deadline = session._wake_report_deadline
        assert 29 < deadline - time.monotonic() <= 30
        reported.clear()
        await ws.send_json({'type': 'state', 'state': 'standby'})
        await asyncio.wait_for(reported.wait(), 3)
        assert session._wake_report_deadline == deadline
        await ws.close()


async def test_reconnect_does_not_wait_for_sample_preservation(tmp_path, monkeypatch):
    from hermes_converse import _server_recording as recording
    from tests.test_recording_privacy import configure
    configure(monkeypatch, tmp_path)
    fake = _patch(monkeypatch)
    fake.hang = True
    started, release = asyncio.Event(), asyncio.Event()
    async def paused_preservation(self, *args):
        started.set()
        await release.wait()
    monkeypatch.setattr(recording.ServerRecording, '_preserve', paused_preservation)
    harness = Harness(fake, device_store=DeviceStore(tmp_path / 'devices.db'))
    async with harness as client:
        ws, _ = await _connect(client)
        for chunk in _speech_then_silence_pcm():
            await ws.send_bytes(chunk)
        async with asyncio.timeout(5):
            while not fake.turns:
                await asyncio.sleep(.01)
        session = next(iter(harness.route.hub._attachments.values())).session
        recorder = next(iter(session._diagnostic_recordings))
        recorder.diagnostic({'type': 'false_wake', 'capture_id': 'a' * 32,
                             'claim_id': 'wake', 'turn_id': 'report'})
        try:
            await asyncio.wait_for(started.wait(), 3)
            await ws.close()
            async with asyncio.timeout(3):
                while not harness.route.hub.detached:
                    await asyncio.sleep(.01)
            replacement, ready = await _connect(client)
            assert ready['type'] == 'ready'
            assert next(iter(harness.route.hub._attachments.values())).session is session
            assert not release.is_set()
        finally:
            release.set()
            fake.hang = False
            await recorder.wait_closed()
        await replacement.send_json({'stop': True})
        await replacement.close()


@pytest.mark.parametrize('pending', [False, True])
async def test_stale_standby_does_not_end_new_exchange(monkeypatch, pending):
    fake = _patch(monkeypatch)
    harness = Harness(fake)
    async with harness as client:
        ws, _ = await _connect(client)
        session = next(iter(harness.route.hub._attachments.values())).session
        session.begin_turn('old')
        session.end_turn()
        session.note_claim('new-wake')
        session.note_wake('new-wake', 'Arya')
        session._wake_capture = {'capture_id': 'a' * 32, 'claim_id': 'new-wake'}
        if not pending:
            session.begin_turn('new')
        session.record_next_action('listen')
        received = asyncio.Event()
        end_exchange = session.end_exchange
        def observe(turn_id=None):
            end_exchange(turn_id)
            received.set()
        monkeypatch.setattr(session, 'end_exchange', observe)
        await ws.send_json({'type': 'state', 'turn_id': 'old', 'state': 'standby'})
        await asyncio.wait_for(received.wait(), 3)
        assert session._wake_report_deadline is None
        assert session.exchange_listening()
        assert session._claim_id == 'new-wake'
        received.clear()
        frame = {'type': 'state', 'state': 'standby'}
        if not pending:
            frame['turn_id'] = 'new'
        await ws.send_json(frame)
        await asyncio.wait_for(received.wait(), 3)
        assert session._wake_report_deadline is not None
        assert not session.exchange_listening()
        await ws.close()
