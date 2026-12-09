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
        return json.loads(await asyncio.to_thread(lambda: asyncio.run(make_handlers(hub)["report_false_wake"](args))))["result"]

    return SimpleNamespace(session=session, turn=turn, report=report, env=env, hub=hub)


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
    path = next(recording.ROOT.glob('input-*.jsonl'))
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
    assert await den.session.request_review('den', '') == 'recording_off'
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
    expected = '[SILENT]' if tool == 'report_false_wake' else None
    assert hooks["transform_llm_output"](response_text="(empty)", platform="converse", **ids) == expected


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
            while not any('recording_ended' in path.read_text() for path in recording.ROOT.glob('input-*.jsonl')):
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
                 for path in recording.ROOT.glob('input-*.jsonl')]
    assert len(timelines) == 2
    frames = [event['frame'] for timeline in timelines for event in timeline if event['event'] == 'diagnostic']
    wake_capture = next(f for f in frames if f['type'] == 'capture_started' and f['wake'])
    report = next(f for f in frames if f['type'] == 'false_wake')
    assert report['capture_id'] == wake_capture['capture_id']
    rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
    marker = next(row for row in rows if row['event'] == 'false_wake')
    assert marker['capture_id'] == report['capture_id']
    assert marker['recording'] in {path.stem for path in recording.ROOT.glob('input-*.jsonl')}
    assert (recording.ROOT / 'negative-samples' / report['capture_id'] / 'microphone.wav').exists()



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


