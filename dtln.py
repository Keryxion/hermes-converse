"""DTLN noise suppression (Westhausen & Meyer, Interspeech 2020) for incoming microphone audio.

Two small LSTM models over 32 ms frames every 8 ms: the first masks the magnitude spectrum, the
second filters the resulting samples. 16 kHz only; the output is the input 32 ms later. The
MIT-licensed weights come from the upstream repo at a pinned commit, cached as Silero's are.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Optional

from .silero_vad import ensure_model, model_path

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
FRAME = 512  # 32 ms, which is also the delay
SHIFT = 128  # 8 ms

_URL = "https://raw.githubusercontent.com/breizhn/DTLN/1de1f15a8b5b7e1c44905618ff2ef70ca8277fbc/pretrained_model/"
_MODELS = (
    ("model_1.onnx", "22b91cae3855e5a0620e66a917ca6c82c58db0e842c770f58d86751c5e8d4ae3"),
    ("model_2.onnx", "e20c92f9233fccf29cddf86970d0d0161a03aebccc26d6f4d5639c4d5ec2e639"),
)

_lock = threading.Lock()
_sessions: Optional[tuple] = None
_failure: Optional[str] = None


def load_dtln_sessions() -> tuple[Optional[tuple], Optional[str]]:
    """Return ``(sessions, None)``, or ``(None, reason)`` when DTLN can't run here. Loaded once per
    process; a failure is remembered so every connection doesn't retry the download."""
    global _sessions, _failure
    with _lock:
        if _sessions is not None or _failure is not None:
            return _sessions, _failure
        try:
            import onnxruntime as ort
        except Exception as exc:
            _failure = f"onnxruntime unavailable ({type(exc).__name__})"
            return None, _failure
        try:
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = opts.inter_op_num_threads = 1  # as for Silero
            _sessions = tuple(
                ort.InferenceSession(str(ensure_model(model_path(f"dtln_{name}"), _URL + name, sha256)),
                                     sess_options=opts, providers=["CPUExecutionProvider"])
                for name, sha256 in _MODELS)
        except Exception as exc:
            _failure = f"model unavailable ({exc})"
            logger.debug("dtln load failed", exc_info=True)
        return _sessions, _failure


def load_denoiser(np: Any, model: str, input_rate: int) -> Optional["DtlnStream"]:
    """The connection's denoiser, or ``None`` to hear the audio as received."""
    if model != "dtln":
        return None
    if input_rate != SAMPLE_RATE:
        reason = f"it needs {SAMPLE_RATE} Hz input, not {input_rate}"
    else:
        sessions, reason = load_dtln_sessions()
        if sessions is not None:
            return DtlnStream(sessions, np)
    logger.warning("converse denoise: DTLN unavailable (%s); using raw audio", reason)
    return None


class DtlnStream:
    """Per-connection streaming state. :meth:`feed` returns as many samples as it is given."""

    def __init__(self, sessions: tuple, np: Any) -> None:
        self._np = np
        self._models = [(s, *(i.name for i in s.get_inputs()),
                         tuple(d if isinstance(d, int) else 1 for d in s.get_inputs()[1].shape))
                        for s in sessions]
        self._used = True
        self.reset()

    def reset(self) -> None:
        """Start the next audio from the models' initial state."""
        if not self._used:
            return
        np = self._np
        self._states = [np.zeros(shape, dtype=np.float32) for *_, shape in self._models]
        self._frame = np.zeros(FRAME, dtype=np.float32)
        self._overlap = np.zeros(FRAME, dtype=np.float32)
        self._carry = np.zeros(0, dtype=np.float32)
        # Silence to hand out while the first frame fills.
        self._ready = np.zeros(SHIFT, dtype=np.float32)
        self._used = False

    def _run(self, index: int, value: Any) -> Any:
        session, audio, state, _shape = self._models[index]
        out, self._states[index] = session.run(None, {audio: value, state: self._states[index]})
        return out

    def _hop(self, samples: Any) -> Any:
        np = self._np
        self._frame = np.concatenate([self._frame[SHIFT:], samples])
        spectrum = np.fft.rfft(self._frame)
        mask = self._run(0, np.abs(spectrum).astype(np.float32)[None, None, :])
        masked = np.fft.irfft(spectrum * mask[0, 0]).astype(np.float32)
        block = self._run(1, masked[None, None, :])
        self._overlap = np.concatenate([self._overlap[SHIFT:], np.zeros(SHIFT, np.float32)]) + block[0, 0]
        return self._overlap[:SHIFT]

    def feed(self, block: Any) -> Any:
        """The int16 *block* denoised, 32 ms late."""
        np = self._np
        self._used = True
        self._carry = np.concatenate([self._carry, block.astype(np.float32) / 32768.0])
        done = [self._ready]
        while self._carry.size >= SHIFT:
            done.append(self._hop(self._carry[:SHIFT]))
            self._carry = self._carry[SHIFT:]
        ready = np.concatenate(done)
        out, self._ready = ready[:block.size], ready[block.size:]
        return np.clip(np.round(out * 32768.0), -32768, 32767).astype(np.int16)

    def flush(self) -> Any:
        """The audio still inside the delay, ending a capture. Resets the stream."""
        out = self.feed(self._np.zeros(FRAME, dtype=self._np.int16))
        self.reset()
        return out
