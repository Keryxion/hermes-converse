"""`report_false_wake`: the diagnostic recording names the capture a wake opened as a negative sample."""
import asyncio
import json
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


async def test_the_report_names_the_wake_capture_even_from_a_follow_up(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session.start()
    try:
        wake(den.session)
        await heard(den.session, recorder.audio)
        await heard(den.session, recorder.audio)  # "I wasn't talking to you"
        den.session.begin_turn('t2', tts_stop=SimpleNamespace(is_set=lambda: False), on_interrupt=lambda run: None)
        assert await den.report(reason='television') == "ok"
    finally:
        den.session.stop()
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
        'turn_id': 't2', 'device_name': 'Den', 'conversation_id': 'den', 'reason': 'television'}]
    assert path.with_suffix('.wav').exists()  # the sample's audio is in the same set


async def test_without_a_recording_nothing_happens(den):
    wake(den.session)
    assert await den.report() == "recording_off"
    assert den.session.request_review('den', '') == 'recording_off'
    assert not den.turn.standby and not den.turn.exclusive


@pytest.mark.parametrize("woke,then", [
    (False, lambda s: None), (True, lambda s: wake(s, "w2"))])
async def test_only_a_wake_of_the_current_exchange_is_reported(den, tmp_path, monkeypatch, woke, then):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session.start()
    try:
        if woke:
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
@pytest.mark.parametrize('tool', ['report_false_wake', 'request_review'])
def test_offered_regardless_of_recording_and_silences_the_turn(monkeypatch, enabled, tool):
    monkeypatch.setenv('HERMES_VOICE_DEBUG', '1')
    monkeypatch.setenv('HERMES_CONVERSE_SERVER_RECORDING', enabled)
    tools, hooks = {}, {}
    register_tools(SimpleNamespace(register_tool=lambda *, name, **kw: tools.update({name: kw}),
                                   register_hook=hooks.__setitem__), None)
    assert "check_fn" not in tools[tool]
    ids = dict(session_id="s", turn_id="t")
    hooks["post_tool_call"](tool_name=tool, args={}, result='{"result": "ok"}', **ids)
    assert hooks["transform_llm_output"](response_text="(empty)", platform="converse", **ids) == "[SILENT]"


async def test_report_after_exchange_ends_and_recording_closes(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session.start()
    try:
        wake(den.session)
        await heard(den.session, recorder.audio)
        recorder.diagnostic({'type': 'turn_started', 'turn_id': 'first',
                             'capture_id': den.session._wake_capture['capture_id']})
        recorder.diagnostic({'type': 'turn_finished', 'turn_id': 'first', 'next_action': 'standby'})
        den.session.end_exchange()
        async with asyncio.timeout(5):
            while not any('recording_ended' in path.read_text() for path in recording.ROOT.glob('*.jsonl')):
                await asyncio.sleep(0.01)
        await heard(den.session, recorder.audio)
        den.session.begin_turn('followup', tts_stop=SimpleNamespace(is_set=lambda: False),
                               on_interrupt=lambda run: None)
        assert await den.report(reason='television') == 'ok'
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()
    timelines = [[json.loads(line) for line in path.read_text().splitlines()]
                 for path in recording.ROOT.glob('*.jsonl')]
    assert len(timelines) == 2
    frames = [event['frame'] for timeline in timelines for event in timeline if event['event'] == 'diagnostic']
    wake_capture = next(f for f in frames if f['type'] == 'capture_started' and f['wake'])
    report = next(f for f in frames if f['type'] == 'false_wake')
    assert report['capture_id'] == wake_capture['capture_id']
    saved = recording.ROOT / 'negative-samples' / report['capture_id']
    assert (saved / 'microphone.wav').exists()
    assert report['capture_id'] in (saved / 'source.jsonl').read_text()
    assert json.loads((saved / 'report.json').read_text())['source_recording'] in {
        path.stem for path in recording.ROOT.glob('*.jsonl')}
    monkeypatch.setattr(recording, 'MAX_AGE_SECONDS', -1)
    recording._cleanup()
    assert not list(recording.ROOT.glob('*.jsonl'))
    assert (saved / 'microphone.wav').read_bytes().startswith(b'RIFF')
    assert report['capture_id'] in (saved / 'source.jsonl').read_text()


async def test_recent_wake_expires(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session.start()
    try:
        wake(den.session)
        await heard(den.session)
        den.session.end_exchange()
        den.session._wake_report_deadline = 0
        assert await den.report() == 'no_wake'
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()


async def test_quiet_end_starts_deadline_without_extending_it(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session.start()
    try:
        wake(den.session)
        await heard(den.session)
        den.session.set_quiet_interval(.03)
        den.session._quiet_held = False
        den.session._account_received_silence()
        deadline = den.session._wake_report_deadline
        assert deadline is not None
        den.session._account_received_silence()
        assert den.session._wake_report_deadline == deadline
        den.session._wake_report_deadline = 0
        assert await den.report() == 'no_wake'
        assert not den.turn.standby
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()


async def test_review_request_preserves_manual_conversation(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session.start()
    try:
        await heard(den.session, recorder.audio)  # no wake claim required
        recorder.output_audio(bytes(3200))
        handler = make_handlers(SimpleNamespace(
            attachment=lambda conversation_id: SimpleNamespace(session=den.session, conversation_id='den'),
            gateway=SimpleNamespace(_turns={'den': den.turn}, _server_turns={})))['request_review']
        result = json.loads(await asyncio.to_thread(handler, {'reason': 'reply cut off'}))
        assert result['result'] == 'ok'
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()
    assert den.turn.standby and den.turn.exclusive
    saved = next((recording.ROOT / 'to-review').iterdir())
    assert (saved / 'microphone.wav').exists()
    assert (saved / 'source.jsonl').exists()
    assert (saved / 'reply.wav').exists()
    assert json.loads((saved / 'report.json').read_text())['reason'] == 'reply cut off'
    assert not (recording.ROOT / 'negative-samples').exists()