async def test_quiet_ticks_do_not_start_the_standby_deadline(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session.start()
    try:
        wake(den.session)
        await heard(den.session)
        den.session.set_quiet_interval(.03)
        den.session._quiet_held = False
        den.session._account_received_silence()
        assert den.session._wake_report_deadline is None
        den.session.end_exchange()  # the client reports its actual standby transition
        deadline = den.session._wake_report_deadline
        assert deadline is not None
        den.session._account_received_silence()
        den.session.end_exchange()
        assert den.session._wake_report_deadline == deadline
        den.session._wake_report_deadline = 0
        assert await den.report() == 'no_wake'
        assert not den.turn.standby
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()


@pytest.mark.parametrize('server_started', [False, True])
@pytest.mark.parametrize('inline,answer', [('reply cut off', None), ('', 'it misheard me'), ('', None)])
async def test_review_request_appends_marker_and_collects_reason(den, tmp_path, monkeypatch, inline, answer, server_started):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr('hermes_converse.voice_tools.REVIEW_REASON_TIMEOUT', .01)
    recorder = recording.ServerRecording(den.session)
    questions = []
    def question(text):
        questions.append(str(text))
        delivered = getattr(text, 'delivered', None)
        if delivered is not None:
            delivered.set_result(True)
        if answer is not None:
            den.session.answer_hook(answer)
    den.turn.on_delta = question
    if server_started:
        den.hub.gateway._turns.clear()
        den.hub.gateway._server_turns['den'] = den.turn
        def publish(conversation_id, text, event_id, **kwargs):
            assert kwargs['transient'] and kwargs['next_action'] == 'listen'
            assert kwargs['on_dequeue']()
            question(text)
            asyncio.create_task(kwargs['after_playback']())
            return 'accepted'
        monkeypatch.setattr(den.hub, 'publish', publish)
    den.session.start()
    try:
        await heard(den.session, recorder.audio)
        result = json.loads(await make_handlers(den.hub)['request_review']({'reason': inline}))
        assert result['result'] == 'ok'
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()
    assert not den.turn.standby and not den.turn.exclusive
    assert len(questions) == (0 if inline else 1)
    rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
    marker = next(row for row in rows if row['event'] == 'review_requested')
    assert marker['reason'] == (inline or answer or '')
    assert not (recording.ROOT / 'to-review').exists()


async def test_wake_is_only_reported_once(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session.start()
    try:
        wake(den.session)
        await heard(den.session)
        assert await den.report() == 'ok'
        assert await den.report() == 'already_reported'
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()


def test_turn_log_is_size_bounded_and_contains_complete_lines(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 512)
    for n in range(50):
        recording.append_turn_log({'event': 'turn', 'turn_id': str(n), 'transcript': 'synthetic'})
    data = (recording.ROOT / 'turns.jsonl').read_bytes()
    assert len(data) <= 512
    assert all(json.loads(line)['event'] == 'turn' for line in data.splitlines())


async def test_review_marker_after_standby_does_not_open_a_recording(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session.start()
    try:
        await heard(den.session, recorder.audio)
        cid = den.session._diagnostic_capture_id
        recorder.diagnostic({'type': 'turn_started', 'turn_id': 'done', 'capture_id': cid})
        recorder.diagnostic({'type': 'turn_finished', 'turn_id': 'done', 'next_action': 'standby'})
        async with asyncio.timeout(5):
            while not any('recording_ended' in p.read_text() for p in recording.ROOT.glob('input-*.jsonl')):
                await asyncio.sleep(.01)
        assert await den.session.request_review('den', 'please inspect the last reply') == 'ok'
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()
    rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
    assert rows[-1]['event'] == 'review_requested'
    assert len(list(recording.ROOT.glob('input-*.jsonl'))) == 1


async def test_turn_log_keeps_typed_transcript_before_recording_opens(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    recorder.diagnostic({'type': 'transcript', 'turn_id': 'typed', 'role': 'user', 'text': 'please review this'})
    recorder.diagnostic({'type': 'turn_started', 'turn_id': 'typed', 'capture_id': None})
    recorder.diagnostic({'type': 'transcript', 'turn_id': 'typed', 'role': 'assistant', 'text': 'Saved for review'})
    recorder.diagnostic({'type': 'turn_finished', 'turn_id': 'typed', 'next_action': 'listen'})
    recorder.close()
    await recorder.wait_closed()
    rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]['transcript'] == 'please review this'
    assert rows[0]['reply'] == 'Saved for review'
    assert rows[0]['conversation_id'] == 'den'


async def test_burst_spanning_endpoint_excludes_later_report_samples(den, tmp_path, monkeypatch):
    import wave
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session.start()
    try:
        wake(den.session)
        # The input shim receives the entire original utterance and later report together.
        burst = np.concatenate([pcm_block(level) for level in SPEECH + [60] * 200
                                + [12000] * 60 + [60] * 200])
        den.session.feed_audio(burst.tobytes(), recorder.audio)
        async with asyncio.timeout(5):
            while den.session.transcripts.empty():
                await asyncio.sleep(.01)
        den.session.transcripts.get_nowait()
        cid = den.session._wake_capture['capture_id']
        assert await den.report(reason='television') == 'ok'
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()
    with wave.open(str(recording.ROOT / 'negative-samples' / cid / 'microphone.wav')) as wav:
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2')
    assert 4500 in samples
    assert 12000 not in samples


@pytest.mark.parametrize('kind', ['report_false_wake', 'request_review'])
@pytest.mark.parametrize('failure', ['queue_full', 'disabled', 'write_error'])
async def test_rejected_marker_can_be_retried_without_standby(den, tmp_path, monkeypatch, kind, failure):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(recording, 'QUEUE_SIZE', 2)
    recorder = recording.ServerRecording(den.session)
    den.session._wake_capture = {'capture_id': 'a' * 32, 'claim_id': 'w1', 'wake_word': 'Arya'}
    den.session._diagnostic_capture_id = 'a' * 32
    recorder.diagnostic({'type': 'capture_started', 'capture_id': 'a' * 32, 'wake': True})
    append = recording.append_turn_log
    if failure == 'queue_full':
        record = recorder._record
        def fill_at_admission(item):
            if isinstance(item, dict) and '_ack' in item:
                while recorder._queue.qsize() < recording.QUEUE_SIZE:
                    record({'event': 'server', 'frame': {'type': 'ready'}})
            return record(item)
        monkeypatch.setattr(recorder, '_record', fill_at_admission)
    elif failure == 'disabled':
        monkeypatch.setenv('HERMES_CONVERSE_SERVER_RECORDING', '0')
    else:
        def fail(row):
            raise OSError('synthetic marker write failure')
        monkeypatch.setattr(recording, 'append_turn_log', fail)
    handler = make_handlers(den.hub)[kind]
    assert json.loads(await handler({'reason': 'synthetic test'}))['result'] == 'recording_off'
    assert not den.session._wake_reported
    assert not den.turn.standby and not den.turn.exclusive
    recorder.close()
    await recorder.wait_closed()
    monkeypatch.setenv('HERMES_CONVERSE_SERVER_RECORDING', '1')
    monkeypatch.setattr(recording, 'append_turn_log', append)
    retry = recording.ServerRecording(den.session)
    try:
        assert json.loads(await handler({'reason': 'retry'}))['result'] == 'ok'
        assert den.session._wake_reported is (kind == 'report_false_wake')
        rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
        assert len(rows) == 1 and rows[0]['reason'] == 'retry'
    finally:
        retry.close()
        await retry.wait_closed()


async def test_concurrent_reports_commit_one_marker(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session._wake_capture = {'capture_id': 'a' * 32, 'claim_id': 'w1', 'wake_word': 'Arya'}
    try:
        results = await asyncio.gather(den.report(reason='first'), den.report(reason='second'))
        assert sorted(results) == ['already_reported', 'ok']
        rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
        assert len(rows) == 1
    finally:
        recorder.close()
        await recorder.wait_closed()


async def test_standby_before_vad_keeps_committed_wake_and_deadline(den, tmp_path, monkeypatch):
    import time
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    wake(den.session)
    # Commit and standby arrive before the input worker has identified the capture.
    den.session.feed_audio(np.concatenate([pcm_block(level) for level in SPEECH + [60] * 200]).tobytes(), recorder.audio)
    den.session.commit()
    den.session.end_exchange()
    deadline = den.session._wake_report_deadline
    assert deadline is not None
    den.session.start()
    try:
        async with asyncio.timeout(5):
            while den.session.transcripts.empty():
                await asyncio.sleep(.01)
        den.session.transcripts.get_nowait()
        assert den.session._wake_capture['claim_id'] == 'w1'
        assert den.session._wake_report_deadline == deadline
        assert den.session.take_origin() == ('w1', 'wake')
        assert den.session.take_origin() == (None, 'speech')
        assert 29 < deadline - time.monotonic() <= 30
        assert await den.report() == 'ok'
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()


@pytest.mark.parametrize('raises', [False, True])
async def test_committed_report_survives_source_mirror_failure(den, tmp_path, monkeypatch, raises):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session.start()
    write = recording._Files.write
    def fail_mirror(files, item):
        if isinstance(item, dict) and item.get('frame', {}).get('type') == 'false_wake':
            if raises:
                raise OSError('synthetic source mirror failure')
            return False
        return write(files, item)
    try:
        wake(den.session)
        await heard(den.session, recorder.audio)
        monkeypatch.setattr(recording._Files, 'write', fail_mirror)
        assert await den.report(reason='committed') == 'ok'
        await recorder.wait_closed()
        cid = den.session._wake_capture['capture_id']
        assert den.session._wake_reported
        assert (recording.ROOT / 'negative-samples' / cid / 'microphone.wav').exists()
        retry = recording.ServerRecording(den.session)
        try:
            assert await den.report(reason='retry') == 'already_reported'
        finally:
            retry.close()
            await retry.wait_closed()
        rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
        assert len(rows) == 1 and rows[0]['reason'] == 'committed'
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()


async def test_committed_marker_survives_compaction_failure(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recording.append_turn_log({'event': 'turn', 'turn_id': 'filler', 'transcript': 'x' * 400})
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 512)
    def fail(*args, **kwargs):
        raise OSError('synthetic compaction rename failure')
    monkeypatch.setattr(recording.os, 'rename', fail)
    recorder = recording.ServerRecording(den.session)
    den.session._wake_capture = {'capture_id': 'a' * 32, 'claim_id': 'w1', 'wake_word': 'Arya'}
    try:
        assert await den.report(reason='committed') == 'ok'
        assert await den.report() == 'already_reported'
        rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
        assert sum(row['event'] == 'false_wake' for row in rows) == 1
        assert not list(recording.ROOT.glob('turns-*.tmp'))
    finally:
        recorder.close()
        await recorder.wait_closed()


@pytest.mark.parametrize('when', ['transcribing', 'queued'])
async def test_capture_origin_survives_standby_until_turn_admission(den, when):
    if when == 'transcribing':
        def transcribe(path):
            den.session.end_exchange()
            return 'hello'
        den.session._transcribe = transcribe
    den.session.start()
    try:
        wake(den.session)
        den.session.feed_audio(np.concatenate([pcm_block(level) for level in SPEECH + [60] * 200]).tobytes(), lambda pcm: None)
        async with asyncio.timeout(5):
            while den.session.transcripts.empty():
                await asyncio.sleep(.01)
        utterance = den.session.transcripts.get_nowait()
        if when == 'queued':
            den.session.end_exchange()
        assert den.session._claim_id is None
        assert den.session.take_origin(utterance) == ('w1', 'wake')
        assert den.session.take_origin() == (None, 'speech')
    finally:
        den.session.stop()


async def test_review_prompt_busy_does_not_wait_or_append_empty_marker(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.hub.gateway._turns.clear()
    den.hub.gateway._server_turns['den'] = den.turn
    attachment = den.hub.attachment('den')
    attachment.pending = 32  # The actual server-started question queue is full.
    den.session._active_turn_id = 'review-turn'
    previous_playback = den.session.playback_until
    den.session.start()
    try:
        async with asyncio.timeout(1):
            result = json.loads(await make_handlers(den.hub)['request_review']({}))
        assert result['result'] == 'busy'
        assert den.session.answer_hook is None
        assert den.session.playback_until == previous_playback
        assert not (recording.ROOT / 'turns.jsonl').exists()
        assert not den.turn.standby
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()


async def test_marker_ack_and_preservation_do_not_wait_for_source_mirror(den, tmp_path, monkeypatch):
    import threading
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session.start()
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    write = recording._Files.write
    def stalled(files, item):
        if isinstance(item, dict) and item.get('frame', {}).get('type') == 'false_wake':
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise TimeoutError('test did not release mirror')
        return write(files, item)
    try:
        wake(den.session)
        await heard(den.session, recorder.audio)
        monkeypatch.setattr(recording._Files, 'write', stalled)
        assert await asyncio.wait_for(den.report(reason='committed'), 2) == 'ok'
        await asyncio.wait_for(entered.wait(), 2)
        cid = den.session._wake_capture['capture_id']
        sample = recording.ROOT / 'negative-samples' / cid / 'microphone.wav'
        async with asyncio.timeout(2):
            while not sample.exists():
                await asyncio.sleep(.01)
        assert not release.is_set()
    finally:
        release.set()
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()


@pytest.mark.parametrize('failure', ['short', 'error'])
def test_partial_turn_log_append_rolls_back_before_retry(tmp_path, monkeypatch, failure):
    configure(monkeypatch, tmp_path)
    first, second = {'event': 'turn', 'turn_id': 'first'}, {'event': 'false_wake', 'capture_id': 'a' * 32}
    assert recording.append_turn_log(first)
    path = recording.ROOT / 'turns.jsonl'
    original = path.read_bytes()
    fdopen = recording.os.fdopen
    class Partial:
        def __init__(self, handle): self.handle = handle
        def __enter__(self): return self
        def __exit__(self, *args): self.handle.close()
        def __getattr__(self, name): return getattr(self.handle, name)
        def write(self, data):
            count = self.handle.write(data[:7])
            if failure == 'error':
                raise OSError('synthetic write failure after prefix')
            return count
    with monkeypatch.context() as patch:
        patch.setattr(recording.os, 'fdopen', lambda fd, mode, **kw:
                      Partial(fdopen(fd, mode, **kw)) if mode == 'ab' else fdopen(fd, mode, **kw))
        with pytest.raises(OSError):
            recording.append_turn_log(second)
    assert path.read_bytes() == original
    assert recording.append_turn_log(second)
    assert [json.loads(line) for line in path.read_text().splitlines()] == [first, second]


def test_post_commit_size_failure_does_not_reject_marker(tmp_path, monkeypatch):
    import stat
    configure(monkeypatch, tmp_path)
    fstat = recording.os.fstat
    def fail_regular_file(fd):
        info = fstat(fd)
        if stat.S_ISREG(info.st_mode):
            raise OSError('synthetic post-commit stat failure')
        return info
    row = {'event': 'false_wake', 'capture_id': 'a' * 32}
    with monkeypatch.context() as patch:
        patch.setattr(recording.os, 'fstat', fail_regular_file)
        assert recording.append_turn_log(row)
    assert json.loads((recording.ROOT / 'turns.jsonl').read_text()) == row


def test_partial_compaction_keeps_original_log(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    first, second = {'event': 'turn', 'turn_id': 'first', 'transcript': 'x' * 40}, {'event': 'turn', 'turn_id': 'second'}
    assert recording.append_turn_log(first)
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 128)
    open_private = recording._open_private
    class Partial:
        def __init__(self, handle): self.handle = handle
        def __enter__(self): return self
        def __exit__(self, *args): self.handle.close()
        def write(self, data): return self.handle.write(data[:3])
        def fileno(self): return self.handle.fileno()
    monkeypatch.setattr(recording, '_open_private', lambda *args: Partial(open_private(*args)))
    assert recording.append_turn_log(second)  # The primary append committed despite retention failure.
    path = recording.ROOT / 'turns.jsonl'
    assert [json.loads(line) for line in path.read_text().splitlines()] == [first, second]
    assert not list(recording.ROOT.glob('turns-*.tmp'))


@pytest.mark.parametrize('new_wake', [False, True])
async def test_older_utterance_cannot_take_newer_wake_ownership(den, new_wake):
    import threading
    session = den.session
    wake(session, 'wake-A')
    session.start()
    try:
        session.feed_audio(np.concatenate([pcm_block(level) for level in SPEECH + [60] * 200]).tobytes(), lambda pcm: None)
        async with asyncio.timeout(5):
            while session.transcripts.empty():
                await asyncio.sleep(.01)
        utterance = session.transcripts.get_nowait()
        assert session.take_origin(utterance) == ('wake-A', 'wake')
        if new_wake:
            wake(session, 'wake-B')
        session.reserve_turn('turn-A', threading.Event(), utterance)
        session.begin_turn('turn-A')  # The driver binds it again when generation begins.
        assert session.end_exchange('turn-A') is (not new_wake)
        if new_wake:
            assert session._wake_report_deadline is None
            assert session._wake_standby_sample_end is None
            assert session._claim_id == 'wake-B'
        else:
            assert session._wake_report_deadline is not None
    finally:
        session.stop()


@pytest.mark.parametrize('released', [False, True])
async def test_review_question_on_released_turn_returns_busy(den, tmp_path, monkeypatch, released):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session._active_turn_id = 'requester'
    den.turn.barged = not released
    den.turn.released = asyncio.Event()
    if released:
        den.turn.released.set()
    den.turn.on_delta = lambda text: None  # GatewayTurns.release() discards this callback.
    before = den.session.playback_until
    den.session.start()
    try:
        async with asyncio.timeout(1):
            result = json.loads(await make_handlers(den.hub)['request_review']({}))
        assert result['result'] == 'busy'
        assert den.session.answer_hook is None and den.session.playback_until == before
        assert not (recording.ROOT / 'turns.jsonl').exists()
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()


@pytest.mark.parametrize('replacement', ['turn', 'wake'])
async def test_false_wake_effects_stay_with_original_requester(den, tmp_path, monkeypatch, replacement):
    import threading
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    session = den.session
    session._wake_capture = {'capture_id': 'a' * 32, 'claim_id': 'wake-A', 'wake_word': 'Arya'}
    session._wake_claim_id = 'wake-A'
    session.begin_turn('reporter')
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    append = recording.append_turn_log
    def paused(row, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(5):
            raise TimeoutError('test did not release append')
        return append(row, **kwargs)
    monkeypatch.setattr(recording, 'append_turn_log', paused)
    unmutes = []
    monkeypatch.setattr(session, 'unmute', lambda: unmutes.append(True))
    successor = SimpleNamespace(started=True, outcome=None, stopped=False, exclusive=False, standby=False)
    task = asyncio.create_task(den.report(reason='old activation'))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if replacement == 'turn':
            den.hub.gateway._turns['den'] = successor
            session.begin_turn('successor')
        else:
            wake(session, 'wake-B')
        release.set()
        assert await asyncio.wait_for(task, 2) == 'ok'
        assert not den.turn.exclusive and not den.turn.standby
        assert not successor.exclusive and not successor.standby
        assert unmutes == []
        rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
        assert len(rows) == 1 and rows[0]['claim_id'] == 'wake-A'
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        recorder.close()
        await recorder.wait_closed()


async def test_review_question_can_use_reattached_followup_callback(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session._active_turn_id = 'followup'
    den.turn.released = asyncio.Event()
    den.turn.released.set()
    den.turn.barged = False
    den.turn.after = SimpleNamespace()  # GatewayTurns reattached this run's output to a follow-up.
    questions = []
    def deliver(text):
        questions.append(str(text))
        den.session.answer_hook('the last reply')
        text.delivered.set_result(True)
    den.turn.on_delta = deliver
    den.session.start()
    try:
        result = json.loads(await make_handlers(den.hub)['request_review']({}))
        assert result['result'] == 'ok'
        assert questions == ['What should I look at?\n']
        rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
        assert rows[-1]['reason'] == 'the last reply'
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()


async def test_granted_claim_wins_over_later_pending_submission(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    session = den.session
    session.note_claim('A')
    session.note_claim('B')
    session.note_wake('A', 'Arya')  # A is what the arbiter actually granted.
    assert session._claim_id == session._wake_claim_id == 'A'
    assert session._pending_claim_id == 'B'
    session.start()
    try:
        await heard(session, recorder.audio)
        assert session._wake_capture['claim_id'] == 'A'
        assert session.take_origin() == ('A', 'wake')
        session.note_claim('denied-later')
        assert session._claim_id == 'A'
        assert await den.report(reason='honored activation') == 'ok'
        row = json.loads((recording.ROOT / 'turns.jsonl').read_text())
        assert row['claim_id'] == 'A'
    finally:
        session.stop()
        recorder.close()
        await recorder.wait_closed()


@pytest.mark.parametrize('size', [400, 512])
def test_compaction_keeps_newest_row_above_half_cap(tmp_path, monkeypatch, size):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 512)
    assert recording.append_turn_log({'event': 'turn', 'turn_id': 'old', 'text': 'x' * 200})
    row = {'event': 'turn', 'turn_id': 'new', 'text': ''}
    row['text'] = 'y' * (size - len((json.dumps(row) + '\n').encode()))
    assert len((json.dumps(row) + '\n').encode()) == size
    assert recording.append_turn_log(row)
    data = (recording.ROOT / 'turns.jsonl').read_bytes()
    assert len(data) <= 512
    assert [json.loads(line) for line in data.splitlines()][-1] == row


def test_row_above_cap_is_rejected_before_append(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 128)
    assert recording.append_turn_log({'event': 'turn', 'turn_id': 'old'})
    path = recording.ROOT / 'turns.jsonl'
    original = path.read_bytes()
    with pytest.raises(OSError, match='size cap'):
        recording.append_turn_log({'event': 'turn', 'text': 'x' * 129})
    assert path.read_bytes() == original


async def test_cancelled_report_finishes_commit_bookkeeping(den, tmp_path, monkeypatch):
    import threading
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.session._wake_capture = {'capture_id': 'a' * 32, 'claim_id': 'A', 'wake_word': 'Arya'}
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    append = recording.append_turn_log
    def paused(row, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(5):
            raise TimeoutError('test did not release append')
        return append(row, **kwargs)
    monkeypatch.setattr(recording, 'append_turn_log', paused)
    task = asyncio.create_task(den.session.report_false_wake('den', 'first'))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        assert await asyncio.wait_for(den.session.report_false_wake('den', 'retry'), 2) == 'already_reported'
        rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
        assert len(rows) == 1 and rows[0]['reason'] == 'first'
    finally:
        release.set()
        recorder.close()
        await recorder.wait_closed()


async def test_queued_report_cannot_retarget_new_wake(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    session = den.session
    wake(session, 'A')
    session._wake_capture = {'capture_id': 'a' * 32, 'claim_id': 'A', 'wake_word': 'Arya'}
    await session._report_lock.acquire()
    task = asyncio.create_task(make_handlers(den.hub)['report_false_wake']({'reason': 'A'}))
    try:
        await asyncio.sleep(0)  # The tool binds A, then waits behind the in-flight report.
        wake(session, 'B')
        session._wake_capture = {'capture_id': 'b' * 32, 'claim_id': 'B', 'wake_word': 'Arya'}
        session._report_lock.release()
        assert json.loads(await asyncio.wait_for(task, 2))['result'] == 'no_wake'
        assert not session._wake_reported
        assert not den.turn.standby
        assert not (recording.ROOT / 'turns.jsonl').exists()
    finally:
        if session._report_lock.locked():
            session._report_lock.release()
        recorder.close()
        await recorder.wait_closed()


async def test_held_review_turn_returns_busy_without_prompt(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    den.turn.detached = True
    held = []
    den.turn.on_delta = held.append
    den.session.start()
    try:
        async with asyncio.timeout(1):
            result = json.loads(await make_handlers(den.hub)['request_review']({}))
        assert result['result'] == 'busy'
        assert held == [] and den.session.answer_hook is None
        assert not (recording.ROOT / 'turns.jsonl').exists()
    finally:
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()


@pytest.mark.parametrize('expires', [False, True])
async def test_server_review_answer_window_starts_after_playback(den, tmp_path, monkeypatch, expires):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr('hermes_converse.voice_tools.REVIEW_REASON_TIMEOUT', .04)
    from contextlib import asynccontextmanager
    clock, deadlines = [0], []
    @asynccontextmanager
    async def answer_window(seconds):
        deadlines.append((clock[0], seconds))
        yield
    monkeypatch.setattr('hermes_converse.voice_tools.timeout', answer_window)
    recorder = recording.ServerRecording(den.session)
    den.hub.gateway._turns.clear()
    den.hub.gateway._server_turns['den'] = den.turn
    den.session._active_turn_id = 'review-turn'
    published = asyncio.Event()
    callbacks = {}
    def publish(*args, **kwargs):
        callbacks.update(kwargs)
        published.set()
        return 'accepted'
    monkeypatch.setattr(den.hub, 'publish', publish)
    den.session.start()
    task = asyncio.create_task(make_handlers(den.hub)['request_review']({}))
    try:
        await asyncio.wait_for(published.wait(), 1)
        assert den.session.answer_hook is None  # Unrelated speech while queued is not the reason.
        if expires:
            result = json.loads(await asyncio.wait_for(task, 1))
            assert result['result'] == 'busy'
            assert callbacks['on_dequeue']() is False  # It cannot play after its caller expired.
            callbacks['on_drop']()
            assert not (recording.ROOT / 'turns.jsonl').exists()
        else:
            assert callbacks['on_dequeue']()
            clock[0] = 100  # Advance the controlled answer clock while playback is unfinished.
            await asyncio.sleep(0)
            assert deadlines == []
            assert not task.done()
            await callbacks['after_playback']()
            await asyncio.sleep(0)
            assert deadlines == [(100, .04)]
            den.session.answer_hook('the answer was cut off')
            result = json.loads(await asyncio.wait_for(task, 1))
            assert result['result'] == 'ok'
            row = json.loads((recording.ROOT / 'turns.jsonl').read_text())
            assert row['reason'] == 'the answer was cut off'
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        den.session.stop()
        recorder.close()
        await recorder.wait_closed()


def test_compaction_failure_blocks_growth_and_recovers(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 256)
    first = {'event': 'turn', 'turn_id': 'first', 'text': 'a' * 120}
    second = {'event': 'turn', 'turn_id': 'second', 'text': 'b' * 120}
    third = {'event': 'turn', 'turn_id': 'third'}
    assert recording.append_turn_log(first)
    rename = recording.os.rename
    def fail(*args, **kwargs):
        raise OSError('synthetic retention failure')
    monkeypatch.setattr(recording.os, 'rename', fail)
    assert recording.append_turn_log(second)  # This append is committed even though retention fails.
    path = recording.ROOT / 'turns.jsonl'
    committed = path.read_bytes()
    assert 256 < len(committed) <= 512
    for _ in range(3):
        with pytest.raises(OSError, match='retention failure'):
            recording.append_turn_log(third)
        assert path.read_bytes() == committed
        assert not list(recording.ROOT.glob('turns-*.tmp'))
    monkeypatch.setattr(recording.os, 'rename', rename)
    assert recording.append_turn_log(third)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert rows[-1] == third and second in rows
    assert path.stat().st_size <= 256


@pytest.mark.parametrize('fails', [False, True])
async def test_active_review_question_requires_pcm_delivery(den, tmp_path, monkeypatch, fails):
    from tests.test_loop import _EchoSynth
    from hermes_converse.loop import drive_converse_turns
    configure(monkeypatch, tmp_path)
    from contextlib import asynccontextmanager
    monkeypatch.setattr('hermes_converse.voice_tools.REVIEW_REASON_TIMEOUT', 1)
    @asynccontextmanager
    async def unanswered(seconds):
        raise TimeoutError
        yield
    monkeypatch.setattr('hermes_converse.voice_tools.timeout', unanswered)
    owner = den.session
    recorder = recording.ServerRecording(owner)
    owner.start()
    owner.transcripts.put('please review this')
    owner.transcripts.put(None)
    results, audio = [], []
    class FailedSynth(_EchoSynth):
        def synth(self, text):
            raise OSError('synthetic question synthesis failure')
            yield b''
    async def send(frame):
        if frame.get('type') == 'turn_done':
            owner.playback_ended(frame['turn_id'])
    async def run(text, on_delta, **kwargs):
        den.turn.on_delta = on_delta
        result = json.loads(await make_handlers(den.hub)['request_review']({}))
        results.append(result['result'])
        return '[SILENT]', None
    async def sent(data):
        audio.append(data)
    try:
        async with asyncio.timeout(2):
            await drive_converse_turns(session=owner, synth=FailedSynth() if fails else _EchoSynth(),
                cap=4000, loop=asyncio.get_running_loop(), send_json=send, send_bytes=sent,
                run_turn=run, history=[])
        assert results == ['busy' if fails else 'ok']
        if fails:
            assert audio == []
            assert not (recording.ROOT / 'turns.jsonl').exists()
        else:
            assert audio
            row = json.loads((recording.ROOT / 'turns.jsonl').read_text())
            assert row['event'] == 'review_requested' and row['reason'] == ''
    finally:
        owner.stop()
        recorder.close()
        await recorder.wait_closed()


@pytest.mark.parametrize('prefix', [b'', b'{"event":"turn"}\n'])
@pytest.mark.parametrize('suffix', [b'{"event":', b'x' * 70000])
def test_restart_repairs_unterminated_turn_log(tmp_path, monkeypatch, prefix, suffix):
    configure(monkeypatch, tmp_path)
    recording.ROOT.mkdir()
    path = recording.ROOT / 'turns.jsonl'
    path.write_bytes(prefix + suffix)
    marker = {'event': 'review_requested', 'reason': 'synthetic'}
    assert recording.append_turn_log(marker)
    expected = ([{'event': 'turn'}] if prefix else []) + [marker]
    assert [json.loads(line) for line in path.read_text().splitlines()] == expected


def test_turn_log_reserve_rejects_append_without_changing_index(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    first = {'event': 'turn', 'turn_id': 'first'}
    assert recording.append_turn_log(first)
    path = recording.ROOT / 'turns.jsonl'
    original = path.read_bytes()
    monkeypatch.setattr(recording.os, 'fstatvfs', lambda fd:
                        SimpleNamespace(f_bavail=recording.MIN_FREE_BYTES, f_frsize=1))
    assert not recording.append_turn_log({'event': 'review_requested'})
    assert path.read_bytes() == original


def test_turn_log_compaction_respects_reserve_after_commit(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 256)
    first = {'event': 'turn', 'text': 'a' * 140}
    marker = {'event': 'review_requested', 'reason': 'b' * 100}
    assert recording.append_turn_log(first)
    checks = []
    def available(fd):
        checks.append(fd)
        # The append fits; concurrent disk use consumes reserve before compaction.
        return SimpleNamespace(f_bavail=recording.MIN_FREE_BYTES + (4096 if len(checks) == 1 else 0),
                               f_frsize=1)
    monkeypatch.setattr(recording.os, 'fstatvfs', available)
    assert recording.append_turn_log(marker)
    assert len(checks) == 2
    assert [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()] == [first, marker]
    assert not list(recording.ROOT.glob('turns-*.tmp'))


async def test_rejected_low_space_marker_keeps_source_recording(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    written = asyncio.Event()
    loop = asyncio.get_running_loop()
    write = recording._ConversationFiles.write
    def observe(files, item):
        result = write(files, item)
        if isinstance(item, bytes) and files.bytes >= 640:
            loop.call_soon_threadsafe(written.set)
        return result
    monkeypatch.setattr(recording._ConversationFiles, 'write', observe)
    try:
        recorder.diagnostic({'type': 'capture_started', 'capture_id': 'a' * 32})
        recorder.audio(bytes(320))
        # Queue ordering ensures the capture and first PCM precede the marker.
        monkeypatch.setattr(recording.os, 'fstatvfs', lambda fd:
                            SimpleNamespace(f_bavail=recording.MIN_FREE_BYTES, f_frsize=1))
        assert not await recorder.report({'type': 'review_requested', 'capture_id': 'a' * 32})
        recorder.audio(bytes(320))
        await asyncio.wait_for(written.wait(), 3)
        assert not recorder._task.done()
    finally:
        recorder.close()
        await recorder.wait_closed()


def test_successful_report_authorizes_only_its_exact_empty_turn():
    tools, hooks = {}, {}
    register_tools(SimpleNamespace(register_tool=lambda *, name, **kw: tools.update({name: kw}),
                                   register_hook=hooks.__setitem__), None)
    origin = dict(session_id='s', turn_id='t', platform='converse')
    assert hooks['accept_empty_reply'](**origin) is None
    hooks['post_tool_call'](tool_name='report_false_wake', args={}, result='{"result":"no_wake"}', **origin)
    assert hooks['accept_empty_reply'](**origin) is None
    hooks['post_tool_call'](tool_name='report_false_wake', args={}, result='{"result":"ok"}', **origin)
    assert hooks['accept_empty_reply'](**origin) is True
    assert hooks['accept_empty_reply'](**{**origin, 'turn_id': 'later'}) is None
    assert hooks['accept_empty_reply'](**{**origin, 'platform': 'telegram'}) is None
    hooks['on_session_end'](**origin)
    assert hooks['accept_empty_reply'](**origin) is None


async def test_maintenance_lock_rejects_marker_without_stopping_source(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    written = asyncio.Event()
    loop = asyncio.get_running_loop()
    write = recording._ConversationFiles.write
    def observe(files, item):
        result = write(files, item)
        if isinstance(item, bytes):
            loop.call_soon_threadsafe(written.set)
        return result
    monkeypatch.setattr(recording._ConversationFiles, 'write', observe)
    try:
        recorder.diagnostic({'type': 'capture_started', 'capture_id': 'a' * 32})
        recorder.audio(bytes(320))
        await asyncio.wait_for(written.wait(), 3)
        written.clear()
        monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 512)
        path = recording.ROOT / 'turns.jsonl'
        original = (json.dumps({'event': 'turn', 'text': 'x' * 600}) + '\n').encode()
        path.write_bytes(original)  # Previous committed append whose compaction was deferred.
        marker = {'type': 'review_requested', 'capture_id': 'a' * 32}
        with recording._locked_directory():
            assert not await recorder.report(marker)
            assert path.read_bytes() == original
            recorder.audio(bytes(320))
            await asyncio.wait_for(written.wait(), 3)
            assert not recorder._task.done()
        assert await recorder.report(marker)
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        assert rows[-1]['event'] == 'review_requested'
        assert path.stat().st_size <= recording.TURN_LOG_MAX_BYTES
    finally:
        recorder.close()
        await recorder.wait_closed()


@pytest.mark.parametrize('detached', [False, True])
async def test_completed_summary_retries_maintenance_contention(den, tmp_path, monkeypatch, detached):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    written, busy = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    write, compact = recording._ConversationFiles.write, recording._compact_turn_log
    def observe(files, item):
        result = write(files, item)
        if isinstance(item, bytes):
            loop.call_soon_threadsafe(written.set)
        return result
    def observe_contention(directory, **kwargs):
        try:
            return compact(directory, **kwargs)
        except BlockingIOError:
            loop.call_soon_threadsafe(busy.set)
            raise
    monkeypatch.setattr(recording._ConversationFiles, 'write', observe)
    monkeypatch.setattr(recording, '_compact_turn_log', observe_contention)
    task = None
    try:
        recorder.diagnostic({'type': 'turn_started', 'turn_id': 'completed', 'capture_id': 'a' * 32})
        recorder.audio(bytes(320))
        await asyncio.wait_for(written.wait(), 3)
        if detached:
            recorder.close()
            await recorder.wait_closed()
        monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 1024)
        path = recording.ROOT / 'turns.jsonl'
        original = (json.dumps({'event': 'turn', 'text': 'x' * 1100}) + '\n').encode()
        path.write_bytes(original)
        frame = {'type': 'turn_finished', 'turn_id': 'completed', 'reply': 'synthetic reply', 'outcome': 'done'}
        with recording._locked_directory():
            if detached:
                task = asyncio.create_task(recorder.finish_detached(frame))
            else:
                recorder.diagnostic(frame)
            await asyncio.wait_for(busy.wait(), 3)
            assert 'completed' in den.session._recording_turn_rows
            assert path.read_bytes() == original
            if not detached:
                written.clear()
                recorder.audio(bytes(320))
                await asyncio.wait_for(written.wait(), 3)
            recorder.close()
            # Source drain / reconnect readiness must not wait for index recovery.
            await asyncio.wait_for(recorder.wait_closed(wait_for_samples=False), 3)
        if task is not None:
            await asyncio.wait_for(task, 3)
        recorder.close()
        await asyncio.wait_for(recorder.wait_closed(), 3)
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        matches = [row for row in rows if row.get('turn_id') == 'completed']
        assert len(matches) == 1 and matches[0]['reply'] == 'synthetic reply'
        assert 'completed' not in den.session._recording_turn_rows
    finally:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        recorder.close()
        await recorder.wait_closed()


@pytest.mark.parametrize('recovery', ['space', 'replacement', 'privacy'])
async def test_deferred_summary_retention_and_session_owner(den, tmp_path, monkeypatch, recovery):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    recorder.close()
    await recorder.wait_closed()
    row = {'event': 'turn', 'turn_id': 'deferred', 'reply': 'synthetic'}
    den.session._recording_turn_rows['deferred'] = row
    refused = asyncio.Event()
    loop = asyncio.get_running_loop()
    append = recording.append_turn_log
    def no_space(item, **kwargs):
        loop.call_soon_threadsafe(refused.set)
        return False
    monkeypatch.setattr(recording, 'append_turn_log', no_space)
    await recorder.finish_detached({'type': 'turn_finished', 'turn_id': 'deferred', 'outcome': 'done'})
    await asyncio.wait_for(refused.wait(), 3)
    assert den.session._recording_turn_rows['deferred'] == row
    assert 'deferred' in den.session._recording_pending_completions
    replacement = None
    try:
        if recovery == 'replacement':
            # A replacement takes over session-owned work even if the previous retry task stopped.
            old = den.session._recording_index_task
            old.cancel()
            await asyncio.gather(old, return_exceptions=True)
            monkeypatch.setattr(recording, 'append_turn_log', append)
            replacement = recording.ServerRecording(den.session)
        elif recovery == 'privacy':
            monkeypatch.setattr(recording, '_mute_disarmed', True)
            await asyncio.wait_for(den.session._recording_index_task, 3)
            monkeypatch.setattr(recording, 'append_turn_log', append)
        else:
            monkeypatch.setattr(recording, 'append_turn_log', append)
        await asyncio.wait_for(den.session._recording_index_task, 3)
        assert not den.session._recording_pending_completions
        assert 'deferred' not in den.session._recording_turn_rows
        path = recording.ROOT / 'turns.jsonl'
        if recovery == 'privacy':
            assert not path.exists()
        else:
            assert [json.loads(line)['turn_id'] for line in path.read_text().splitlines()] == ['deferred']
    finally:
        if replacement:
            replacement.close()
            await replacement.wait_closed()
        await recorder.wait_closed()


async def test_deferred_summary_expires_without_holding_terminal_session(den, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    recorder.close()
    await recorder.wait_closed()
    monkeypatch.setattr(recording, 'append_turn_log', lambda row, **kwargs: False)
    den.session._recording_turn_rows['expired'] = {'event': 'turn', 'turn_id': 'expired'}
    await recorder.finish_detached({'type': 'turn_finished', 'turn_id': 'expired'})
    assert 'expired' in den.session._recording_pending_completions
    den.session._recording_pending_completions['expired'] = 0
    await asyncio.wait_for(recorder.wait_closed(), 1)
    assert not den.session._recording_pending_completions
    assert not den.session._recording_turn_rows
    assert den.session._recording_index_task.done()


async def test_failed_summary_does_not_strand_other_rows(den, tmp_path, monkeypatch):
    import errno
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    recorder.close()
    await recorder.wait_closed()
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 256)
    rows = den.session._recording_turn_rows
    rows.update(oversize={'event': 'turn', 'turn_id': 'oversize', 'text': 'x' * 300},
                transient={'event': 'turn', 'turn_id': 'transient'},
                good={'event': 'turn', 'turn_id': 'good'})
    den.session._recording_pending_completions = {tid: recording.time.monotonic() + 5 for tid in rows}
    append = recording.append_turn_log
    failures = []
    def fail_once(row, **kwargs):
        if row['turn_id'] == 'transient' and not failures:
            failures.append(True)
            raise OSError(errno.EIO, 'synthetic transient failure')
        return append(row, **kwargs)
    monkeypatch.setattr(recording, 'append_turn_log', fail_once)
    recorder._schedule_completions()
    await asyncio.wait_for(recorder.wait_closed(), 2)
    saved = [json.loads(line)['turn_id'] for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
    assert sorted(saved) == ['good', 'transient']
    assert len(saved) == 2 and not rows and not den.session._recording_pending_completions


def test_maintenance_compacts_over_cap_index_without_new_append(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 256)
    first = {'event': 'turn', 'turn_id': 'old', 'text': 'x' * 100}
    newest = {'event': 'turn', 'turn_id': 'new', 'text': 'y' * 100}
    assert recording.append_turn_log(first)
    with recording._locked_directory():
        assert recording.append_turn_log(newest)  # Primary append commits; compaction is deferred.
    path = recording.ROOT / 'turns.jsonl'
    assert path.stat().st_size > 256
    recording._cleanup()
    assert path.stat().st_size <= 256
    assert [json.loads(line) for line in path.read_text().splitlines()][-1] == newest


def test_maintenance_compaction_repairs_crash_suffix(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recording.ROOT.mkdir()
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 256)
    row = {'event': 'turn', 'turn_id': 'complete'}
    path = recording.ROOT / 'turns.jsonl'
    path.write_bytes((json.dumps(row) + '\n').encode() + b'x' * 2000)
    recording._cleanup()
    assert [json.loads(line) for line in path.read_text().splitlines()] == [row]


async def test_deferred_batch_rechecks_mute_before_each_row(den, tmp_path, monkeypatch):
    import threading
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    recorder.close()
    await recorder.wait_closed()
    rows = den.session._recording_turn_rows
    rows.update({tid: {'event': 'turn', 'turn_id': tid} for tid in ('first', 'second', 'third')})
    den.session._recording_pending_completions = {tid: recording.time.monotonic() + 5 for tid in rows}
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    append = recording.append_turn_log
    calls = []
    def paused(row, **kwargs):
        calls.append(row['turn_id'])
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(3)
        return append(row, **kwargs)
    monkeypatch.setattr(recording, 'append_turn_log', paused)
    muted = None
    try:
        recorder._schedule_completions()
        await asyncio.wait_for(entered.wait(), 3)
        muted = asyncio.create_task(asyncio.to_thread(recording.disarm))
        async with asyncio.timeout(3):
            while not recording._mute_disarmed:
                await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(muted, 3)
        await asyncio.wait_for(recorder.wait_closed(), 3)
        assert calls == ['first']
        assert not rows and not den.session._recording_pending_completions
    finally:
        release.set()
        if muted is not None:
            await muted
        await recorder.wait_closed()


def test_index_admission_refuses_busy_mutex_and_expired_deadline(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    row = {'event': 'turn', 'turn_id': 'late'}
    with recording._turn_log_lock:
        assert not recording.append_turn_log(row)
    assert not recording.append_turn_log(row, deadline=recording.time.monotonic() - 1)
    assert not (recording.ROOT / 'turns.jsonl').exists()


def test_retry_interval_is_per_row_across_inline_and_background_attempts(monkeypatch):
    clock, calls = [10.0], []
    monkeypatch.setattr(recording, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(recording, '_mute_disarmed', False)
    monkeypatch.setattr(recording, '_enabled', lambda: True)
    monkeypatch.setattr(recording, 'append_turn_log', lambda row, **kwargs: calls.append(row['turn_id']) or False)
    session = SimpleNamespace(_recording_turn_rows={tid: {'turn_id': tid} for tid in ('a', 'b')})
    recording._complete_turn(session, 'a')
    deadline = session._recording_pending_completions['a']
    clock[0] = 10.01
    recording._complete_turn(session, 'b')
    recording._flush_completions(session)
    assert calls == ['a', 'b']
    clock[0] = 10.11
    recording._flush_completions(session)
    assert calls == ['a', 'b', 'a', 'b']
    assert session._recording_pending_completions['a'] == deadline


def test_maintenance_preserves_complete_rows_that_fit_after_repair(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recording.ROOT.mkdir()
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 256)
    rows = [{'event': 'turn', 'text': char * 50} for char in 'ab']
    complete = ''.join(json.dumps(row) + '\n' for row in rows).encode()
    assert 128 < len(complete) <= 256
    path = recording.ROOT / 'turns.jsonl'
    path.write_bytes(complete + b'x' * 200)
    recording._cleanup()
    assert path.read_bytes() == complete


def test_refused_write_does_not_attempt_rollback(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    assert recording.append_turn_log({'event': 'turn', 'turn_id': 'old'})
    path = recording.ROOT / 'turns.jsonl'
    original = path.read_bytes()
    fdopen, mutate = recording.os.fdopen, recording._index_write
    class NoTruncate:
        def __init__(self, handle): self.handle = handle
        def __getattr__(self, name): return getattr(self.handle, name)
        def __enter__(self): return self
        def __exit__(self, *args): self.handle.close()
        def truncate(self, *args): raise AssertionError('refused write attempted rollback')
    monkeypatch.setattr(recording.os, 'fdopen', lambda fd, mode, **kwargs:
                        NoTruncate(fdopen(fd, mode, **kwargs)) if mode == 'ab' else fdopen(fd, mode, **kwargs))
    def refuse(operation, *args, **kwargs):
        if operation.__name__ == 'write':
            raise InterruptedError('synthetic admission refusal')
        return mutate(operation, *args, **kwargs)
    monkeypatch.setattr(recording, '_index_write', refuse)
    assert not recording.append_turn_log({'event': 'turn', 'turn_id': 'refused'})
    assert path.read_bytes() == original


async def test_committed_summary_is_not_replayed_after_close_error(den, tmp_path, monkeypatch):
    import errno
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    recorder.close()
    await recorder.wait_closed()
    den.session._recording_turn_rows['once'] = {'event': 'turn', 'turn_id': 'once'}
    fdopen = recording.os.fdopen
    class CloseError:
        def __init__(self, handle): self.handle = handle
        def __getattr__(self, name): return getattr(self.handle, name)
        def __enter__(self): return self
        def __exit__(self, *args):
            self.handle.close()
            raise OSError(errno.EIO, 'synthetic close error after committed append')
    monkeypatch.setattr(recording.os, 'fdopen', lambda fd, mode, **kwargs:
                        CloseError(fdopen(fd, mode, **kwargs)) if mode == 'ab' else fdopen(fd, mode, **kwargs))
    await recorder.finish_detached({'type': 'turn_finished', 'turn_id': 'once'})
    await recorder.wait_index()
    rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
    assert len(rows) == 1 and rows[0]['turn_id'] == 'once'
    assert not den.session._recording_pending_completions


async def test_relay_wait_recordings_settles_deferred_index(den, tmp_path, monkeypatch):
    from hermes_converse.catchup import Relay
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(den.session)
    recorder.close()
    await recorder.wait_closed()
    den.session._recording_turn_rows['settled'] = {'event': 'turn', 'turn_id': 'settled'}
    relay = Relay(None)
    relay.recording = recorder
    relay.recording = None
    refused = asyncio.Event()
    loop = asyncio.get_running_loop()
    append = recording.append_turn_log
    def refuse(row, **kwargs):
        loop.call_soon_threadsafe(refused.set)
        return False
    monkeypatch.setattr(recording, 'append_turn_log', refuse)
    relay.record_transcript({'type': 'turn_finished', 'turn_id': 'settled'})
    waiter = asyncio.create_task(relay.wait_recordings())
    try:
        await asyncio.wait_for(refused.wait(), 3)
        await asyncio.sleep(0)
        assert not waiter.done()
        await asyncio.wait_for(recorder.wait_closed(wait_for_samples=False), 3)
        monkeypatch.setattr(recording, 'append_turn_log', append)
        await asyncio.wait_for(waiter, 3)
        assert json.loads((recording.ROOT / 'turns.jsonl').read_text())['turn_id'] == 'settled'
    finally:
        monkeypatch.setattr(recording, 'append_turn_log', append)
        await waiter
        await recorder.wait_closed()
