"""Silero VAD (v6, 16 kHz ONNX) for the converse voice loop.

Speech/non-speech is decided by a 1.3 MB model instead of signal-level thresholds, so a soft
voice is heard and a loud non-speech noise floor (fan, hum, broadband TV hiss) is not, without
calibrating to the room. Runs on the plugin-declared onnxruntime dependency; no torch.

The weights come from the upstream MIT-licensed repo at a pinned tag, verified by sha256, and are
cached under ``<HERMES_HOME>/cache/voice``. :func:`load_silero_session` returns ``None`` (with the
reason) when onnxruntime or the weights are unavailable, so the caller can fall back.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import tempfile
import urllib.request
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_MODEL_FILE = "silero_vad_16k_op15.onnx"
_MODEL_URL = ("https://raw.githubusercontent.com/snakers4/silero-vad/v6.2.3/"
              f"src/silero_vad/data/{_MODEL_FILE}")
_MODEL_SHA256 = "7ed98ddbad84ccac4cd0aeb3099049280713df825c610a8ed34543318f1b2c49"

SAMPLE_RATE = 16000
# The model's input contract at 16 kHz: 512 new samples per call, prefixed by the last 64 samples
# of the previous call, with the recurrent state threaded through.
WINDOW = 512
_CONTEXT = 64

_lock = threading.Lock()
_session: Any = None
_failure: Optional[str] = None


def model_path(name: str) -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "cache" / "voice" / name


def _model_path() -> Path:
    return model_path(_MODEL_FILE)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ensure_model(path: Path, url: str, sha256: str) -> Path:
    """Return the verified model at *path*, downloading it once."""
    if path.is_file() and _sha256(path) == sha256:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    logger.info("voice model: downloading %s (one-time)", path.name)
    # Unique temporary files avoid races between gateway/doctor processes. Bound network waits.
    fd, tmp_name = tempfile.mkstemp(prefix=path.name, suffix=".part", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as target, urllib.request.urlopen(url, timeout=15) as source:
            target.write(source.read())
        if _sha256(tmp) != sha256:
            raise RuntimeError(f"voice model checksum mismatch: {path.name}")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def _ensure_model() -> Path:
    return ensure_model(_model_path(), _MODEL_URL, _MODEL_SHA256)


def load_silero_session() -> tuple[Any, Optional[str]]:
    """Return ``(session, None)``, or ``(None, reason)`` when Silero can't run here. Loaded once per
    process; a failure is remembered so every connection doesn't retry the download."""
    global _session, _failure
    with _lock:
        if _session is not None or _failure is not None:
            return _session, _failure
        try:
            import onnxruntime as ort
        except Exception as exc:
            _failure = f"onnxruntime unavailable ({type(exc).__name__})"
            return None, _failure
        try:
            opts = ort.SessionOptions()
            # A 32 ms window costs ~0.2 ms on one core; more threads only add overhead, and
            # explicit counts avoid onnxruntime's CPU-affinity pinning, which fails in containers.
            opts.intra_op_num_threads = 1
            opts.inter_op_num_threads = 1
            _session = ort.InferenceSession(str(_ensure_model()), sess_options=opts,
                                            providers=["CPUExecutionProvider"])
        except Exception as exc:
            _failure = f"model unavailable ({exc})"
            logger.debug("silero vad load failed", exc_info=True)
        return _session, _failure


class SileroStream:
    """Per-connection streaming state: the recurrent state, the 64-sample context, and a carry
    buffer that reframes arbitrary-size blocks into the model's 512-sample windows."""

    def __init__(self, session: Any, np: Any, *, input_rate: int = SAMPLE_RATE) -> None:
        self._session = session
        self._np = np
        self._input_rate = int(input_rate)
        self._resampler = None
        if self._input_rate != SAMPLE_RATE:
            import av
            self._resampler = av.AudioResampler(format="fltp", layout="mono", rate=SAMPLE_RATE)
        self._sr = np.array(SAMPLE_RATE, dtype=np.int64)
        self.reset()

    def reset(self) -> None:
        """Start the next audio from the model's initial state. Many seconds of reply playback and
        music leave a state that scores the next speech near 0, and standby sends nothing to
        wash it out (Kitchen, 2026-12-03: a 7 s request scored ≤0.18; from a fresh state, 1.0)."""
        np = self._np
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros(_CONTEXT, dtype=np.float32)
        self._carry = np.zeros(0, dtype=np.float32)
        self.probability = 0.0

    def feed(self, block: Any) -> float:
        """Consume one int16 block; return the speech probability of the latest full window."""
        np = self._np
        audio = block.astype(np.float32) / 32768.0
        if self._resampler is not None and audio.size:
            import av
            frame = av.AudioFrame.from_ndarray(audio[None, :], format="fltp", layout="mono")
            frame.sample_rate = self._input_rate
            converted = self._resampler.resample(frame)
            audio = np.concatenate([f.to_ndarray().reshape(-1) for f in converted]) if converted else np.zeros(0, np.float32)
        self._carry = np.concatenate([self._carry, audio])
        while self._carry.size >= WINDOW:
            window, self._carry = self._carry[:WINDOW], self._carry[WINDOW:]
            chunk = np.concatenate([self._context, window])[None, :]
            prob, self._state = self._session.run(
                None, {"input": chunk, "state": self._state, "sr": self._sr})
            self._context = chunk[0, -_CONTEXT:]
            self.probability = float(prob[0, 0])
        return self.probability
