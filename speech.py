"""The one module that imports Hermes core speech helpers (STT, TTS, text normalisation).

Everything the plugin needs from core that is not yet on the public plugin API goes through here,
so ``hermes plugins validate`` reports private imports from exactly one file and the upstream PR
that publishes these helpers (``transcribe_audio``, ``resolve_streaming_provider``,
``text_to_speech_tool``) only ever touches this module. Each wrapper looks the core name up at call
time, so a test that patches the core module — or patches this one — is honoured.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable, Iterator, Optional

from . import vad
from .level import for_stt


logger = logging.getLogger(__name__)

SOURCE_LABEL = "converse"  # the caller-surface label the ``pre_transcription`` hook receives


# ── STT ──

def stt_model_override() -> Optional[str]:
    """STT model override for the converse loop (mirrors the dashboard resolver): the local provider
    prefers ``stt.local.model`` (default ``base``); every other provider uses ``stt.model``."""
    from hermes_cli.config import load_config

    stt = load_config().get("stt") or {}
    if str(stt.get("provider") or "").strip().lower() == "local":
        local = stt.get("local") if isinstance(stt.get("local"), dict) else {}
        return (local or {}).get("model") or "base"
    return stt.get("model")


def _conditioned_copy(wav_path: str) -> Optional[str]:
    """The capture as speech to text gets it (level.py for_stt: high-passed, one gain up to -3 dBFS), in a temp WAV;
    None when it cannot be made, and the capture goes as it is. The capture itself stays as received."""
    try:
        import wave

        import numpy as np

        with wave.open(wav_path, "rb") as w:
            if w.getsampwidth() != 2 or w.getnchannels() != 1:
                return None
            rate, audio = w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        return vad.write_wav(np, for_stt(np, audio, rate), sample_rate=rate)
    except Exception:
        logger.debug("converse: STT copy not made, the capture goes as it is", exc_info=True)
        return None


def transcribe_wav(wav_path: str, *, model: Optional[str] = None) -> str:
    """Transcribe one captured WAV through the configured STT provider and apply the plugin's
    transcript policy: a Whisper hallucination on silence is dropped, ``no_speech`` is an
    empty transcript rather than an error, and a failure is logged and treated as nothing heard."""
    from tools.transcription_tools import transcribe_audio
    from tools.voice_mode_transcript import is_whisper_hallucination

    stt_path = _conditioned_copy(wav_path)
    try:
        result = transcribe_audio(stt_path or wav_path, model=model, source=SOURCE_LABEL)
    finally:
        if stt_path:
            vad.unlink_quietly(stt_path)
    if not isinstance(result, dict):
        return ""
    if not result.get("success"):
        if not result.get("no_speech"):
            logger.debug("converse transcription failed: %s", result.get("error"))
        return ""
    transcript = str(result.get("transcript") or "").strip()
    if transcript and is_whisper_hallucination(transcript):
        logger.info("converse: filtered Whisper hallucination %r", transcript)
        return ""
    return transcript


# ── TTS ──

def load_tts_config() -> dict[str, Any]:
    from tools.tts_tool import _load_tts_config

    return _load_tts_config()


def tts_text_cap(tts_config: dict[str, Any]) -> int:
    """The configured provider's per-request max text length."""
    from tools.tts_tool import _get_provider, _resolve_max_text_length

    return _resolve_max_text_length(_get_provider(tts_config), tts_config)


def streaming_provider(tts_config: dict[str, Any]) -> Any:
    """The configured provider's chunked PCM streamer (``.sample_rate`` + ``.stream(text)``), or
    ``None`` when it has no chunked API (edge, the default)."""
    from tools import tts_streaming

    return tts_streaming.resolve_streaming_provider(tts_config)


def text_to_speech(text: str) -> Any:
    """One-shot synthesis through the configured provider: the JSON result envelope
    (``{success, file_path, ...}``) ``text_to_speech_tool`` returns."""
    from tools import tts_tool

    return tts_tool.text_to_speech_tool(text)


def _transcript_scrubber() -> Any:
    from agent.think_scrubber import StreamingThinkScrubber, THINK_TAG_NAMES

    names = "|".join(re.escape(name) for name in THINK_TAG_NAMES)
    complete = re.compile(rf"<(/?)({names})(?=[\s>])[^>]*>", re.I)
    private = re.compile(rf"^</?(?:{names})(?=[\s>]|$)", re.I)
    prefixes = tuple("<" + slash + name.lower() for name in THINK_TAG_NAMES for slash in ("", "/"))

    class TranscriptScrubber(StreamingThinkScrubber):
        def __init__(self):
            super().__init__()
            self.tag_tail = ""

        def _is_block_boundary(self, buf, idx, already_emitted):
            # Known reasoning markers are reserved, including inline and code examples.
            return True

        def feed(self, text):
            text, self.tag_tail = self.tag_tail + text, ""
            start = text.rfind("<")
            if start >= 0 and ">" not in text[start:]:
                tail = text[start:]
                if any(tag.startswith(tail.lower()) for tag in prefixes) or private.match(tail):
                    text, self.tag_tail = text[:start], tail
            return super().feed(complete.sub(lambda m: "<" + m[1] + m[2] + ">", text))

        def flush(self):
            # Only true EOF releases ordinary partial-tag prose. Idle/Aside keeps state.
            tail, self.tag_tail = self.tag_tail, ""
            visible = "" if private.match(tail) else super().feed(tail)
            return visible + super().flush()

    return TranscriptScrubber()


def sentence_chunker() -> Any:
    """Use Hermes sentence boundaries after stateful private-content filtering."""
    from tools.tts_streaming import SentenceChunker

    class TranscriptChunker(SentenceChunker):
        def __init__(self):
            super().__init__()
            self.scrubber = _transcript_scrubber()

        def feed(self, delta):
            return super().feed(self.scrubber.feed(delta))

    return TranscriptChunker()


def flush_sentences(chunker: Any, *, final: bool = False) -> list[str]:
    """Drain prepared prose, retaining whitespace and private parser state until EOF."""
    if final and (scrubber := getattr(chunker, "scrubber", None)) is not None:
        chunker.buf += scrubber.flush()
    tail, chunker.buf = chunker.buf, ""
    return [tail] if tail else []


def display_text(text: str, *, final: bool = True) -> str:
    """Hide reserved private blocks without normalizing Markdown or whitespace."""
    from tools.tts_text_normalize import strip_nonspoken_blocks

    scrubber = _transcript_scrubber()
    text = scrubber.feed(text) + (scrubber.flush() if final else "")
    text = strip_nonspoken_blocks(text)
    marker = text.strip().upper()
    return "" if marker and "[SILENT]".startswith(marker) else text


def sentence_boundary_re() -> Any:
    from tools.tts_streaming import SENTENCE_BOUNDARY_RE

    return SENTENCE_BOUNDARY_RE


def strip_markdown(text: str) -> str:
    """The shared TTS cleaner: markdown, emoji, think blocks, units, newlines."""
    from tools.tts_text_normalize import _strip_markdown_for_tts

    return _drop_empty_brackets(_strip_markdown_for_tts(text))


_EMPTY_BRACKETS_RE = re.compile(r"\s*[(\[{]\s*[)\]}]")


def _drop_empty_brackets(text: str) -> str:
    """Brackets left empty once a link or URL inside them was removed: "merged ( )." -> "merged."."""
    return _EMPTY_BRACKETS_RE.sub("", text)


def pcm_chunks(streamer: Any, text: str) -> Iterator[bytes]:
    return streamer.stream(text)
