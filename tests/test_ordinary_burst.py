"""Actual _serve: immediately available socket input must share service with ready worker."""
import asyncio
from types import SimpleNamespace
from aiohttp import web
from tests.test_snapshot_input import setup_route, cleanup, text
from tests.test_snapshot_order import until

async def test_buffered_pcm_burst_services_ready_worker_without_false_overflow(monkeypatch):
    env = await setup_route(monkeypatch)
    try:
        env.ws.gate.set()
        text(env.ws, {'type':'commands'})
        await until(lambda: any(f.get('type')=='commands' for f in env.ws.frames))
        env.events.clear()
        expected = []
        for i in range(600):
            data = i.to_bytes(2,'little')
            expected.append('pcm:'+data.hex())
            env.ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.BINARY,data=data))
        await until(lambda: env.ws.closed or len(env.events)==len(expected))
        assert not env.ws.closed, f'valid ready-consumer burst detached after {len(env.events)} processed'
        assert env.events == expected
    finally:
        await cleanup(env)

async def test_buffered_pcm_burst_while_snapshot_completes_admits_ready_worker(monkeypatch):
    env = await setup_route(monkeypatch)
    try:
        # Replay is no longer stalled, but its route owner hasn't yet set ordinary_ready.
        env.ws.gate.set()
        expected = []
        for i in range(600):
            data = i.to_bytes(2,'little')
            expected.append('pcm:'+data.hex())
            env.ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.BINARY,data=data))
        await until(lambda: env.ws.closed or len(env.events)==len(expected))
        assert not env.ws.closed, f'burst detached while snapshot was completing: {len(env.events)} processed'
        assert env.events == expected
    finally:
        await cleanup(env)
