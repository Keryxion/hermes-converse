"""Conversation boundaries, overlapping turns, and the writer/decoder contract."""
import asyncio
import json
import time
import wave

import pytest

from hermes_converse import _server_recording as recording
from tests.test_recording_privacy import configure, session


def frame(kind, *, direction='diagnostic', **fields):
    return {'event': direction, 'received_unix_ms': int(time.time() * 1000),
            'frame': {'type': kind, **fields}}


def events(root):
    return [json.loads(line) for line in next(root.glob('input-*.jsonl')).read_text().splitlines()]


@pytest.fixture
def files(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    f = recording._ConversationFiles(session())
    yield f
    f.finish('shutdown')


def capture(f, cid):
    assert f.write(frame('capture_started', capture_id=cid, wake=False))


def start(f, tid, cid=None):
    if cid:
        f.write(frame('capture_finished', capture_id=cid, outcome='request'))
    assert f.write(frame('turn_started', turn_id=tid, capture_id=cid, source='speech' if cid else 'server'))


def finish(f, tid, *, action='standby', playback=False, outcome='completed'):
    assert f.write(frame('turn_finished', turn_id=tid, next_action=action,
                         playback_pending=playback, outcome=outcome))


def test_idle_audio_and_setup_do_not_allocate_files(files):
    for _ in range(200):
        files.write(recording._Audio(bytes(640)))
        files.write(frame('vad', accepted=False, reason='quiet'))
    files.write(frame('ready', direction='server'))
    files.write(frame('state', direction='client', state='standby'))
    assert not recording.ROOT.exists()
    assert files.pre_roll_bytes == 38400
    assert len(files.pre_roll) <= recording.QUEUE_SIZE


def test_preroll_is_trimmed_by_samples_and_rebased(files):
    for value in range(4):
        files.write(recording._Audio(bytes([value, 0]) * 8000))
    capture(files, 'c1')
    files.write(recording._Audio(b'\x04\x00' * 1600))
    files.write(frame('capture_finished', capture_id='c1', outcome='empty'))
    timeline = events(recording.ROOT)
    path = next(recording.ROOT.glob('*.wav'))
    with wave.open(str(path)) as wav:
        assert wav.readframes(30000) == b'\x01\x00' * 3200 + b'\x02\x00' * 8000 + b'\x03\x00' * 8000 + b'\x04\x00' * 1600
    chunks = [e for e in timeline if e['event'] == 'audio']
    assert [e['offset_samples'] for e in chunks] == [0, 3200, 11200, 19200]
    assert timeline[-1]['reason'] == 'empty'
    assert not list(recording.ROOT.glob('*-output.wav'))


def test_followups_and_barge_in_stay_in_one_file_until_standby(files):
    capture(files, 'c1'); start(files, 't1', 'c1')
    files.write(frame('speaking', direction='server', turn_id='t1'))
    files.write((b'\x01\x00' * 240, int(time.time() * 1000)))
    finish(files, 't1', action='listen', playback=True)
    capture(files, 'c2')  # accepted before interruption ends the first playback
    files.write(frame('interrupted', direction='server', turn_id='t1'))
    files.write(frame('playback_ended', turn_id='t1', reason='interrupted'))
    start(files, 't2', 'c2')
    finish(files, 't2', action='listen')
    capture(files, 'c3'); start(files, 't3', 'c3')
    finish(files, 't3', playback=True)
    files.write(frame('state', direction='client', turn_id='t1', state='standby'))
    assert files.events is not None  # stale report cannot finish the current playback
    files.write(recording._Audio(b'\x03\x00' * 160))
    files.write(frame('playback_ended', turn_id='t3', reason='reported'))
    assert files.events is None
    assert len(list(recording.ROOT.glob('input-*.jsonl'))) == 1
    timeline = events(recording.ROOT)
    assert [e['frame']['turn_id'] for e in timeline if e.get('frame', {}).get('type') == 'turn_started'] == ['t1', 't2', 't3']
    assert timeline[-1]['reason'] == 'standby'
    assert next(e for e in timeline if e.get('event') == 'audio' and e.get('direction') == 'output')['turn_id'] == 't1'
    # Late reports cannot leak into the next conversation.
    files.write(frame('playback_ended', turn_id='t2', reason='reported'))
    files.write(frame('stt_completed', capture_id='c2', text='old'))
    start(files, 't4')
    finish(files, 't4')
    paths = list(recording.ROOT.glob('input-*.jsonl'))
    assert len(paths) == 2
    newest = next(p for p in paths if 't4' in p.read_text())
    assert 't2' not in newest.read_text() and 'old' not in newest.read_text()
    assert not newest.with_suffix('.wav').exists()  # text-only server turn


@pytest.mark.parametrize('ending', ['empty', 'abandoned', 'answer', 'no_audio_data', 'stt_error'])
def test_unsuccessful_captures_have_terminal_reasons(files, ending):
    capture(files, 'c1')
    if ending == 'no_audio_data':
        files.write(frame('stt_skipped', capture_id='c1', reason=ending))
    elif ending == 'stt_error':
        files.write(frame('stt_error', capture_id='c1'))
    files.write(frame('capture_finished', capture_id='c1', outcome=ending if ending in ('answer', 'abandoned') else 'empty'))
    assert files.events is None
    assert events(recording.ROOT)[-1]['reason'] == ending
    assert len(list(recording.ROOT.iterdir())) == 1


def test_failed_followup_does_not_end_active_conversation(files):
    start(files, 't1'); finish(files, 't1', action='listen')
    capture(files, 'c2')
    files.write(frame('capture_finished', capture_id='c2', outcome='empty'))
    assert files.events is not None
    files.write(frame('state', direction='client', state='standby', turn_id='t1'))
    assert events(recording.ROOT)[-1]['reason'] == 'standby'


def test_standby_during_capture_waits_for_new_turn_and_playback(files):
    capture(files, 'c1')
    files.write(frame('state', direction='client', state='standby'))
    assert files.events is not None
    start(files, 't1', 'c1')
    finish(files, 't1', action='listen', playback=True)
    files.write(frame('playback_ended', turn_id='t1', reason='timeout'))
    assert files.events is not None  # new turn's listen supersedes early standby
    files.write(frame('state', direction='client', state='standby', turn_id='t1'))
    assert files.events is None


def test_denied_wake_closes_but_not_during_capture(files):
    files.write(frame('wake', direction='client', claim_id='w1'))
    capture(files, 'c1')
    files.write(frame('wake_deny', direction='server', claim_id='w1'))
    assert files.events is not None
    start(files, 't1', 'c1'); finish(files, 't1')
    assert events(recording.ROOT)[-1]['reason'] == 'standby'


async def test_wake_timeout_and_max_age_are_per_recording(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(recording, 'WAKE_TIMEOUT_SECONDS', .02)
    r = recording.ServerRecording(session())
    r.frame({'type': 'wake', 'claim_id': 'wake'}, direction='client')
    async with asyncio.timeout(3):
        while not list(recording.ROOT.glob('input-*.jsonl')) or 'wake_timeout' not in next(recording.ROOT.glob('input-*.jsonl')).read_text():
            await asyncio.sleep(.01)
    assert r._queue is not None  # the socket remains able to record a new conversation
    monkeypatch.setattr(recording, 'MAX_DURATION_SECONDS', .02)
    r.diagnostic({'type': 'turn_started', 'turn_id': 't2', 'source': 'server'})
    async with asyncio.timeout(3):
        while len(list(recording.ROOT.glob('input-*.jsonl'))) < 2 or not any('max_age' in p.read_text() for p in recording.ROOT.glob('input-*.jsonl')):
            await asyncio.sleep(.01)
    r.close(); await r.wait_closed()


def test_overlapping_turns_label_output_samples_with_their_turn_id(files):
    capture(files, 'c1'); start(files, 't1', 'c1')
    files.write(frame('transcript', role='user', turn_id='t1', text='First'))
    files.write(frame('speaking', direction='server', turn_id='t1'))
    now = int(time.time() * 1000)
    files.write((b'\x01\x00' * 240, now))
    capture(files, 'c2')
    files.write(frame('interrupted', direction='server', turn_id='t1'))
    finish(files, 't1', action='listen', outcome='barged')
    start(files, 't2', 'c2')
    files.write(frame('speaking', direction='server', turn_id='t2'))
    files.write((b'\x02\x00' * 240, now))
    finish(files, 't2')
    path = next(recording.ROOT.glob('input-*.jsonl'))
    timeline = [json.loads(line) for line in path.read_text().splitlines()]
    assert [e['frame']['turn_id'] for e in timeline
            if e.get('frame', {}).get('type') == 'turn_started'] == ['t1', 't2']
    assert timeline[-1]['reason'] == 'standby'
    chunks = [e for e in timeline if e.get('event') == 'audio' and e.get('direction') == 'output']
    assert [(e['turn_id'], e['offset_samples'], e['samples']) for e in chunks] == [
        ('t1', 0, 240), ('t2', 240, 240)]
    with wave.open(str(path.with_name(path.stem + '-output.wav'))) as wav:
        assert wav.readframes(240) == b'\x01\x00' * 240
        assert wav.readframes(240) == b'\x02\x00' * 240



@pytest.mark.parametrize('interrupt_tail', [False, True])
async def test_socket_followup_and_tail_barge_share_recording(tmp_path, monkeypatch, interrupt_tail):
    from hermes_converse import speech
    from tests.test_arbitrate_integration import _patch
    from tests.test_gateway_route import _connect
    from tests.test_route import Harness, _FakeStreamer, _patch_speech, _collect_turn, _speech_then_silence_pcm
    configure(monkeypatch, tmp_path)
    fake = _patch(monkeypatch)
    _patch_speech(monkeypatch, _FakeStreamer([b'\x01\x00' * 2400]))
    words = iter(['first', 'second', 'third'])
    monkeypatch.setattr(speech, 'transcribe_wav', lambda *a, **kw: next(words, ''))

    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)

    async with Harness(fake) as client:
        ws, _ = await _connect(client)
        await ws.send_json({'type': 'state', 'state': 'standby'})
        await asyncio.sleep(.03)
        assert not list(recording.ROOT.glob('input-*.jsonl'))
        await ws.send_bytes(b''.join(_speech_then_silence_pcm()))
        first, _ = await _collect_turn(ws, drain=not interrupt_tail)
        tid1 = first[-1]['turn_id']
        await ws.send_bytes(b''.join(_speech_then_silence_pcm()))
        if interrupt_tail:
            interrupted, _ = await _collect_turn(ws)
            assert any(f['type'] == 'interrupted' and f['turn_id'] == tid1 for f in interrupted)
        second, _ = await _collect_turn(ws)
        tid2 = second[-1]['turn_id']
        assert tid1 != tid2
        await ws.send_json({'type': 'state', 'turn_id': tid2, 'state': 'standby'})
        await wait_for(lambda: any('recording_ended' in p.read_text() for p in recording.ROOT.glob('input-*.jsonl')))
        paths = list(recording.ROOT.glob('input-*.jsonl'))
        assert len(paths) == 1
        first_recording = paths[0].read_text()
        assert tid1 in first_recording and tid2 in first_recording
        timeline = [json.loads(line) for line in first_recording.splitlines()]
        started = [e['frame'] for e in timeline if e.get('frame', {}).get('type') == 'turn_started']
        assert len(started) == 2 and all(f['capture_id'] for f in started)
        for f in started:
            assert any(e.get('frame', {}).get('capture_id') == f['capture_id'] and
                       e.get('frame', {}).get('type') == 'capture_started' for e in timeline)
        await ws.send_bytes(b''.join(_speech_then_silence_pcm()))
        third, _ = await _collect_turn(ws)
        await wait_for(lambda: len(list(recording.ROOT.glob('input-*.jsonl'))) == 2)
        assert third[-1]['turn_id'] not in paths[0].read_text()
        await ws.send_json({'stop': True})
        await ws.close()


def test_expired_idle_preroll_is_not_replayed(files, monkeypatch):
    now = time.time()
    files.write(recording._Audio(b'\x01\x00' * 1600))
    monkeypatch.setattr(recording.time, 'time', lambda: now + 3)
    capture(files, 'c1')
    assert not list(recording.ROOT.glob('*.wav'))
    assert not any(e['event'] == 'audio' for e in events(recording.ROOT))


def test_deletion_restarts_active_turn_without_copying_removed_audio(files):
    import shutil
    capture(files, 'c1'); start(files, 't1', 'c1')
    files.write(recording._Audio(b'\x01\x00' * 160))
    old = files._stem
    shutil.rmtree(recording.ROOT)
    files.write(recording._Audio(b'\x02\x00' * 160))
    assert files._stem != old
    timeline = events(recording.ROOT)
    assert timeline[0]['reason'] == 'files_replaced'
    assert any(e.get('frame', {}).get('type') == 'turn_started' and e['frame']['turn_id'] == 't1' for e in timeline)
    with wave.open(str(next(recording.ROOT.glob('*.wav')))) as wav:
        assert wav.readframes(1000) == b'\x02\x00' * 160
    finish(files, 't1')
    assert events(recording.ROOT)[-1]['reason'] == 'standby'


@pytest.mark.parametrize('burst', [False, True])
@pytest.mark.parametrize('failure', [None, 'replaced', 'low_space', 'mute_metadata', 'cancel_prepare'])
async def test_negative_is_preserved_immediately_without_report_audio(files, monkeypatch, failure, burst):
    f = files
    base = int(time.time() * 1000)
    cid, report_cid = 'a' * 32, 'b' * 32
    def send(kind, t, **fields):
        assert f.write({'event': 'diagnostic', 'received_unix_ms': base+t, 'frame': {'type': kind, **fields}})
    def mic(value, t):
        item = recording._Audio(value.to_bytes(2, 'little', signed=True) * 16000)
        item.timestamp = base+t
        item.sample_end = 16000 if value == 1000 else 32000
        assert f.write(item)
    send('capture_started', 100, capture_id=cid, wake=True, input_start_sample=0)
    if burst:
        item = recording._Audio((1000).to_bytes(2, 'little', signed=True) * 16000
                                + (3000).to_bytes(2, 'little', signed=True) * 16000)
        item.timestamp, item.sample_end = base+1000, 32000
        assert f.write(item)
    else:
        mic(1000, 1000)
    # The endpoint is processed after the whole burst arrived, but owns only its first half.
    send('endpoint', 2500, capture_id=cid, input_end_sample=16000)
    send('transcript', 1001, turn_id='original', role='user', text='Background television')
    send('turn_started', 1100, turn_id='original', capture_id=cid)
    send('transcript', 1101, turn_id='original', role='assistant', text='Original reply')
    f.write(frame('speaking', direction='server', turn_id='original'))
    f.write(((2000).to_bytes(2, 'little', signed=True) * 2400, base+1200))
    send('turn_finished', 1300, turn_id='original', next_action='listen')
    send('capture_started', 1600, capture_id=report_cid, wake=False)
    if not burst:
        mic(3000, 2500)
    send('turn_started', 2600, turn_id='report', capture_id=report_cid)
    f.write(frame('speaking', direction='server', turn_id='report'))
    f.write(((4000).to_bytes(2, 'little', signed=True) * 2400, base+2700))
    send('false_wake', 2800, capture_id=cid, turn_id='report', claim_id='w1', reason='television')
    saved = recording.ROOT / 'negative-samples' / cid
    if failure == 'replaced':
        old = recording.ROOT / (f._stem + '.wav')
        replacement = old.with_suffix('.replacement')
        with wave.open(str(replacement), 'wb') as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
            wav.writeframes(b'\x77\x77' * 16000)
        replacement.replace(old)
    elif failure == 'low_space':
        from types import SimpleNamespace
        monkeypatch.setattr(recording.os, 'statvfs', lambda path: SimpleNamespace(f_bavail=1, f_frsize=1))
    elif failure == 'mute_metadata':
        original = recording._negative_write
        async def mute_after_report(armed, operation, *args, **kwargs):
            result = await original(armed, operation, *args, **kwargs)
            if operation.__name__ == 'write' and args[0].startswith(b'{'):
                # Every report byte is already on disk before leaving the gated write.
                report = next((recording.ROOT / 'negative-samples').glob('.sample-*/report.json'))
                assert report.read_bytes() == args[0]
                await recording._short_io(recording.disarm)
            return result
        monkeypatch.setattr(recording, '_negative_write', mute_after_report)
    elif failure == 'cancel_prepare':
        from pathlib import Path
        mkdir = Path.mkdir
        loop, task = asyncio.get_running_loop(), asyncio.current_task()
        def cancel_after_create(path, *args, **kwargs):
            result = mkdir(path, *args, **kwargs)
            if path.name.startswith('.sample-'):
                loop.call_soon_threadsafe(task.cancel)
            return result
        monkeypatch.setattr(Path, 'mkdir', cancel_after_create)
    if failure:
        with pytest.raises(asyncio.CancelledError if failure == 'cancel_prepare' else OSError):
            await recording.preserve_negative(*f.negative_jobs.pop(0))
        assert not saved.exists()
        assert not list(saved.parent.glob('.sample-*'))
        return
    await recording.preserve_negative(*f.negative_jobs.pop(0))
    metadata = json.loads((saved / 'report.json').read_text())
    with wave.open(str(saved / 'microphone.wav'), 'rb') as wav:
        assert wav.readframes(wav.getnframes()) == (1000).to_bytes(2, 'little', signed=True) * 16000
    with wave.open(str(saved / metadata['replies'][0]), 'rb') as wav:
        assert wav.readframes(wav.getnframes()) == (2000).to_bytes(2, 'little', signed=True) * 2400
    assert metadata['turn']['transcript'] == 'Background television'
    assert metadata['turn']['turn_id'] == 'original'
    f.finish('disconnected')
    monkeypatch.setattr(recording, 'MAX_AGE_SECONDS', -1)
    recording._cleanup()
    assert not list(recording.ROOT.glob('input-*.jsonl'))
    assert (saved / 'microphone.wav').exists()


def test_reconnect_preserves_pending_turn_summary(files):
    first = files
    cid = 'a' * 32
    capture(first, cid)
    first.write(frame('transcript', turn_id='ongoing', role='user', text='Keep this whole request'))
    start(first, 'ongoing', cid)
    first.write(frame('transcript', turn_id='ongoing', role='assistant', text='Before reconnect. '))
    original_stem = first._stem
    first.finish('disconnected')
    resumed = recording._ConversationFiles(first.session)
    try:
        resumed.write(frame('turn_started', turn_id='ongoing', capture_id=None, source='resume'))
        resumed.write(frame('transcript', turn_id='ongoing', role='assistant', text='After reconnect.'))
        finish(resumed, 'ongoing')
        rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
        turn = next(row for row in rows if row['event'] == 'turn')
        assert turn['capture_id'] == cid
        assert turn['transcript'] == 'Keep this whole request'
        assert turn['reply'] == 'Before reconnect. After reconnect.'
        assert turn['recording'] == original_stem
        assert len(turn['recordings']) == 2
    finally:
        resumed.finish('shutdown')


async def test_reporting_turn_cannot_be_saved_as_its_own_negative(files):
    cid = 'a' * 32
    capture(files, cid)
    start(files, 'report', cid)
    files.write(frame('false_wake', capture_id=cid, turn_id='report', claim_id='w1'))
    await recording.preserve_negative(*files.negative_jobs.pop(0))
    assert not (recording.ROOT / 'negative-samples' / cid).exists()


@pytest.mark.parametrize('mute', [False, True])
async def test_negative_scan_yields_to_other_recorders(tmp_path, monkeypatch, mute):
    configure(monkeypatch, tmp_path)
    entered, release, other_written = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_lines, original_write = recording._json_lines, recording._Files.write
    async def paused(path):
        entered.set()
        await release.wait()
        async for row in original_lines(path):
            yield row
    monkeypatch.setattr(recording, '_json_lines', paused)
    loop = asyncio.get_running_loop()
    def observed(files, item):
        result = original_write(files, item)
        if files.session.device_name == 'Other':
            loop.call_soon_threadsafe(other_written.set)
        return result
    monkeypatch.setattr(recording._Files, 'write', observed)
    owner, other = session(), session()
    owner.device_name, other.device_name = 'Owner', 'Other'
    first, second = recording.ServerRecording(owner), recording.ServerRecording(other)
    try:
        cid = 'a' * 32
        owner.stream = __import__('types').SimpleNamespace(received_samples=16000, read_samples=0, pcm_epoch=0)
        first.diagnostic({'type': 'capture_started', 'capture_id': cid, 'wake': True, 'input_start_sample': 0})
        first.audio(b'\x01\x00' * 16000)
        first.diagnostic({'type': 'endpoint', 'capture_id': cid, 'input_end_sample': 16000})
        first.diagnostic({'type': 'turn_started', 'capture_id': cid, 'turn_id': 'target'})
        first.diagnostic({'type': 'turn_finished', 'turn_id': 'target', 'next_action': 'listen'})
        first.diagnostic({'type': 'false_wake', 'capture_id': cid, 'turn_id': 'report', 'claim_id': 'w1'})
        await asyncio.wait_for(entered.wait(), 3)
        if mute:
            recording.disarm()
        else:
            second.diagnostic({'type': 'capture_started', 'capture_id': 'b' * 32, 'wake': False})
            second.audio(b'\x02\x00' * 1600)
            await asyncio.wait_for(other_written.wait(), 2)
    finally:
        release.set()
        first.close(); second.close()
        await asyncio.gather(first.wait_closed(), second.wait_closed())
    assert (recording.ROOT / 'negative-samples' / ('a' * 32) / 'microphone.wav').exists() is (not mute)


async def test_close_drains_already_posted_diagnostic_marker(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recorder = recording.ServerRecording(session())
    cid = 'a' * 32
    recorder.diagnostic({'type': 'capture_started', 'capture_id': cid, 'wake': True})
    asyncio.get_running_loop().call_soon(recorder.diagnostic, {
        'type': 'false_wake', 'capture_id': cid, 'turn_id': 'report', 'claim_id': 'w1'})
    recorder.close()
    await recorder.wait_closed()
    rows = [json.loads(line) for line in (recording.ROOT / 'turns.jsonl').read_text().splitlines()]
    assert rows[-1]['event'] == 'false_wake'


def test_sample_preroll_trims_audio_even_with_setup_frames_first(files):
    files.write(frame('ready', direction='server'))
    for value in range(4):
        item = recording._Audio(value.to_bytes(2, 'little') * 8000)
        item.sample_end = (value + 1) * 8000
        item.sample_keep_from = max(0, item.sample_end - 19200)
        files.write(item)
    assert files.pre_roll_bytes == 38400
    files.write(frame('capture_started', capture_id='target', input_start_sample=16000))
    with wave.open(str(recording.ROOT / (files._stem + '.wav'))) as wav:
        assert wav.readframes(wav.getnframes()) == b'\x02\x00' * 8000 + b'\x03\x00' * 8000
    audio = [e for e in events(recording.ROOT) if e.get('event') == 'audio']
    assert audio[0]['input_start_sample'] == 16000


@pytest.mark.parametrize('mute', [False, True])
async def test_preservation_retries_root_lock_without_holding_privacy_gate(files, monkeypatch, mute):
    import fcntl
    import os
    # Use an explicitly bounded capture that can actually be archived.
    files.write(frame('capture_started', capture_id='a' * 32, input_start_sample=0))
    item = recording._Audio(b'\x01\x00' * 1600)
    item.sample_end = 1600
    files.write(item)
    files.write(frame('endpoint', capture_id='a' * 32, input_end_sample=1600))
    start(files, 'target', 'a' * 32)
    finish(files, 'target', action='listen')
    files.write(frame('false_wake', capture_id='a' * 32, turn_id='report', claim_id='wake'))
    blocked = asyncio.Event()
    write = recording._negative_write
    async def observe(*args, **kwargs):
        try:
            return await write(*args, **kwargs)
        except BlockingIOError:
            blocked.set()
            raise
    monkeypatch.setattr(recording, '_negative_write', observe)
    fd = os.open(recording.ROOT, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    task = asyncio.create_task(recording.preserve_negative(*files.negative_jobs.pop()))
    try:
        await asyncio.wait_for(blocked.wait(), 2)
        if mute:
            await asyncio.wait_for(recording._short_io(recording.disarm), 1)
            with pytest.raises(OSError, match='disarmed'):
                await asyncio.wait_for(task, 2)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            await asyncio.wait_for(task, 2)
    finally:
        os.close(fd)
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert (recording.ROOT / 'negative-samples' / ('a' * 32) / 'microphone.wav').exists() is (not mute)


async def test_reconnected_marker_keeps_original_wake_source(files):
    cid = 'a' * 32
    files.write(frame('capture_started', capture_id=cid, input_start_sample=0))
    item = recording._Audio(b'\x01\x00' * 1600)
    item.sample_end = 1600
    files.write(item)
    files.write(frame('endpoint', capture_id=cid, input_end_sample=1600))
    start(files, 'original', cid)
    finish(files, 'original', action='listen')
    source = files._stem
    files.finish('disconnected')
    replacement = recording._ConversationFiles(files.session)
    try:
        capture(replacement, 'b' * 32)
        reporting = replacement._stem
        assert source != reporting
        replacement.write(frame('false_wake', capture_id=cid, claim_id='A', turn_id='report'))
        marker = json.loads((recording.ROOT / 'turns.jsonl').read_text().splitlines()[-1])
        assert marker['recording'] == source
        await recording.preserve_negative(*replacement.negative_jobs.pop())
        report = json.loads((recording.ROOT / 'negative-samples' / cid / 'report.json').read_text())
        assert report['marker']['recording'] == source
        assert report['source_recording'] == source
    finally:
        replacement.finish('shutdown')
