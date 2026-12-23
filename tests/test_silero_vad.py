"""Model framing/cache safety plus deterministic and real-model speech regression tests."""
import asyncio
import hashlib
import io
import os
from pathlib import Path
import sys
import wave

import numpy as np
import pytest

from hermes_converse import silero_vad as sv, speech_detector as sd, vad
from hermes_converse.loop import ConverseSession
from hermes_converse.settings import Settings, load_settings

# Retain the loader entry point before the suite's offline autouse fixture patches it.
_load_session = sv.load_silero_session


class RecordingSession:
    def __init__(self, probabilities=()):
        self.calls = []
        self.probabilities = iter(probabilities)

    def run(self, outputs, feeds):
        self.calls.append({key: value.copy() for key, value in feeds.items()})
        return np.array([[next(self.probabilities, 0)]], dtype=np.float32), feeds['state'] + 1


def test_framing_preserves_samples_context_and_connection_state():
    model = RecordingSession()
    stream = sv.SileroStream(model, np)
    audio = np.arange(16 * 480, dtype=np.int16)
    for block in np.split(audio, 16):
        stream.feed(block)
    assert len(model.calls) == 15
    for index, call in enumerate(model.calls):
        assert call['input'].shape == (1, 576)
        np.testing.assert_array_equal(call['input'][0, 64:], audio[index*512:(index+1)*512] / np.float32(32768))
        previous = model.calls[index-1]['input'][0, -64:] if index else np.zeros(64)
        np.testing.assert_array_equal(call['input'][0, :64], previous)
        assert np.all(call['state'] == index)
    other = sv.SileroStream(model, np)
    other.feed(np.zeros(512, dtype=np.int16))
    assert not model.calls[-1]['state'].any()
    assert not model.calls[-1]['input'].any()


