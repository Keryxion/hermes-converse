"""Deterministic sender regression: include the chunk just sent in playback lead."""
import asyncio
from types import SimpleNamespace
import pytest
from hermes_converse import loop as cl
from tests.test_loop import _pace_driver, _pace_turn

@pytest.mark.parametrize("rate", [8000, 12000, 16000, 24000, 48000])
@pytest.mark.parametrize("turn_timeout", [0.0, 0.3])
@pytest.mark.parametrize("sizes", [[32768] * 4, [48000] * 3, [131072]])
def test_post_send_lead_is_bounded(monkeypatch, sizes, turn_timeout, rate):
    async def main():
        now = [100.0]
        sent = []
        d, turn = _pace_driver([], rate=rate, turn_timeout=turn_timeout), _pace_turn()
        d.loop = SimpleNamespace(time=lambda: now[0])
        async def sleep(seconds):
            assert seconds > 0
            now[0] += seconds
        async def send(data):
            sent.append((now[0], data))
        monkeypatch.setattr(cl.asyncio, "sleep", sleep)
        d.send_bytes = send
        chunks = [bytes([i + 1]) * n for i, n in enumerate(sizes)]
        for chunk in chunks:
            turn.pcm_q.put_nowait(chunk)
        turn.pcm_q.put_nowait(None)
        await cl._stream_reply(d, turn, asyncio.get_running_loop().create_future())
        assert not turn.timed_out
        assert sent[0][0] == 100.0
        assert b"".join(data for _, data in sent) == b"".join(chunks)
        end = sent[0][0]
        leads = []
        for at, data in sent:
            end = max(end, at) + len(data) / (rate * 2)
            leads.append(end - at)
        assert max(leads) <= 1.5 + 1e-9, leads
    asyncio.run(main())


def test_interruption_during_oversized_chunk_stops_remainder(monkeypatch):
    async def main():
        now, sent = [100.0], []
        d, turn = _pace_driver([], rate=24000), _pace_turn()
        d.loop = SimpleNamespace(time=lambda: now[0])
        async def sleep(seconds):
            now[0] += seconds
            turn.tts_stop.set()
        async def send(data):
            sent.append(data)
        monkeypatch.setattr(cl.asyncio, "sleep", sleep)
        d.send_bytes = send
        turn.pcm_q.put_nowait(b"x" * 240000)  # five seconds in one provider chunk
        turn.pcm_q.put_nowait(None)
        await cl._stream_reply(d, turn, asyncio.get_running_loop().create_future())
        assert sent == [b"x" * 72000]  # the rest is discarded during the first pacing wait
        assert now[0] <= 100.0 + cl.AUDIO_PACE_STEP_SECONDS + 1e-9
    asyncio.run(main())


def test_reconnect_during_split_chunk_discards_old_remainder(monkeypatch):
    async def main():
        now, sent, frames = [100.0], [], []
        d, turn = _pace_driver([], rate=24000), _pace_turn()
        d.loop = SimpleNamespace(time=lambda: now[0])
        d.transcripts, d.record_transcript = True, None
        turn.respeak = False
        async def sleep(seconds):
            now[0] += seconds
            if turn.speech_epoch == 0:
                turn.speech_epoch += 1
                turn.skipping, turn.respeak = True, True
        async def send(data):
            sent.append(data)
        async def send_json(frame):
            frames.append(frame)
        monkeypatch.setattr(cl.asyncio, "sleep", sleep)
        d.send_bytes, d.send_json = send, send_json
        old = {"type": "transcript", "text": "old"}
        fresh = {"type": "transcript", "text": "fresh"}
        turn.pcm_q.put_nowait(cl._Piece(0, old))
        turn.pcm_q.put_nowait(b"x" * 240000)
        turn.pcm_q.put_nowait(cl._Piece(0, old))  # stale queued text and PCM must be skipped
        turn.pcm_q.put_nowait(b"z" * 960)
        turn.pcm_q.put_nowait(cl._Piece(1, fresh))
        turn.pcm_q.put_nowait(b"y" * 960)
        turn.pcm_q.put_nowait(None)
        await cl._stream_reply(d, turn, asyncio.get_running_loop().create_future())
        assert sent == [b"x" * 72000, b"y" * 960]
        assert [f["text"] for f in frames if f["type"] == "transcript"] == ["old", "fresh"]
    asyncio.run(main())


def test_no_rate_fallback_preserves_chunk(monkeypatch):
    async def main():
        sent = []
        d, turn = _pace_driver([], rate=None), _pace_turn()
        async def send(data):
            sent.append(data)
        async def sleep(seconds):
            pytest.fail("unknown-rate fallback must not pace")
        monkeypatch.setattr(cl.asyncio, "sleep", sleep)
        d.send_bytes = send
        turn.pcm_q.put_nowait(b"x" * 131072)
        turn.pcm_q.put_nowait(None)
        await cl._stream_reply(d, turn, asyncio.get_running_loop().create_future())
        assert sent == [b"x" * 131072]
        assert d.session.playback_until == float("inf")
    asyncio.run(main())
