"""`report_false_wake`: the diagnostic recording names the capture a wake opened as a negative sample."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from hermes_converse import _server_recording as recording
from hermes_converse.conversation import ConversationHub
from hermes_converse.loop import ConverseSession
from hermes_converse.voice_tools import make_handlers, register_tools
from tests.test_mic_hold import SPEECH, pcm_block
from tests.test_recording_privacy import configure


@pytest.fixture
def den(monkeypatch):
    env = {"HERMES_SESSION_PLATFORM": "converse", "HERMES_SESSION_CHAT_ID": "den"}
    monkeypatch.setattr("gateway.session_context.get_session_env", lambda key, default="": env.get(key, default))
    session = ConverseSession(np, vad_model='energy', transcribe=lambda path: 'and now the weather')
    session.device_name = 'Den'
    for _ in range(30):
        session._detector.feed(pcm_block(60), False)
    hub = ConversationHub()
    hub.attach("den", session)
    turn = SimpleNamespace(started=True, outcome=None, stopped=False, exclusive=False, standby=False, mute=False)
    hub.gateway = SimpleNamespace(_turns={"den": turn}, _server_turns={})

    async def report(**args):
        # Hermes runs a plain tool handler on a worker thread.
        return json.loads(await asyncio.to_thread(make_handlers(hub)["report_false_wake"], args))["result"]

    return SimpleNamespace(session=session, turn=turn, report=report, env=env)


async def heard(session, record=lambda pcm: None):
    """One utterance through the real capture path, then its turn begins."""
    # The silence runs past a wake capture's longest pause.
    session.feed_audio(np.concatenate([pcm_block(level) for level in SPEECH + [60] * 200]).tobytes(), record)
    async with asyncio.timeout(5):
        while session.transcripts.empty():
            await asyncio.sleep(0.01)
    session.transcripts.get_nowait()


def wake(session, claim='w1'):
    session.note_claim(claim)
    session.note_wake(claim, 'Hey Arya')


def _label_failure_evidence(receipts):
    files = []
    for path in sorted(recording.ROOT.glob('*.jsonl')):
        entry = {'name': path.name}
        try:
            stat = path.stat()
            entry.update(size=stat.st_size, mtime_ns=stat.st_mtime_ns)
            boundaries = []
            for line in path.read_text().splitlines():
                row = json.loads(line); frame = row.get('frame', {})
                if row.get('event') in ('recording_started', 'recording_ended'):
                    boundaries.append({key: row.get(key) for key in ('event', 'unix_ms', 'reason')})
                elif frame.get('type') in ('capture_started', 'capture_finished', 'false_wake'):
                    boundaries.append(dict(event=row.get('event'), unix_ms=row.get('unix_ms'),
                        received_unix_ms=row.get('received_unix_ms'),
                        frame={key: frame[key] for key in ('type', 'capture_id', 'turn_id', 'claim_id',
                                                         'wake', 'outcome') if key in frame}))
            entry['boundaries'] = boundaries
        except (OSError, ValueError) as exc:
            entry['read_error'] = type(exc).__name__
        files.append(entry)
    return json.dumps({'delivery': receipts, 'all_jsonl': files}, sort_keys=True)


async def test_the_report_names_the_wake_capture_even_from_a_follow_up(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    receipts = []
    diagnostic = recorder.diagnostic
    def observe_delivery(frame):
        if frame.get('type') != 'false_wake':
            return diagnostic(frame)
        queue = recorder._queue
        receipt = dict(point='diagnostic_callback', unix_ns=time.time_ns(), thread=threading.get_ident(),
                       queue_open=queue is not None, disarmed=recorder._disarmed,
                       queue_before=queue.qsize() if queue is not None else None)
        diagnostic(frame)
        receipt.update(queue_after=queue.qsize() if queue is not None else None,
                       still_open=recorder._queue is queue and queue is not None,
                       close_reason=recorder._close_reason)
        receipts.append(receipt)
    monkeypatch.setattr(recorder, 'diagnostic', observe_delivery)
    write = recorder._write_if_armed
    def observe_write(operation, *args):
        item = args[0] if args else None
        frame = item.get('frame', {}) if isinstance(item, dict) else {}
        if frame.get('type') != 'false_wake':
            return write(operation, *args)
        files = operation.__self__
        receipt = dict(point='writer', unix_ns=time.time_ns(), thread=threading.get_ident(),
                       capture_closed=frame.get('capture_id') in files.closed_captures,
                       turn_closed=frame.get('turn_id') in files.closed_turns,
                       active=files.active, stem_before=files._stem, events_before=files.event_count)
        result = write(operation, *args)
        receipt.update(returned=result, stem_after=files._stem, events_after=files.event_count)
        receipts.append(receipt)
        return result
    monkeypatch.setattr(recorder, '_write_if_armed', observe_write)
    den.session.start()
    try:
        wake(den.session)
        await heard(den.session, recorder.audio)
        await heard(den.session, recorder.audio)  # "I wasn't talking to you"
        den.session.begin_turn('t2', tts_stop=SimpleNamespace(is_set=lambda: False), on_interrupt=lambda run: None)
        assert await den.report(reason='television') == "ok"
        receipts.append(dict(point='awaited_report_result', unix_ns=time.time_ns()))
    finally:
        den.session.stop()
        receipts.append(dict(point='close', unix_ns=time.time_ns(), queue_open=recorder._queue is not None,
                             reason=recorder._close_reason))
        recorder.close()
        await recorder.wait_closed()
    assert den.turn.standby and den.turn.exclusive
    path = next(recording.ROOT.glob('*.jsonl'))
    timeline = [json.loads(line) for line in path.read_text().splitlines()]
    frames = [e['frame'] for e in timeline if e['event'] == 'diagnostic']
    first, follow_up = [f for f in frames if f['type'] == 'capture_started']
    assert first['wake'] and not follow_up['wake']
    assert [f for f in frames if f['type'] == 'false_wake'] == [{
        'type': 'false_wake', 'capture_id': first['capture_id'], 'claim_id': 'w1', 'wake_word': 'Hey Arya',
        'turn_id': 't2', 'device_name': 'Den', 'conversation_id': 'den', 'reason': 'television'}], _label_failure_evidence(receipts)
    assert path.with_suffix('.wav').exists()  # the sample's audio is in the same set


async def test_without_a_recording_nothing_happens(den):
    wake(den.session)
    assert await den.report() == "recording_off"
    assert not den.turn.standby and not den.turn.exclusive


@pytest.mark.parametrize("woke,then", [
    (False, lambda s: None), (True, lambda s: s.end_exchange()), (True, lambda s: s.note_claim("w2"))])
async def test_only_a_wake_of_the_current_exchange_is_reported(den, tmp_path, monkeypatch, woke, then):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session.start()
    try:
        if woke:  # its exchange then ends or is replaced
            wake(den.session)
        await heard(den.session)
        then(den.session)
        assert await den.report() == "no_wake"
        assert not den.turn.standby
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()


async def test_other_platforms_cannot_report(den):
    den.env["HERMES_SESSION_PLATFORM"] = "telegram"
    assert await den.report() == "not_a_device"


@pytest.mark.parametrize('enabled', ['0', '1'])
def test_offered_only_while_recording_is_configured_and_silences_the_turn(monkeypatch, enabled):
    monkeypatch.setenv('HERMES_VOICE_DEBUG', '1')
    monkeypatch.setenv('HERMES_CONVERSE_SERVER_RECORDING', enabled)
    tools, hooks = {}, {}
    register_tools(SimpleNamespace(register_tool=lambda *, name, **kw: tools.update({name: kw}),
                                   register_hook=hooks.__setitem__), None)
    assert tools["report_false_wake"]["check_fn"]() is (enabled == '1')
    ids = dict(session_id="s", turn_id="t")
    hooks["post_tool_call"](tool_name="report_false_wake", args={}, result='{"result": "ok"}', **ids)
    assert hooks["transform_llm_output"](response_text="(empty)", platform="converse", **ids) == "[SILENT]"
