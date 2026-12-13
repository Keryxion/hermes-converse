"""DTLN noise suppression: the framing, and which audio of a session goes through it."""

from __future__ import annotations

import asyncio
import os
import wave
from pathlib import Path

import numpy as np
import pytest

from hermes_converse import dtln, loop
from hermes_converse.loop import ConverseSession
from hermes_converse.settings import load_settings

_load_sessions = dtln.load_dtln_sessions
JFK = Path(__file__).parent / "fixtures" / "jfk-4s.wav"


class _Input:
    def __init__(self, name, shape):
        self.name, self.shape = name, shape


class _Model:
    """Passes its audio through times *scale*, counting calls in the recurrent state."""

    def __init__(self, shape, scale):
        self._inputs = [_Input("audio", shape), _Input("state", [1, 2, 128, 2])]
        self.scale, self.states = scale, []

    def get_inputs(self):
        return self._inputs

    def run(self, _, feeds):
        self.states.append(float(feeds["state"].flat[0]))
        audio = feeds["audio"]
        out = np.ones_like(audio) if self.scale is None else audio * self.scale
        return out, feeds["state"] + 1


def _identity():
    # An all-ones mask, and a quarter of each frame: four overlapping frames add up to the input.
    return _Model([1, 1, 257], None), _Model([1, 1, 512], 0.25)


@pytest.mark.parametrize("block", [480, 100, 512])
def test_output_is_the_input_32_ms_later_whatever_the_block_size(block):
    stream = dtln.DtlnStream(_identity(), np)
    audio = np.random.default_rng(1).integers(-8000, 8000, block * 40).astype(np.int16)
    out = [stream.feed(audio[i:i + block]) for i in range(0, audio.size, block)]
    assert [o.size for o in out] == [block] * 40 and out[0].dtype == np.int16
    out = np.concatenate(out + [stream.flush()])
    assert not out[:dtln.FRAME].any()
    # The first three hops have fewer than four overlapping frames.
    assert np.abs(out[dtln.FRAME + 384:].astype(int) - audio[384:]).max() <= 1


def test_reset_restarts_the_models_and_drops_buffered_audio():
    first, second = _identity()
    stream = dtln.DtlnStream((first, second), np)
    stream.feed(np.full(480, 1000, np.int16))
    stream.reset()
    first.states.clear()
    assert not stream.feed(np.zeros(1024, np.int16)).any()
    assert first.states[0] == 0


def test_setting():
    assert load_settings({}.get).denoise_model == "none"
    assert load_settings({"denoise_model": " DTLN "}.get).denoise_model == "dtln"
    assert load_settings({"denoise_model": "rnnoise"}.get).denoise_model == "none"


def test_audio_is_left_alone_unless_dtln_can_run(monkeypatch):
    monkeypatch.setattr(dtln, "load_dtln_sessions", lambda: pytest.fail("not asked for"))
    assert dtln.load_denoiser(np, "none", 16000) is None
    assert dtln.load_denoiser(np, "dtln", 24000) is None
    monkeypatch.setattr(dtln, "load_dtln_sessions", lambda: (None, "model unavailable"))
    assert dtln.load_denoiser(np, "dtln", 16000) is None


def test_a_wrong_download_is_refused(monkeypatch, tmp_path):
    import io

    from hermes_converse import silero_vad

    monkeypatch.setattr(silero_vad.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(b"wrong"))
    with pytest.raises(RuntimeError, match="checksum"):
        silero_vad.ensure_model(tmp_path / "dtln_model_1.onnx", "https://example.invalid", "0" * 64)
    assert not list(tmp_path.iterdir())


class _Halve:
    """A denoiser that is easy to spot: half the level, no delay."""

    def __init__(self):
        self.fed = 0

    def feed(self, block):
        self.fed += block.size
        return block // 2

    def flush(self):
        return np.zeros(0, np.int16)

    def reset(self):
        pass


async def _heard(monkeypatch, *, playing, denoise_model="dtln"):
    """The loudest sample STT gets of a 6000-amplitude burst, and how much the denoiser was fed."""
    denoiser = _Halve()
    monkeypatch.setattr(loop, "load_denoiser", lambda np, model, rate: denoiser if model == "dtln" else None)
    peaks = []

    def transcribe(path):
        with wave.open(path) as w:
            peaks.append(int(np.abs(np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(int)).max()))
        return "heard"

    session = ConverseSession(np, vad_model="energy", denoise_model=denoise_model, smart_turn_enabled=False,
                              transcribe=transcribe)
    if playing:
        session.set_playing(True)
    rng = np.random.default_rng(2)
    noise = lambda n: rng.integers(-60, 60, n).astype(np.int16)  # noqa: E731
    loud = rng.choice(np.array([-6000, 6000], np.int16), 16000)
    session.start()
    try:
        session.stream.feed(np.concatenate([noise(16000), loud, noise(32000)]).tobytes())
        await session.transcripts.get_async(8)
    finally:
        session.stop()
        await asyncio.wait_for(session._worker, 2)
    return peaks[0], denoiser.fed


async def test_a_request_heard_while_listening_is_denoised(monkeypatch):
    raw, unfed = await _heard(monkeypatch, playing=False, denoise_model="none")
    peak, fed = await _heard(monkeypatch, playing=False)
    assert not unfed and fed and peak == pytest.approx(raw / 2, rel=0.01)


async def test_speech_over_a_reply_is_heard_as_received(monkeypatch):
    _, fed = await _heard(monkeypatch, playing=True)
    assert fed == 0


def test_real_models_remove_noise_and_keep_speech():
    directory = os.environ.get("HERMES_TEST_DTLN_MODELS")
    if not directory:
        pytest.skip("set HERMES_TEST_DTLN_MODELS to cached upstream models; tests never download weights")
    import onnxruntime as ort

    sessions = tuple(ort.InferenceSession(str(Path(directory) / name), providers=["CPUExecutionProvider"])
                     for name, _ in dtln._MODELS)
    with wave.open(str(JFK)) as w:
        speech = np.frombuffer(w.readframes(w.getnframes()), np.int16)
    noise = np.random.default_rng(3).normal(0, 300, speech.size).astype(np.int16)

    def run(audio):
        stream = dtln.DtlnStream(sessions, np)
        out = [stream.feed(audio[i:i + 480]) for i in range(0, audio.size - 479, 480)]
        return np.concatenate(out + [stream.flush()])[dtln.FRAME:].astype(np.float64)

    rms = lambda x: np.sqrt(np.mean(np.square(x.astype(np.float64))))  # noqa: E731
    assert rms(run(noise)[16000:]) < rms(noise) * 0.3
    clean = run(speech)
    assert np.corrcoef(clean, speech[:clean.size])[0, 1] > 0.8
