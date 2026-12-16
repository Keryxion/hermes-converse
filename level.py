"""The session's input level: one gain for a device's microphone, learned from its room's floor.

Speech detection needs speech at a usable absolute level, not only above the noise. Measured on an
Echo Dot 2 (2026-11-15): its front end delivers speech at -38..-55 dBFS over a floor near -83 dBFS,
and Silero rates speech 50 dB under ``tests/fixtures/jfk-4s.wav`` (16 dB over that floor) at most
0.24, so no onset, while the same audio 20 dB louder reaches 0.98. A USB or ESP32 microphone's floor
already sits at or above ``TARGET_FLOOR``, and keeps its level. Clients send raw audio (#138): the
level is the server's to handle, on its own copy; traces report levels as received.

The gain is learned from the quietest blocks heard while the session is idle and held while a
capture, a turn or a reply is under way (specs/audio.md): a voice raised over a reply stays louder
than the reply's echo by as much as it was at the microphone, and no word is louder at its end than
at its start.

The room's floor belongs to the device, not to one socket: an Echo reconnects on every server
restart, and its first activation would otherwise start from no gain, its onset coming before
the gain had learned anything (sakura, 2026-11-15: a capture of an Echo's request at 0 dB, Whisper
heard "Thank you."). So the floor is kept per device name in the device's settings (``input_floor``: the
RMS, when it was learned, and how many idle blocks it comes from), and a new session of that device
starts from it. A floor older than ``MAX_FLOOR_AGE_S`` is not used: the device may have moved. Floors
saved by earlier releases in ``<HERMES_HOME>/cache/voice/input-levels.json`` are still read.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

from . import vad

logger = logging.getLogger(__name__)

# The floor the gain brings a quiet device up to, in int16 RMS of a 30 ms block: the lowest room
# floor the detector is built for (vad.MIN_QUIET_FLOOR), so an ordinary microphone (30-80 on a
# low-gain one, 50-300 on most) keeps its level and only a quieter one is lifted.
TARGET_FLOOR = vad.MIN_QUIET_FLOOR
MAX_GAIN = 100.0              # +40 dB: the Echo's -83 dBFS floor (RMS 2-3) comes up to about -59 dBFS
# The floor falls at once and rises slowly. Blocks are learned until an onset starts a capture, so
# speech the detector does not hear yet is in the window too: with a 6 s window at its 20th
# percentile, a far voice's sentence raised the floor from 4.9 to 33 RMS and the gain from +18 to
# +1.6 dB within it, and the speech went unheard (sakura, 2026-11-15). A long window and a
# rise limit keep a sentence from moving it; a TV left on is followed, at 1 dB a second.
FLOOR_PERCENTILE = 20.0       # the gaps between words are not the room: brief dips stay below it
WINDOW_BLOCKS = 600           # 18 s of idle blocks: a sentence is a third of it at most
RISE_DB_PER_S = 1.0
MIN_BLOCKS = 10               # 300 ms before the gain leaves 1
LOG_STEP_DB = 3.0             # a change this large is logged
DIGITAL_SILENCE = 1.0         # blocks under this RMS are not the room


SAVE_STEP_DB = 1.0            # a floor this much moved is saved
MAX_FLOOR_AGE_S = 30 * 86400  # a saved floor older than this is not a starting point
REFRESH_S = 86400             # a floor still holding is saved again this often, so it does not age out


def _store_path() -> Optional[Path]:
    try:
        from hermes_constants import get_hermes_home
    except ImportError:  # no Hermes (tests without a checkout): memory only
        return None
    return get_hermes_home() / "cache" / "voice" / "input-levels.json"


_lock = threading.Lock()
_floors: Optional[dict[str, float]] = None   # device name -> room floor (RMS), loaded once


def _load() -> dict[str, float]:
    global _floors
    if _floors is None:
        _floors = {}
        path = _store_path()
        try:
            if path is not None and path.is_file():
                data = json.loads(path.read_text())
                _floors = {k: float(v) for k, v in data.items() if isinstance(k, str) and float(v) > 0}
        except (OSError, ValueError, TypeError, AttributeError):
            logger.warning("converse input: %s unreadable, starting without saved floors", path)
    return _floors


class InputLevel:
    def __init__(self, np: Any) -> None:
        self._np = np
        self._idle: deque = deque(maxlen=WINDOW_BLOCKS)
        self.gain = 1.0
        self._logged_db = 0.0
        self._device: Optional[str] = None
        self._store: Any = None
        self._saved_at = 0.0
        self._blocks = 0
        self._saved: Optional[float] = None
        self._floor: Optional[float] = None

    def attach(self, device: Optional[str], store: Any = None) -> None:
        """The session's device: start from its room's floor as last learned, and keep learning it.
        ``store`` is the DeviceStore that keeps it."""
        if not device:
            return
        self._store = store
        floor = None
        if store is not None:
            try:
                saved = store.settings().get(device, {}).get("input_floor")
                if isinstance(saved, dict) and float(saved["rms"]) > 0 \
                        and time.time() - float(saved.get("at", 0)) <= MAX_FLOOR_AGE_S:
                    floor, self._saved_at = float(saved["rms"]), float(saved.get("at", 0))
            except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
                logger.warning("converse input: %s floor unreadable, starting without it", device, exc_info=True)
        with _lock:
            if floor is None:
                floor = _load().get(device)
        self._device, self._saved = device, floor
        if floor is not None and not self._idle:
            self._idle.extend([floor] * MIN_BLOCKS)
            self._floor = floor
            self.gain = min(MAX_GAIN, max(1.0, TARGET_FLOOR / max(floor, TARGET_FLOOR / MAX_GAIN)))
            self._logged_db = self.gain_db
            logger.info("converse input: %s starts from its room floor %.1f RMS, gain %+.1f dB", device, floor, self.gain_db)

    def _remember(self, floor: float) -> None:
        if self._device is None:
            return
        now = time.time()
        if (self._saved is not None and abs(20 * math.log10(floor / self._saved)) < SAVE_STEP_DB
                and now - self._saved_at < REFRESH_S):
            return
        self._saved, self._saved_at = floor, now
        with _lock:
            _load()[self._device] = floor
        if self._store is not None:
            try:
                self._store.update_settings(self._device, input_floor={
                    "rms": round(floor, 2), "at": int(now), "blocks": self._blocks})
            except (OSError, sqlite3.Error):
                logger.warning("converse input: cannot save %s's floor", self._device, exc_info=True)

    @property
    def gain_db(self) -> float:
        return 20 * math.log10(self.gain)

    def apply(self, block: Any, *, learn: bool) -> Any:
        """The block at the session's gain. ``learn``: the session is idle, so this block may move it."""
        np = self._np
        rms = float(np.sqrt(np.mean(block.astype(np.float64) ** 2)))
        # Digital silence (a client's padding, a muted stream) says nothing about the room: a real
        # microphone's floor is never under 1 RMS (the Echo's is 2-3)
        if learn and rms >= DIGITAL_SILENCE:
            self._idle.append(rms)
            self._blocks += 1
            if len(self._idle) >= MIN_BLOCKS:
                floor = max(float(np.percentile(self._idle, FLOOR_PERCENTILE)), TARGET_FLOOR / MAX_GAIN)
                if self._floor is not None and floor > self._floor:     # rises slowly, falls at once
                    floor = min(floor, self._floor * 10 ** (RISE_DB_PER_S * vad.BLOCK_MS / 1000 / 20))
                self._floor = floor
                self.gain = min(MAX_GAIN, max(1.0, TARGET_FLOOR / floor))
                self._remember(floor)
                if abs(self.gain_db - self._logged_db) >= LOG_STEP_DB:
                    self._logged_db = self.gain_db
                    logger.info("converse input: room floor %.1f RMS, gain %+.1f dB", floor, self.gain_db)
        if self.gain == 1.0:
            return block
        return np.clip(np.round(block.astype(np.float64) * self.gain), -32768, 32767).astype(np.int16)


