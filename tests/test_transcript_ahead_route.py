"""Readable text survives a cancellation while reply PCM is still paced, on real local sockets."""
import asyncio
from aiohttp import WSMsgType
from hermes_converse import loop, speech
from hermes_converse.named import DeviceStore
from tests.test_arbitrate_integration import _patch
from tests.test_route import Harness, _speech_then_silence_pcm
from tests.test_gateway_route import _connect

async def test_wire_text_gets_ahead_of_paced_pcm_and_remains_after_cancel(tmp_path, monkeypatch):
    fake = _patch(monkeypatch)
    suffix = "\n\nSecond prepared [detail](https://example.org) is available to read."
    fake.hang, fake.after_hang = True, (suffix,)
    class Streamer:
        sample_rate = 24000
        def stream(self, text):
            yield b"x" * 192000 if "Hello" in text else b"y" * 960
    monkeypatch.setattr(speech, "streaming_provider", lambda cfg: Streamer())
    monkeypatch.setattr(loop, "MAX_AUDIO_LEAD_SECONDS", 1.0)
    async with Harness(fake, device_store=DeviceStore(tmp_path / "devices.db")) as client:
        ws, ready = await _connect(client)
        for chunk in _speech_then_silence_pcm():
            await ws.send_bytes(chunk)
        frames = []
        async with asyncio.timeout(3):
            while True:
                message = await ws.receive()
                if message.type == WSMsgType.BINARY:
                    assert message.data == b"x" * 48000  # rest of the provider chunk is paced
                    break
                frames.append(message.json())
        tid = next(f["turn_id"] for f in frames if f.get("type") == "thinking")
        fake.hang = False
        async with asyncio.timeout(1):
            while not "".join(f.get("text", "") for f in frames if f.get("role") == "assistant").endswith(suffix):
                message = await ws.receive()
                assert message.type == WSMsgType.TEXT, "later PCM arrived before the prepared text"
                frames.append(message.json())
        shown = "".join(f["text"] for f in frames if f.get("role") == "assistant")
        assert shown == "Hello." + suffix
        await ws.send_json({"type": "cancel", "turn_id": tid})
        async with asyncio.timeout(3):
            while not frames or frames[-1].get("type") != "turn_done":
                message = await ws.receive()
                if message.type == WSMsgType.TEXT:
                    frames.append(message.json())
        cut = next(i for i, f in enumerate(frames) if f["type"] == "interrupted")
        assert [f["type"] for f in frames[cut:]] == ["interrupted", "turn_done"]
        assert "".join(f["text"] for f in frames if f.get("role") == "assistant") == shown
        assert not any(f.get("message_id") for f in frames if f.get("role") == "assistant")
        await ws.close()
