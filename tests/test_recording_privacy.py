"""Synthetic-only privacy and retention checks for the debug implementation."""
import asyncio
import fcntl
import os
import subprocess
import sys
import time
from types import SimpleNamespace
import wave

import pytest

from hermes_converse import _server_recording as recording


def session():
    return SimpleNamespace(_input_rate=16000, session_id='synthetic',
                           _detector=SimpleNamespace(name='test'))


def configure(monkeypatch, tmp_path):
    monkeypatch.setattr(recording, '_mute_disarmed', False)
    monkeypatch.setattr(recording, 'ROOT', tmp_path / 'recordings')
    monkeypatch.setenv('HERMES_VOICE_DEBUG', '1')
    monkeypatch.setenv('HERMES_CONVERSE_SERVER_RECORDING', '1')


async def test_disabled_gate_stops_existing_stream_and_rms_timeline(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    written = asyncio.Event()
    loop = asyncio.get_running_loop()
    write = recording._Files.write

    def notify_after_write(files, item):
        result = write(files, item)
        if isinstance(item, bytes):
            loop.call_soon_threadsafe(written.set)
        return result

    monkeypatch.setattr(recording._Files, 'write', notify_after_write)
    r = recording.ServerRecording(session())
    r.diagnostic({'type': 'capture_started', 'capture_id': 'capture'})
    r.audio((1000).to_bytes(2, 'little', signed=True) * 1600)
    await asyncio.wait_for(written.wait(), 3)
    monkeypatch.setenv('HERMES_VOICE_DEBUG', '0')
    r.audio(b'\x00\x00' * 1600)
    await r.wait_closed()
    with wave.open(str(next(p for p in recording.ROOT.glob('*.wav') if not p.stem.endswith('-output'))), 'rb') as wav:
        assert wav.getnframes() == 1600
    assert '"rms": 1000.0' in next(recording.ROOT.glob('input-*.jsonl')).read_text()
    assert recording.ROOT.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in recording.ROOT.iterdir())