@pytest.mark.parametrize('rate', [8000, 22050, 44100, 48000])
def test_resampling_is_continuous_across_network_blocks(rate):
    # Chunk boundaries must not change resampled content or introduce aliasing/state resets.
    samples = (np.sin(np.arange(rate) * 2 * np.pi * 220 / rate) * 5000).astype(np.int16)
    whole_model, chunk_model = RecordingSession(), RecordingSession()
    sv.SileroStream(whole_model, np, input_rate=rate).feed(samples)
    stream = sv.SileroStream(chunk_model, np, input_rate=rate)
    for offset in range(0, len(samples), max(1, rate * 30 // 1000)):
        stream.feed(samples[offset:offset+max(1, rate * 30 // 1000)])
    assert len(whole_model.calls) == len(chunk_model.calls) >= 30
    for whole, chunk in zip(whole_model.calls, chunk_model.calls):
        np.testing.assert_allclose(whole['input'], chunk['input'], atol=1e-6)


def test_probability_waits_for_full_model_window():
    stream = sv.SileroStream(RecordingSession([0.2, 0.9]), np)
    assert stream.feed(np.zeros(480, np.int16)) == 0
    assert stream.feed(np.zeros(480, np.int16)) == pytest.approx(0.2)
    assert stream.feed(np.zeros(480, np.int16)) == pytest.approx(0.9)



def test_reset_restarts_state_context_and_framing():
    model = RecordingSession()
    stream = sv.SileroStream(model, np)
    stream.feed(np.full(512 + 100, 1000, np.int16))  # one window plus a partial carry
    stream.reset()
    stream.feed(np.full(512, 7, np.int16))
    assert len(model.calls) == 2
    assert not model.calls[-1]['state'].any()
    assert not model.calls[-1]['input'][0, :64].any()  # no context from before the reset
    np.testing.assert_array_equal(model.calls[-1]['input'][0, 64:], np.full(512, 7 / 32768, np.float32))
    assert stream.probability == 0


@pytest.mark.parametrize('corrupt', [False, True])
def test_download_verified_and_cached_atomically(tmp_path, monkeypatch, corrupt):
    path = tmp_path / 'model.onnx'
    content = b'verified model'
    if corrupt:
        path.write_bytes(b'bad cached model')
    calls = []
    monkeypatch.setattr(sv, '_model_path', lambda: path)
    monkeypatch.setattr(sv, '_MODEL_SHA256', hashlib.sha256(content).hexdigest())
    def download(url, timeout):
        calls.append((url, timeout))
        return io.BytesIO(content)
    monkeypatch.setattr(sv.urllib.request, 'urlopen', download)
    assert sv._ensure_model() == path
    assert path.read_bytes() == content
    assert sv._ensure_model() == path
    assert len(calls) == 1 and calls[0][1] == 15
    assert list(tmp_path.iterdir()) == [path]


def test_bad_download_is_not_installed(tmp_path, monkeypatch):
    path = tmp_path / 'model.onnx'
    monkeypatch.setattr(sv, '_model_path', lambda: path)
    monkeypatch.setattr(sv.urllib.request, 'urlopen', lambda *a, **kw: io.BytesIO(b'wrong model'))
    with pytest.raises(RuntimeError, match='checksum mismatch'):
        sv._ensure_model()
    assert not list(tmp_path.iterdir())


def test_missing_runtime_is_cached_without_download(monkeypatch):
    monkeypatch.setattr(sv, '_session', None)
    monkeypatch.setattr(sv, '_failure', None)
    monkeypatch.setitem(sys.modules, 'onnxruntime', None)
    monkeypatch.setattr(sv, '_ensure_model', lambda: pytest.fail('must not download without ONNX Runtime'))
    session, reason = _load_session()
    assert session is None and 'onnxruntime unavailable' in reason
    assert _load_session() == (None, reason)


class ScriptedStream:
    def __init__(self, probabilities):
        self.probabilities = iter(probabilities)
        self.calls = 0

    def feed(self, block):
        self.calls += 1
        return next(self.probabilities)


def scripted(monkeypatch, probabilities):
    detector = sd.SpeechDetector(np, model='energy')
    detector._stream = ScriptedStream(probabilities)
    return detector


def test_onset_hysteresis_and_short_burst_rejection(monkeypatch):
    block = np.full(480, 150, np.int16)  # Soft speech can be below the energy trigger.
    detector = scripted(monkeypatch, [0.42]*10 + [0.9]*3 + [0.1] + [0.9]*3 + [0.42]*3)
    events = [detector.feed(block, False) for _ in range(20)]
    assert events[:-1] == [None]*19
    assert events[-1] == 'generation'
    assert detector._stream.calls == 20
    assert detector.quiet is False  # Does not advance recurrent state again.


def test_capture_quiet_uses_speech_off_threshold(monkeypatch):
    detector = scripted(monkeypatch, [0.34, 0.35])
    assert detector.is_quiet(np.ones(480, np.int16))
    assert not detector.is_quiet(np.ones(480, np.int16))


def test_echo_rejected_and_speech_over_echo_detected(monkeypatch):
    # For the loop, playback and its drain tail both pass playing=True.
    detector = scripted(monkeypatch, [0.99]*60)
    echo = [1200, 1500, 900, 1400]*9
    for level in echo:
        assert detector.feed(np.full(480, level, np.int16), True) is None
    events = [detector.feed(np.full(480, 4000, np.int16), True) for _ in range(12)]
    assert 'playback' in events


def test_inference_failure_switches_to_warm_energy_detector(monkeypatch):
    detector = sd.SpeechDetector(np, model='energy')
    for _ in range(20):
        detector.feed(np.full(480, 50, np.int16), False)
    class Broken:
        def feed(self, block):
            raise RuntimeError('runtime failed')
    detector._stream = Broken()
    events = [detector.feed(np.full(480, 3000, np.int16), False) for _ in range(12)]
    assert detector.name == 'energy' and 'inference failed' in detector.fallback_reason
    assert 'generation' in events
    detector._stream = Broken()
    assert detector.is_quiet(np.zeros(480, np.int16))
    assert detector.name == 'energy'


def test_explicit_energy_never_loads_model(monkeypatch):
    monkeypatch.setattr(sd, 'load_silero_session', lambda: pytest.fail('explicit energy must stay offline'))
    assert sd.SpeechDetector(np, model='energy').name == 'energy'


def test_default_settings_and_fallback(monkeypatch):
    assert Settings().vad_model == load_settings({}.get).vad_model == 'silero'
    assert load_settings({'vad_model': 'ENERGY'}.get).vad_model == 'energy'
    assert load_settings({'vad_model': 'unknown'}.get).vad_model == 'silero'
    detector = sd.SpeechDetector(np)
    assert detector.name == 'energy' and detector.fallback_reason


@pytest.fixture
def real_model(monkeypatch):
    path = os.environ.get('HERMES_TEST_SILERO_MODEL')
    if not path:
        pytest.skip('set HERMES_TEST_SILERO_MODEL to a cached upstream model; tests never download weights')
    ort = pytest.importorskip('onnxruntime')
    assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == sv._MODEL_SHA256
    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    session = ort.InferenceSession(path, sess_options=options, providers=['CPUExecutionProvider'])
    monkeypatch.setattr(sd, 'load_silero_session', lambda: (session, None))
    return session


def speech_fixture():
    with wave.open(str(Path(__file__).parent / 'fixtures/jfk-4s.wav'), 'rb') as wav:
        assert wav.getframerate() == 16000
        return np.frombuffer(wav.readframes(wav.getnframes()), np.int16).copy()


@pytest.mark.parametrize('gain', [0.1, 1.0])
@pytest.mark.parametrize('smart_turn', [False, True])
async def test_real_speech_captures_and_endpoints_with_silero(real_model, gain, smart_turn):
    audio = (speech_fixture().astype(np.float32)*gain).astype(np.int16)
    transcribed = []
    def transcribe(path):
        with wave.open(path, 'rb') as wav:
            transcribed.append(wav.getnframes())
        return 'real speech'
    session = ConverseSession(np, vad_model='silero', transcribe=transcribe)
    assert session._detector.name == 'silero'
    class SmartTurn:
        calls = 0
        def turn_complete_probability(self, audio):
            self.calls += 1
            return 0.1 if self.calls == 1 else 0.9
    if smart_turn:
        session._turn_detector = SmartTurn()
    session.start()
    try:
        session.stream.feed(np.concatenate([np.zeros(16000, np.int16), audio,
                                            np.zeros(32000, np.int16)]).tobytes())
        assert await session.transcripts.get_async(3) == 'real speech'
        assert 16000 < transcribed[0] < 8*16000
        if smart_turn:
            assert session._turn_detector.calls == 2
    finally:
        session.stop()
        await asyncio.wait_for(session._worker, 2)


def test_real_model_rejects_noise(real_model):
    detector = sd.SpeechDetector(np)
    noise = np.random.default_rng(1).normal(0, 1500, 3*16000).astype(np.int16)
    assert all(detector.feed(block, False) is None for block in np.split(noise, 100))


def test_playback_baseline_is_available_after_about_half_a_second(monkeypatch):
    detector = scripted(monkeypatch, [0.99]*32)
    for _ in range(16):
        assert detector.feed(np.full(480, 1200, np.int16), True) is None
    # The older port accidentally added 300 ms lag to a full 500 ms warm-up.
    assert 'playback' in [detector.feed(np.full(480, 4000, np.int16), True) for _ in range(12)]


async def test_generation_continuation_is_captured_with_one_evaluation_per_block(monkeypatch):
    import threading
    detector = scripted(monkeypatch, [0.1]*30 + [0.9]*30 + [0.1]*30)
    interrupted = threading.Event()
    session = ConverseSession(np, vad_model='energy',
                              transcribe=lambda path: 'continued speech')
    session._detector = detector
    session.begin_turn('test-turn', on_interrupt=lambda _stop_run: interrupted.set())
    session.start()
    try:
        for _ in range(30):
            detector.feed(np.zeros(480, np.int16), False)
        detector._stream.calls = 0
        session.stream.feed(np.full(30*480, 5000, np.int16).tobytes())
        session.stream.feed(np.zeros(30*480, np.int16).tobytes())
        assert await asyncio.to_thread(interrupted.wait, 2)
        assert await session.transcripts.get_async(2) == 'continued speech'
    finally:
        session.stop()
        await asyncio.wait_for(session._worker, 2)
    assert detector._stream.calls <= 60  # every onset/capture block advances the model once


def test_download_failure_cleans_temporary_file(tmp_path, monkeypatch):
    path = tmp_path / 'model.onnx'
    monkeypatch.setattr(sv, '_model_path', lambda: path)
    def timeout(*a, **kw):
        raise TimeoutError('unreachable')
    monkeypatch.setattr(sv.urllib.request, 'urlopen', timeout)
    with pytest.raises(TimeoutError):
        sv._ensure_model()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('playing', [False, True], ids=['thinking', 'speaker-or-tail'])
@pytest.mark.parametrize('recorded', [False, True], ids=['public-speech', 'recorded-room'])
def test_real_quiet_speech_is_valid_input_but_not_an_interruption(real_model, playing, recorded):
    if recorded:
        path = os.environ.get('HERMES_TEST_BARGE_AUDIO')
        if not path:
            pytest.skip('set HERMES_TEST_BARGE_AUDIO to a reviewed local 16 kHz mono PCM16 recording')
        with wave.open(path, 'rb') as wav:
            assert wav.getnchannels() == 1 and wav.getsampwidth() == 2 and wav.getframerate() == 16000
            original = np.frombuffer(wav.readframes(wav.getnframes()), np.int16).astype(np.float64)
    else:
        original = speech_fixture().astype(np.float64)
    block_peak = max(vad.rms(np, original[i:i + 480]) for i in range(0, original.size, 480))
    assert block_peak > 0
    quiet_speech = np.round(original * (900 / block_peak)).astype(np.int16)
    silence = np.zeros(480, np.int16)

    def blocks(audio):
        for start in range(0, audio.size, 480):
            yield np.pad(audio[start:start + 480], (0, max(0, start + 480 - audio.size)))

    # Do not solve false interruptions by making quiet voices inaudible at idle.
    idle = sd.SpeechDetector(np)
    for _ in range(40):
        idle.feed(silence, False)
    assert any(idle.feed(block, False) == 'generation' for block in blocks(quiet_speech))

    active = sd.SpeechDetector(np)
    for _ in range(40):
        assert active.feed(silence, playing, interrupting=True) is None
    assert all(active.feed(block, playing, interrupting=True) is None for block in blocks(quiet_speech))
    for _ in range(40):
        assert active.feed(silence, playing, interrupting=True) is None
    # The same human voice at ordinary volume must still interrupt.
    assert any(active.feed(block, playing, interrupting=True) is not None
               for block in blocks(original.astype(np.int16)))


def _over_playback(detector, pattern):
    """Feed steady playback bleed, then *pattern*: True = a loud spoken block, False = bleed."""
    for _ in range(40):
        assert detector.feed(np.full(480, 1200, np.int16), True) is None
    return [detector.feed(np.full(480, 4000 if loud else 1200, np.int16), True) for loud in pattern]


def test_words_with_gaps_interrupt_playback(monkeypatch):
    # Three-block words with a one-block gap: never 250 ms unbroken, but 250 ms within the window.
    pattern = ([True]*3 + [False])*5
    probabilities = [0.99]*40 + [0.99 if loud else 0.1 for loud in pattern]
    assert 'playback' in _over_playback(scripted(monkeypatch, probabilities), pattern)


def test_earlier_speech_does_not_raise_the_echo_gate(monkeypatch):
    # A first try too short to interrupt, then the same level again within the 3 s reference.
    pattern = [True]*5 + [False]*30 + [True]*12
    detector = scripted(monkeypatch, [0.99]*(40 + len(pattern)))
    events = _over_playback(detector, pattern)
    assert events[:35] == [None]*35 and 'playback' in events[35:]


def test_a_lone_loud_block_does_not_interrupt_playback(monkeypatch):
    pattern = ([True] + [False]*9)*4
    probabilities = [0.99]*40 + [0.99 if loud else 0.1 for loud in pattern]
    assert _over_playback(scripted(monkeypatch, probabilities), pattern) == [None]*len(pattern)


def recorded_take(name):
    """One take from a checkout of Keryxion/voice-recordings, as int16 PCM at 16 kHz."""
    root = os.environ.get('HERMES_TEST_VOICE_RECORDINGS')
    if not root:
        pytest.skip('set HERMES_TEST_VOICE_RECORDINGS to a checkout of Keryxion/voice-recordings')
    import av
    with av.open(str(Path(root) / 'recordings/2026-11-15' / name)) as container:
        stream = container.streams.audio[0]
        assert stream.rate == 16000
        return np.concatenate([frame.to_ndarray().reshape(-1) for frame in container.decode(stream)]).astype(np.int16)


class _Trace:
    def __init__(self):
        self.attrs = {}

    def set(self, **attrs):
        self.attrs.update(attrs)

    def event(self, name, **attrs):
        pass


class _Unfinished:
    """Smart Turn hearing every pause as mid-thought, so only the limits can end a capture."""

    def turn_complete_probability(self, audio):
        return 0.0


def captures_of(audio, *, cap_ms):
    """Capture *audio* back to back, as (samples, end reason) per capture, until silence ends one."""
    session = ConverseSession(np, vad_model='silero')
    assert session._detector.name == 'silero'
    session._turn_detector = _Unfinished()
    session._max_blocks = cap_ms // vad.BLOCK_MS
    session.stream.feed(np.concatenate([audio, np.zeros(5 * 16000, np.int16)]).tobytes())
    captures = []
    while not captures or captures[-1][1] == 'max_utterance':
        trace = _Trace()
        wav_path, _volume = session._capture(phase=trace)
        with wave.open(wav_path, 'rb') as wav:
            captures.append((np.frombuffer(wav.readframes(wav.getnframes()), np.int16), trace.attrs['endpoint.reason']))
        vad.unlink_quietly(wav_path)
    return captures


@pytest.mark.parametrize('name', ['01-talk-quiet.flac', '02-talk-over-tv.flac'])
def test_a_person_talking_under_the_cap_is_one_capture(real_model, name):
    audio = recorded_take(name)
    (samples, reason), = captures_of(audio, cap_ms=vad.MAX_UTTERANCE_MS)
    assert len(samples) >= len(audio) and reason == 'max_silence'


@pytest.mark.parametrize('name', ['01-talk-quiet.flac', '02-talk-over-tv.flac'])
def test_real_talk_past_the_cap_is_split_at_a_pause(real_model, name):
    """With the cap at 20 s these takes run past it: each capture that reaches it ends in a pause
    the person made, and the captures together are the take, with nothing lost or repeated."""
    audio = recorded_take(name)
    captures = captures_of(audio, cap_ms=20_000)
    assert len(captures) >= 2
    for samples, _reason in captures[:-1]:
        assert len(samples) < 20 * 16000  # ended before the cap, at a pause
    heard = np.concatenate([samples for samples, _reason in captures])
    assert np.array_equal(heard[:len(audio)], audio)


def test_diagnostic_reasons_follow_actual_onset_thresholds(monkeypatch):
    detector = sd.SpeechDetector(np, model='energy')
    monkeypatch.setattr(detector, '_probability', lambda block: .9)
    block = np.full(480, 5000, np.int16)
    for _ in range(5):
        assert detector.feed(block, False) is None
    assert detector.decision['reason'] == 'speech_too_short'
    assert detector.decision['speech_ms'] == 150
    assert detector.feed(block, False) == 'generation'
    assert detector.decision['reason'] == 'accepted'
    assert detector.decision['speech_ms'] == 180
    monkeypatch.setattr(detector, '_probability', lambda block: .1)
    assert detector.feed(block, False) is None
    assert detector.decision['reason'] == 'not_voiced'


class ResettableStream(ScriptedStream):
    resets = 0

    def reset(self):
        self.resets += 1


async def _until(predicate, seconds=2.0):
    for _ in range(int(seconds / 0.01)):
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def test_speech_model_restarts_when_the_client_resumes_after_a_gap():
    detector = sd.SpeechDetector(np, model='energy')
    detector._stream = ResettableStream(iter(lambda: 0.0, 1))
    session = ConverseSession(np, vad_model='energy', transcribe=lambda path: '')
    session._detector = detector
    session.stream.resume_gap_seconds = 0.05
    session.start()
    try:
        session.stream.feed(np.zeros(4800, np.int16).tobytes())
        assert await _until(lambda: detector._stream.calls >= 10)
        before = detector._stream.resets
        await asyncio.sleep(0.1)  # standby: the client sends nothing
        session.stream.feed(np.zeros(4800, np.int16).tobytes())
        assert await _until(lambda: detector._stream.resets == before + 1)
    finally:
        session.stop()
        await asyncio.wait_for(session._worker, 2)


async def test_speech_model_restarts_when_the_reply_has_drained():
    detector = sd.SpeechDetector(np, model='energy')
    detector._stream = ResettableStream(iter(lambda: 0.0, 1))
    session = ConverseSession(np, vad_model='energy', transcribe=lambda path: '')
    session._detector = detector
    session.stream.resume_gap_seconds = 60  # continuous streaming: no gap
    session.begin_turn('t1')
    session.start()
    try:
        session.stream.feed(np.zeros(4800, np.int16).tobytes())
        assert await _until(lambda: detector._stream.calls >= 10)
        session.finish_turn('t1', playback_tail_seconds=30)
        session.stream.feed(np.zeros(4800, np.int16).tobytes())
        assert await _until(lambda: detector._stream.calls >= 20)
        before = detector._stream.resets
        session.playback_ended('t1')
        session.stream.feed(np.zeros(4800, np.int16).tobytes())
        assert await _until(lambda: detector._stream.resets == before + 1)
    finally:
        session.stop()
        await asyncio.wait_for(session._worker, 2)


def _long_non_speech(seconds=15):
    t = np.arange(seconds * 16000) / 16000
    chords = sum(np.sin(2 * np.pi * hz * t) * (1 + np.sin(2 * np.pi * 2 * t)) for hz in (220, 277, 330, 440))
    return np.round(chords * (2000 / np.sqrt(np.mean(chords ** 2)))).astype(np.int16)


async def test_real_speech_after_long_music_and_standby_is_still_heard(real_model):
    # Kitchen, 2026-12-03: a reply and music left Silero's state scoring the next wake's
    # request at 0, so no capture started and the device stayed listening.
    speech = speech_fixture().astype(np.float64)
    soft = np.round(speech * (300 / np.sqrt(np.mean(speech ** 2)))).astype(np.int16)
    transcribed = []
    session = ConverseSession(np, vad_model='silero', transcribe=lambda path: transcribed.append(path) or 'heard')
    session.stream.resume_gap_seconds = 0.05
    session.start()
    try:
        session.stream.feed(_long_non_speech().tobytes())
        assert await _until(lambda: session.stream._carry.size < 480 and not session.stream._chunks, 10)
        await asyncio.sleep(0.1)  # standby
        session.stream.feed(np.concatenate([soft, np.zeros(4 * 16000, np.int16)]).tobytes())
        assert await session.transcripts.get_async(10) == 'heard'
    finally:
        session.stop()
        await asyncio.wait_for(session._worker, 2)


async def test_speech_model_restarts_when_an_approval_question_has_played():
    import time
    detector = sd.SpeechDetector(np, model='energy')
    detector._stream = ResettableStream(iter(lambda: 0.0, 1))
    session = ConverseSession(np, vad_model='energy', transcribe=lambda path: '')
    session._detector = detector
    session.stream.resume_gap_seconds = 60  # continuous streaming: no gap
    session.begin_turn('t1')
    session.answer_hook = lambda transcript: True
    session.playback_until = float('inf')  # the question is still playing
    session.start()
    try:
        session.stream.feed(np.zeros(4800, np.int16).tobytes())
        assert await _until(lambda: detector._stream.calls >= 10)
        before = detector._stream.resets
        session.playback_until = time.monotonic() - 60  # the question has played out
        session.stream.feed(np.zeros(4800, np.int16).tobytes())
        assert await _until(lambda: detector._stream.resets == before + 1)
        session.stream.feed(np.zeros(4800, np.int16).tobytes())
        assert await _until(lambda: detector._stream.calls >= 30)
        assert detector._stream.resets == before + 1  # once per question, not per read
    finally:
        session.stop()
        await asyncio.wait_for(session._worker, 2)


@pytest.mark.parametrize('speech_blocks', [6, 7, 8])  # 180–240 ms: below the interruption minimum
@pytest.mark.parametrize('smart_turn', [False, True])
async def test_short_affirmative_reaches_capture_and_endpoints(monkeypatch, speech_blocks, smart_turn):
    # Isolate onset duration from model accuracy: Silero recognizes the whole short word.
    # The session still runs onset, pre-roll, capture, endpointing and STT dispatch.
    captured = []
    def transcribe(path):
        with wave.open(path, 'rb') as wav:
            captured.append(np.frombuffer(wav.readframes(wav.getnframes()), np.int16).copy())
        return 'yes'

    session = ConverseSession(np, transcribe=transcribe)
    session._detector._stream = ScriptedStream([0.1]*20 + [0.9]*speech_blocks + [0.1]*100)
    class Complete:
        calls = 0
        def turn_complete_probability(self, audio):
            self.calls += 1
            return 0.9
    if smart_turn:
        session._turn_detector = Complete()
    session.start()
    try:
        word = np.full(480*speech_blocks, 150, np.int16)  # below energy onset: model recognizes soft speech
        session.stream.feed(np.concatenate([np.zeros(480*20, np.int16), word,
                                            np.zeros(480*40, np.int16)]).tobytes())
        assert await session.transcripts.get_async(1) == 'yes'
        assert len(captured) == 1
        assert np.count_nonzero(captured[0]) == word.size  # pre-roll keeps even the first phoneme
        if smart_turn:
            assert session._turn_detector.calls == 1
    finally:
        session.stop()
        await asyncio.wait_for(session._worker, 2)


@pytest.mark.parametrize('playing,interrupting', [(False, True), (True, False)])
def test_short_speech_still_cannot_interrupt_a_reply(monkeypatch, playing, interrupting):
    detector = scripted(monkeypatch, [0.1]*30 + [0.9]*8 + [0.1]*20)
    for _ in range(30):
        assert detector.feed(np.full(480, 50, np.int16), playing, interrupting=interrupting) is None
    for _ in range(8):
        assert detector.feed(np.full(480, 6000, np.int16), playing, interrupting=interrupting) is None
    for _ in range(20):
        assert detector.feed(np.full(480, 50, np.int16), playing, interrupting=interrupting) is None