# ---------------------------------------------------------------- the copy speech to text gets

STT_PEAK = 0.7 * 32767        # where an utterance's loud end is brought: -3 dBFS
STT_PEAK_PERCENTILE = 99.9    # a click is not the utterance's loud end
STT_MAX_GAIN = 100.0          # +40 dB at most
STT_HIGHPASS_HZ = 100.0       # below the voice: rumble, the room's hum and the noise floor's bulk


def for_stt(np: Any, audio: Any, rate: int) -> Any:
    """The captured utterance as STT gets it: high-passed, then one gain for the whole of it so its loud end sits at
    -3 dBFS. Whisper reads far speech better so (an Echo Dot 2's requests from the next room, large-v3-turbo, mean
    word error rate 0.94 as the session's gain left them, 0.72 so; "Set a timer for 10 minutes" came out right).
    One gain for the utterance: nothing within it moves (specs/audio.md). Never quieter than received."""
    x = np.asarray(audio, dtype=np.float64)
    if x.size < 2:
        return np.asarray(audio, dtype=np.int16)
    spectrum = np.fft.rfft(x)
    spectrum[np.fft.rfftfreq(x.size, 1.0 / rate) < STT_HIGHPASS_HZ] = 0
    x = np.fft.irfft(spectrum, x.size)
    peak = float(np.percentile(np.abs(x), STT_PEAK_PERCENTILE))
    gain = 1.0 if peak <= 0 else min(STT_MAX_GAIN, max(1.0, STT_PEAK / peak))
    return np.clip(np.round(x * gain), -32768, 32767).astype(np.int16)
