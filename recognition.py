"""Capture-scoped recognition; partial hypotheses never enter the request queue."""
from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from typing import Protocol


class RecognitionSession(Protocol):
    async def push_audio(self, pcm) -> None: ...
    async def finish(self, wav_path: str) -> str: ...
    async def close(self) -> None: ...


class BufferedRecognition:
    """Keep the existing WAV conditioning/provider/model path, including Groq."""

    def __init__(self, transcribe):
        self._transcribe = transcribe

    async def push_audio(self, pcm) -> None:
        pass

    async def finish(self, wav_path: str) -> str:
        return str(await asyncio.to_thread(self._transcribe, wav_path) or '').strip()

    async def close(self) -> None:
        pass


class WhisperLiveRecognition:
    """Collabora faster_whisper wire protocol, verified at 71cc34efacdd.

    Normal server close AFTER our END_OF_AUDIO is the flush boundary. No
    silence/stability timer promotes a partial hypothesis to committed text.
    """

    def __init__(self, url: str, *, model: str = 'small', language: str = 'en',
                 timeout: float = 15, on_partial=None):
        self.url, self.model, self.language = url, model, language
        self.timeout, self.on_partial = timeout, on_partial
        self.uid = uuid.uuid4().hex
        self._socket = self._reader = None
        self._ready = asyncio.Event()
        self._error = None
        self._ending = self._closed = False
        self._committed = {}
        self._partial = ''

    # Match pinned ServeClientBase.MAX_TRANSCRIPT_LENGTH for each bounded
    # (normally <=60 s) capture, including full-speed replay after a cap split.
    # The default wire window of 10 can omit segments committed in one flush.
    SEGMENT_HISTORY_LIMIT = 500

    async def _connect(self):
        from websockets.asyncio.client import connect
        try:
            self._socket = await connect(self.url, open_timeout=self.timeout, close_timeout=1,
                                         max_size=1024 * 1024, max_queue=16)
            await self._socket.send(json.dumps({
                'uid': self.uid, 'language': self.language, 'task': 'transcribe',
                'model': self.model, 'use_vad': False, 'audio_format': 'float32',
                'send_last_n_segments': self.SEGMENT_HISTORY_LIMIT,
            }))
            self._reader = asyncio.create_task(self._receive())
            await asyncio.wait_for(self._ready.wait(), self.timeout)
            self._check()
        except BaseException:
            await self.close()
            raise

    def _check(self):
        if self._error:
            raise RuntimeError('WhisperLive recognition failed') from self._error
        if self._closed:
            raise RuntimeError('Recognition session is closed')

    async def _receive(self):
        assert self._socket is not None
        try:
            async for raw in self._socket:
                message = json.loads(raw)
                if message.get('uid') != self.uid:
                    raise ValueError('WhisperLive uid mismatch')
                if message.get('status') in ('WAIT', 'ERROR', 'WARNING'):
                    raise RuntimeError('WhisperLive server refused recognition')
                if message.get('message') == 'DISCONNECT':
                    raise RuntimeError('WhisperLive server expired recognition')
                if message.get('message') == 'SERVER_READY':
                    if message.get('backend', 'faster_whisper') != 'faster_whisper':
                        raise RuntimeError('Prototype requires faster_whisper backend')
                    self._ready.set()
                if 'segments' in message:
                    partial = []
                    for segment in message['segments']:
                        start, end = float(segment['start']), float(segment['end'])
                        text = segment['text'].strip()
                        if segment.get('completed') is True:
                            # Replayed rolling windows and revisions replace, never append twice.
                            self._committed[start] = (end, text)
                        elif start not in self._committed:
                            partial.append(text)
                    text = ' '.join(partial)
                    if text != self._partial:
                        self._partial = text
                        if self.on_partial:
                            self.on_partial(text)
            if not self._ending:
                raise RuntimeError('WhisperLive disconnected before end of audio')
        except Exception as exc:  # noqa: BLE001 - surface reader failures at finish, never partial success
            self._error = exc
        finally:
            self._ready.set()

    async def push_audio(self, pcm) -> None:
        if self._ending:
            raise RuntimeError('Audio already ended')
        self._check()
        if self._socket is None:
            await self._connect()
        self._check()
        import numpy as np
        audio = (np.asarray(pcm, dtype=np.int16).astype(np.float32) / 32768).astype('<f4')
        assert self._socket is not None
        await asyncio.wait_for(self._socket.send(audio.tobytes()), self.timeout)

    async def finish(self, wav_path: str) -> str:
        self._check()
        if self._socket is None:
            return ''
        try:
            self._ending = True
            await asyncio.wait_for(self._socket.send(b'END_OF_AUDIO'), self.timeout)
            assert self._reader is not None
            await asyncio.wait_for(asyncio.shield(self._reader), self.timeout)
            self._check()
            return ' '.join(text for _, (_, text) in sorted(self._committed.items()) if text)
        finally:
            await self.close()

    async def close(self) -> None:
        self._closed = True
        if self._socket is not None:
            await self._socket.close()
        if self._reader is not None:
            if not self._reader.done():
                self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader
