"""Exercise the actual sender through the transport encoder, without a gateway."""
import asyncio
from types import SimpleNamespace
import pytest
from hermes_converse import loop as cl
from hermes_converse.audio_transport import AudioTransport
from hermes_converse.opus import Decoder, RATES
from tests.test_loop import _pace_driver, _pace_turn

@pytest.mark.parametrize("rate", RATES)
@pytest.mark.parametrize("fmt", ["pcm16", "opus"])
def test_paced_packets_through_transport(monkeypatch, rate, fmt):
    async def main():
        now, decoded = [100.0], []
        audio = AudioTransport(fmt, rate, rate)
        decoder = Decoder(rate) if fmt == "opus" else None
        d, turn = _pace_driver([], rate=rate), _pace_turn()
        d.loop = SimpleNamespace(time=lambda: now[0])
        async def sleep(seconds):
            now[0] += seconds
        def receive(packet):
            data = decoder.decode(packet) if decoder else packet
            decoded.append((now[0], data))
        async def send(data):
            for packet in audio.encode(data, rate):
                receive(packet)
        monkeypatch.setattr(cl.asyncio, "sleep", sleep)
        d.send_bytes = send
        raw = bytes(rate * 2 * 3 + 202)  # three seconds plus a partial Opus frame
        turn.pcm_q.put_nowait(raw)
        turn.pcm_q.put_nowait(None)
        try:
            await cl._stream_reply(d, turn, asyncio.get_running_loop().create_future())
            for packet in audio.finish():
                receive(packet)
            end = decoded[0][0]
            for at, data in decoded:
                end = max(end, at) + len(data) / (rate * 2)
                # Opus finish adds encoder lookahead and rounds the final 20 ms frame.
                assert end - at <= 1.54 + 1e-9
            count = sum(len(data) for _, data in decoded)
            if decoder:
                assert len(raw) <= count <= len(raw) + int(rate * 2 * 0.04)
            else:
                assert b"".join(data for _, data in decoded) == raw
        finally:
            audio._close()
            if decoder:
                decoder.close()
    asyncio.run(main())