async def test_idle_recording_creates_no_files(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    r = recording.ServerRecording(session())
    r.frame({'type': 'ready'})
    r.audio(bytes(640))
    r.close()
    await r.wait_closed()
    assert not recording.ROOT.exists()


def test_maintenance_removes_old_pairs_orphans_and_legacy(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    root = recording.ROOT
    root.mkdir()
    old = time.time() - recording.MAX_AGE_SECONDS - 1
    for name in ('input-pair.wav', 'input-pair.jsonl', 'input-orphan.jsonl',
                 'capture-old.wav', 'capture-old.json', 'capture-orphan.json',
                 'input-active.wav', 'input-active.jsonl', 'unrelated.wav'):
        path = root / name
        path.touch()
        os.utime(path, (old, old))
    (root / 'input-fresh.jsonl').touch()
    with (root / 'input-active.jsonl').open('rb') as active:
        fcntl.flock(active, fcntl.LOCK_EX | fcntl.LOCK_NB)
        recording._cleanup()
        assert {p.name for p in root.iterdir()} == {
            'input-active.wav', 'input-active.jsonl', 'input-fresh.jsonl', 'unrelated.wav',
        }
    recording._cleanup()
    assert not (root / 'input-active.wav').exists()


def test_retention_keeps_a_thousand_sets_for_a_week(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    assert recording.MAX_RECORDINGS == 1000
    assert recording.MAX_AGE_SECONDS == 7 * 24 * 60 * 60
    root = recording.ROOT
    root.mkdir()
    day = time.time() - 24 * 60 * 60 - 1
    for index in range(recording.MAX_RECORDINGS - 1):
        path = root / f'input-{index:04}.jsonl'
        path.touch()
        os.utime(path, (day - index, day - index))
    recording._cleanup()
    assert len(list(root.iterdir())) == recording.MAX_RECORDINGS - 1
    files = recording._Files(session())
    try:
        assert files.open()  # the thousandth set fits without eviction
    finally:
        files.close()
    assert len(list(root.iterdir())) == recording.MAX_RECORDINGS
    files = recording._Files(session())
    try:
        assert files.open()  # the next set replaces the oldest
    finally:
        files.close()
    names = {p.name for p in root.iterdir()}
    assert len(names) == recording.MAX_RECORDINGS
    assert f'input-{recording.MAX_RECORDINGS - 2:04}.jsonl' not in names
    assert 'input-0000.jsonl' in names


def test_low_disk_space_skips_new_recordings(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(recording, 'MIN_FREE_BYTES', 1 << 62)
    files = recording._Files(session())
    try:
        assert not files.open()
    finally:
        files.close()
    assert list(recording.ROOT.iterdir()) == []


def test_low_disk_space_at_the_cap_keeps_existing_recordings(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(recording, 'MAX_RECORDINGS', 2)
    monkeypatch.setattr(recording, 'MIN_FREE_BYTES', 1 << 62)
    recording.ROOT.mkdir(mode=0o700, parents=True)
    kept = {recording.ROOT / f'input-{index}.jsonl' for index in range(2)}
    for path in kept:
        path.write_text('{}\n')
    files = recording._Files(session())
    try:
        assert not files.open()
    finally:
        files.close()
    assert set(recording.ROOT.iterdir()) == kept


def test_storage_is_bounded_across_processes(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(recording, 'MAX_RECORDINGS', 1)
    files = recording._Files(session())
    original_open = recording._open_private
    child = """
import runpy, sys, time
from pathlib import Path
from types import SimpleNamespace
m = runpy.run_path(sys.argv[1])
state = m['_enabled'].__globals__
state.update(ROOT=Path(sys.argv[2]), MAX_RECORDINGS=1)
files = m['_Files'](SimpleNamespace(_input_rate=16000, session_id='child',
                                  _detector=SimpleNamespace(name='test')))
try:
    assert not files.open()
finally:
    files.close()
"""
    command = [sys.executable, '-c', child, recording.__file__, str(recording.ROOT)]

    def check_during_reservation(*args):
        monkeypatch.setattr(recording, '_open_private', original_open)
        subprocess.run(command, check=True, timeout=5)
        return original_open(*args)

    monkeypatch.setattr(recording, '_open_private', check_during_reservation)
    try:
        assert files.open()
    finally:
        files.close()
    subprocess.run([command[0], command[1], command[2].replace('assert not files.open()', 'assert files.open()'), *command[3:]],
                   check=True, timeout=5)
    assert len(list(recording.ROOT.iterdir())) == 1


def test_close_releases_other_handles_when_wav_close_fails():
    def fail():
        raise OSError('disk write failed')
    closed = []
    files = recording._Files(session())
    files.wav = SimpleNamespace(close=fail)
    files.events = SimpleNamespace(close=lambda: closed.append('events'))
    files._wav_file = SimpleNamespace(close=lambda: closed.append('file'))
    files.close()
    files.close()
    assert closed == ['file', 'events']


async def test_mute_boundary_does_not_join_samples(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    r = recording.ServerRecording(session())
    r.diagnostic({'type': 'capture_started', 'capture_id': 'capture'})
    for packet in (b'A', b'', b'BC', b'D', b'E'):
        r.audio(packet)
    r.close()
    await r.wait_closed()
    with wave.open(str(next(p for p in recording.ROOT.glob('*.wav') if not p.stem.endswith('-output'))), 'rb') as wav:
        assert wav.readframes(10) == b'BCDE'


def test_large_write_stops_when_disabled_between_chunks(monkeypatch):
    files = recording._Files(session())
    written = []
    active = [True]
    def write(data):
        written.append(data)
        active[0] = False
    monkeypatch.setattr(files, '_current', lambda: True)
    files.wav = SimpleNamespace(writeframes=write)
    files.events = SimpleNamespace(write=lambda line: None)
    monkeypatch.setattr(recording, '_enabled', lambda: active[0])
    assert not files.write(b'\x01\x00' * 16000)
    assert 0 < len(written[0]) < 32000
    assert len(written) == 1


async def test_muted_resampler_tail_never_reaches_recorded_wav(tmp_path, monkeypatch):
    import numpy as np
    from hermes_converse.audio_transport import AudioTransport
    from hermes_converse.loop import ConverseSession

    configure(monkeypatch, tmp_path)
    s = ConverseSession(np)
    transport = AudioTransport('pcm16', 48000, 16000)
    r = recording.ServerRecording(s)
    s.ignore_microphone(muted=True)
    s.feed_encoded_audio(transport, (30000).to_bytes(2, 'little', signed=True) * 480, r.audio)
    s.unmute()
    s.feed_encoded_audio(transport, bytes(960), r.audio)
    r.close()
    await r.wait_closed()
    for path in recording.ROOT.glob('*.wav'):
        with wave.open(str(path), 'rb') as wav:
            assert wav.getnframes() == 0


async def test_muted_opus_decoder_history_never_reaches_recorded_wav(tmp_path, monkeypatch):
    import numpy as np
    import pytest
    from hermes_converse.audio_transport import AudioTransport
    from hermes_converse.loop import ConverseSession
    from hermes_converse.opus import Decoder, Encoder

    configure(monkeypatch, tmp_path)
    try:
        transport = AudioTransport('opus', 16000, 16000)
        muted_encoder, live_encoder = Encoder(16000), Encoder(16000)
    except OSError as exc:
        pytest.skip(str(exc))
    s = ConverseSession(np)
    r = recording.ServerRecording(s)
    try:
        # Independent encoders isolate decoder history from encoder-side lookahead.
        muted = muted_encoder.encode(np.random.default_rng(1).integers(
            -30000, 30000, 320, dtype=np.int16).tobytes())
        live = live_encoder.encode(bytes(640))
        reference = Decoder(16000)
        try:
            expected = reference.decode(live)
        finally:
            reference.close()
        s.ignore_microphone(muted=True)
        s.feed_encoded_audio(transport, muted, r.audio)
        s.unmute()
        s.feed_encoded_audio(transport, live, r.audio)
        r.close()
        await r.wait_closed()
        for path in recording.ROOT.glob('*.wav'):
            with wave.open(str(path), 'rb') as wav:
                assert wav.getnframes() == 0
    finally:
        transport.close()
        muted_encoder.close()
        live_encoder.close()


async def test_mute_without_active_recorder_disarms_future_sessions(tmp_path, monkeypatch):
    import numpy as np
    from hermes_converse import loop

    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(loop.diagnostic, 'disarm', recording.disarm)
    loop.ConverseSession(np).ignore_microphone(muted=True)
    r = recording.ServerRecording(loop.ConverseSession(np))
    r.audio(bytes(640))
    await r.wait_closed()
    assert not recording.ROOT.exists()


async def test_mute_disarms_recording_across_unmute_and_reconnect(tmp_path, monkeypatch):
    import numpy as np
    import pytest
    from hermes_converse.audio_transport import AudioTransport
    from hermes_converse.loop import ConverseSession
    from hermes_converse.opus import Encoder

    configure(monkeypatch, tmp_path)
    try:
        transport, encoder = AudioTransport('opus', 16000, 16000), Encoder(16000)
    except OSError as exc:
        pytest.skip(str(exc))
    s = ConverseSession(np)
    r = recording.ServerRecording(s)
    try:
        s.feed_encoded_audio(transport, encoder.encode(bytes(640)), r.audio)
        s.ignore_microphone(muted=True)
        muted = np.random.default_rng(1).integers(-30000, 30000, 320, dtype=np.int16).tobytes()
        s.feed_encoded_audio(transport, encoder.encode(muted), r.audio)
        s.unmute()
        s.feed_encoded_audio(transport, encoder.encode(bytes(640)), r.audio)
        await asyncio.sleep(0)
        await asyncio.wait_for(r.wait_closed(), 2)
        replacement = recording.ServerRecording(ConverseSession(np))
        s.feed_encoded_audio(transport, encoder.encode(bytes(640)), replacement.audio)
        replacement.close()
        await replacement.wait_closed()
        paths = list(recording.ROOT.glob('*.wav'))
        assert len(paths) <= 1
        for path in paths:
            with wave.open(str(path), 'rb') as wav:
                assert wav.getnframes() in (0, 320)
    finally:
        r.close()
        transport.close()
        encoder.close()


async def test_disarm_discards_queue_and_waits_for_inflight_write(tmp_path, monkeypatch):
    import threading
    configure(monkeypatch, tmp_path)
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    writes = []
    monkeypatch.setattr(recording._Files, 'open', lambda self: True)
    monkeypatch.setattr(recording._Files, 'close', lambda self: None)
    def write(self, item):
        entered.set()
        release.wait(3)
        writes.append(item)
        return True
    monkeypatch.setattr(recording._Files, 'write', write)
    r = recording.ServerRecording(session())
    r.diagnostic({'type': 'capture_started', 'capture_id': 'capture'})
    assert await asyncio.to_thread(entered.wait, 3)
    r.audio(b'queued')
    t = threading.Thread(target=lambda: (recording.disarm(), done.set()))
    t.start()
    await asyncio.sleep(.05)
    assert not done.is_set()
    release.set()
    await asyncio.to_thread(t.join, 3)
    assert done.is_set()
    await asyncio.wait_for(r.wait_closed(), 3)
    assert len(writes) == 1 and writes[0]['frame']['type'] == 'capture_started'


def test_muted_decode_preserves_normal_decoder_state():
    import numpy as np
    from hermes_converse.loop import ConverseSession
    class Audio:
        input_resampler = 'keep'
        input_carry = b'keep'
        decoder = SimpleNamespace(reset=lambda: (_ for _ in ()).throw(AssertionError('reset')))
        def decode(self, packet, target_rate):
            return bytes(640)
    s = ConverseSession(np)
    s.ignore_microphone(muted=True)
    audio = Audio()
    s.feed_encoded_audio(audio, b'packet', lambda data: None)
    assert audio.input_resampler == 'keep' and audio.input_carry == b'keep'


@pytest.mark.parametrize('deleted', ['input', 'output', 'timeline', 'all', 'directory', 'replaced-directory', 'replaced-file'])
def test_deleted_or_replaced_files_start_a_fresh_set(tmp_path, monkeypatch, deleted):
    import json
    import shutil
    configure(monkeypatch, tmp_path)
    files = recording._Files(session())
    assert files.open()
    try:
        files.write(recording._Audio(b'\x01\x00' * 160))
        files.write((b'\x02\x00' * 240, 1234))
        old_stem = files._stem
        if deleted == 'directory':
            shutil.rmtree(recording.ROOT)
        elif deleted == 'replaced-directory':
            recording.ROOT.rename(tmp_path / 'moved-recordings')
            recording.ROOT.mkdir()
        elif deleted == 'all':
            for p in recording.ROOT.iterdir():
                p.unlink()
        else:
            suffix = {'input': '.wav', 'output': '-output.wav', 'timeline': '.jsonl', 'replaced-file': '.wav'}[deleted]
            path = recording.ROOT / (old_stem + suffix)
            path.unlink()
            if deleted == 'replaced-file':
                path.write_bytes(b'replacement')
        assert files.write(recording._Audio(b'\x03\x00' * 160))
        assert files.write((b'\x04\x00' * 240, 5678))
        new_stem = files._stem
        assert new_stem != old_stem
        with wave.open(str(recording.ROOT / (new_stem + '.wav'))) as wav:
            assert wav.readframes(1000) == b'\x03\x00' * 160
        with wave.open(str(recording.ROOT / (new_stem + '-output.wav'))) as wav:
            assert wav.readframes(1000) == b'\x04\x00' * 240
        events = [json.loads(line) for line in (recording.ROOT / (new_stem + '.jsonl')).read_text().splitlines()]
        assert events[0]['session_id'] == 'synthetic'
        assert [e['offset_samples'] for e in events if e['event'] == 'audio'] == [0, 0]
        monkeypatch.setenv('HERMES_CONVERSE_SERVER_RECORDING', '0')
        for p in recording.ROOT.iterdir():
            p.unlink()
        assert not files.write(b'\x05\x00' * 160)
        assert not list(recording.ROOT.iterdir())
    finally:
        files.close()


async def test_running_recorder_recovers_without_reconnect(tmp_path, monkeypatch):
    import shutil
    configure(monkeypatch, tmp_path)
    written = asyncio.Event()
    loop = asyncio.get_running_loop()
    original = recording._Files.write
    def write(files, item):
        result = original(files, item)
        if isinstance(item, bytes):
            loop.call_soon_threadsafe(written.set)
        return result
    monkeypatch.setattr(recording._Files, 'write', write)
    r = recording.ServerRecording(session())
    r.diagnostic({'type': 'capture_started', 'capture_id': 'capture'})
    try:
        r.audio(b'\x01\x00' * 160)
        await asyncio.wait_for(written.wait(), 3)
        shutil.rmtree(recording.ROOT)
        written.clear()
        r.audio(b'\x02\x00' * 160)
        await asyncio.wait_for(written.wait(), 3)
    finally:
        r.close()
        await r.wait_closed()
    paths = list(recording.ROOT.glob('*.wav'))
    with wave.open(str(next(p for p in paths if not p.stem.endswith('-output')))) as wav:
        assert wav.readframes(1000) == b'\x02\x00' * 160


@pytest.mark.parametrize('split', [False, True])
async def test_recorder_discards_half_sample_with_stream_timeout(tmp_path, monkeypatch, split):
    import numpy as np
    from hermes_converse.loop import ConverseSession
    configure(monkeypatch, tmp_path)
    owner = ConverseSession(np, vad_model='energy')
    recorder = recording.ServerRecording(owner)
    recorder.diagnostic({'type': 'capture_started', 'capture_id': 'test'})
    owner.feed_audio(b'\x7f', recorder.audio)
    await owner.stream.read_blocks(1, no_data_seconds=.01)
    assert owner.stream.no_data_return
    packets = (b'\x34', b'\x12\x78\x56') if split else (b'\x34\x12\x78\x56',)
    for packet in packets:
        owner.feed_audio(packet, recorder.audio)
    heard = np.concatenate(await owner.stream.read_blocks(1)).tobytes()
    recorder.close()
    await recorder.wait_closed()
    with wave.open(str(next(recording.ROOT.glob('*.wav')))) as wav:
        assert wav.readframes(wav.getnframes()) == heard == b'\x34\x12\x78\x56'


def test_retention_removes_only_abandoned_staging(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    root = recording.ROOT / 'negative-samples'
    root.mkdir(parents=True)
    abandoned, active, published = root / ('.sample-' + 'a' * 32), root / ('.sample-' + 'b' * 32), root / ('c' * 32)
    for directory in (abandoned, active, published):
        directory.mkdir()
        (directory / 'microphone.wav').write_bytes(b'synthetic data')
    fd = os.open(active, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        recording._cleanup()
        assert not abandoned.exists()
        assert active.exists() and published.exists()
    finally:
        os.close(fd)
    recording._cleanup()
    assert not active.exists()
    assert (published / 'microphone.wav').read_bytes() == b'synthetic data'


@pytest.mark.parametrize('first_sample', [0, 1])
async def test_preroll_trimming_keeps_split_packet_samples_aligned(tmp_path, monkeypatch, first_sample):
    import numpy as np
    from hermes_converse.loop import ConverseSession
    configure(monkeypatch, tmp_path)
    owner = ConverseSession(np, vad_model='energy')
    recorder = recording.ServerRecording(owner)
    raw = b'\x11\x22\x33\x44\x55\x66'
    # The first byte's packet can be removed by pre-roll trimming; its mate must not shift phase.
    for packet in (raw[:1], raw[1:4], raw[4:]):
        owner.feed_audio(packet, recorder.audio)
    detector_pcm = np.concatenate(await owner.stream.read_blocks(1)).tobytes()
    recorder.diagnostic({'type': 'capture_started', 'capture_id': 'split', 'input_start_sample': first_sample})
    recorder.close()
    await recorder.wait_closed()
    with wave.open(str(next(recording.ROOT.glob('*.wav')))) as wav:
        assert wav.readframes(wav.getnframes()) == detector_pcm[first_sample * 2:] == raw[first_sample * 2:]
    rows = [__import__('json').loads(line) for line in next(recording.ROOT.glob('*.jsonl')).read_text().splitlines()]
    audio = [row for row in rows if row.get('event') == 'audio' and row.get('direction') == 'input']
    assert audio[0]['input_start_sample'] == first_sample


def test_cleanup_reclaims_abandoned_index_temps_but_keeps_live_writer(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recording.ROOT.mkdir()
    abandoned = recording.ROOT / ('turns-' + 'a' * 32 + '.tmp')
    active = recording.ROOT / ('turns-' + 'b' * 32 + '.tmp')
    canonical = recording.ROOT / 'turns.jsonl'
    unrelated = recording.ROOT / 'turns-other.tmp'
    symlink = recording.ROOT / ('turns-' + 'c' * 32 + '.tmp')
    for path in (abandoned, active, canonical, unrelated):
        path.write_bytes(b'synthetic transcript')
    symlink.symlink_to(canonical)
    with active.open('rb') as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        recording._cleanup()
        assert not abandoned.exists()
        assert active.exists()
        assert canonical.exists() and unrelated.exists() and symlink.is_symlink()
    recording._cleanup()
    assert not active.exists()
    assert canonical.read_bytes() == b'synthetic transcript'


def test_compaction_protects_temp_during_creation_and_until_publish(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recording.append_turn_log({'event': 'turn', 'text': 'synthetic'})
    open_private = recording._open_private
    rename = recording.os.rename
    observed = []
    def create(directory, name, mode):
        handle = open_private(directory, name, mode)
        recording._cleanup()  # Directory lease protects the gap before the file lease.
        assert (recording.ROOT / name).exists()
        observed.append('created')
        return handle
    def publish(name, *args, **kwargs):
        recording._cleanup()  # File lease protects the completed temporary copy.
        assert (recording.ROOT / name).exists()
        observed.append('published')
        return rename(name, *args, **kwargs)
    monkeypatch.setattr(recording, '_open_private', create)
    monkeypatch.setattr(recording.os, 'rename', publish)
    with recording._locked_directory(lock=False) as directory:
        assert recording._compact_turn_log(directory)
    assert observed == ['created', 'published']
    assert not list(recording.ROOT.glob('turns-*.tmp'))


def test_busy_turn_index_does_not_skip_source_or_staging_cleanup(tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path)
    recording.ROOT.mkdir()
    expired = recording.ROOT / 'input-expired.jsonl'
    expired.write_text('{}\n')
    old = time.time() - recording.MAX_AGE_SECONDS - 1
    os.utime(expired, (old, old))
    staging = recording.ROOT / 'negative-samples' / ('.sample-' + 'a' * 32)
    staging.mkdir(parents=True)
    (staging / 'report.json').write_text('{}')
    abandoned = recording.ROOT / ('turns-' + 'b' * 32 + '.tmp')
    abandoned.write_text('{}\n')
    with recording._turn_log_lock:
        recording._cleanup()
    assert not expired.exists()
    assert not staging.exists()
    assert not abandoned.exists()


async def test_source_recording_opens_while_maintenance_copies_index(tmp_path, monkeypatch):
    import json
    import threading
    configure(monkeypatch, tmp_path)
    recording.ROOT.mkdir()
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 1024)
    path = recording.ROOT / 'turns.jsonl'
    path.write_text(''.join(json.dumps({'event': 'turn', 'text': char * 600}) + '\n' for char in 'ab'))
    copying, audio_written = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    fdopen, write = recording.os.fdopen, recording._ConversationFiles.write
    class PausedCopy:
        def __init__(self, handle): self.handle = handle
        def __getattr__(self, name): return getattr(self.handle, name)
        def __enter__(self): return self
        def __exit__(self, *args): self.handle.close()
        def read(self, amount):
            loop.call_soon_threadsafe(copying.set)
            assert release.wait(3)
            return self.handle.read(amount)
    def pause_index(fd, mode, **kwargs):
        handle = fdopen(fd, mode, **kwargs)
        return PausedCopy(handle) if mode == 'rb' else handle
    def observe(files, item):
        result = write(files, item)
        if isinstance(item, bytes) and files.bytes:
            loop.call_soon_threadsafe(audio_written.set)
        return result
    monkeypatch.setattr(recording.os, 'fdopen', pause_index)
    monkeypatch.setattr(recording._ConversationFiles, 'write', observe)
    maintenance = asyncio.create_task(asyncio.to_thread(recording._cleanup))
    recorder = None
    try:
        await asyncio.wait_for(copying.wait(), 3)
        recorder = recording.ServerRecording(session())
        recorder.diagnostic({'type': 'capture_started', 'capture_id': 'synthetic'})
        recorder.diagnostic({'type': 'turn_started', 'turn_id': 'pending', 'capture_id': 'synthetic'})
        recorder.diagnostic({'type': 'turn_finished', 'turn_id': 'pending', 'reply': 'synthetic'})
        recorder.audio(bytes(320))
        await asyncio.wait_for(audio_written.wait(), 3)
        assert not recorder._task.done()
        assert 'pending' in recorder._session._recording_pending_completions
    finally:
        release.set()
        await maintenance
        if recorder is not None:
            recorder.close()
            await recorder.wait_closed()
    assert path.stat().st_size <= recording.TURN_LOG_MAX_BYTES


@pytest.mark.parametrize('gate', ['debug', 'recording', 'mute'])
def test_disabled_maintenance_only_deletes_without_rewriting_index(tmp_path, monkeypatch, gate):
    configure(monkeypatch, tmp_path)
    recording.ROOT.mkdir()
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 128)
    index = recording.ROOT / 'turns.jsonl'
    original = b'{"event":"turn"}\n' + b'x' * 300
    index.write_bytes(original)
    abandoned = recording.ROOT / ('turns-' + 'a' * 32 + '.tmp')
    abandoned.write_bytes(b'synthetic abandoned transcript')
    if gate == 'mute':
        monkeypatch.setattr(recording, '_mute_disarmed', True)
    else:
        monkeypatch.setenv('HERMES_VOICE_DEBUG' if gate == 'debug' else 'HERMES_CONVERSE_SERVER_RECORDING', '0')
    recording._cleanup()
    assert index.read_bytes() == original
    assert not abandoned.exists()
    assert not list(recording.ROOT.glob('turns-*.tmp'))


@pytest.mark.parametrize('retained_size', [100000, 60000])
def test_mute_between_maintenance_chunks_prevents_copy_and_publish(tmp_path, monkeypatch, retained_size):
    import json
    configure(monkeypatch, tmp_path)
    recording.ROOT.mkdir()
    monkeypatch.setattr(recording, 'TURN_LOG_MAX_BYTES', 131072)
    index = recording.ROOT / 'turns.jsonl'
    original = ''.join(json.dumps({'event': 'turn', 'text': 'x' * size}) + '\n' for size in (160000 - retained_size, retained_size)).encode()
    index.write_bytes(original)
    mutate = recording._index_write
    chunks, attempted = [], []
    def disarm_after_chunk(operation, *args, **kwargs):
        attempted.append(operation.__name__)
        result = mutate(operation, *args, **kwargs)
        if operation.__name__ == 'write':
            chunks.append(len(args[0]))
            recording.disarm()
        return result
    monkeypatch.setattr(recording, '_index_write', disarm_after_chunk)
    recording._cleanup()
    assert chunks == [min(65536, len(original.splitlines(keepends=True)[-1]))]
    assert ('rename' in attempted) == (retained_size <= 65536)
    assert index.read_bytes() == original
    assert not list(recording.ROOT.glob('turns-*.tmp'))
