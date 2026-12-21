"""An open gate permits service, but a stalled worker still has bounded admission."""
import asyncio
from types import SimpleNamespace
import pytest
from aiohttp import web
from hermes_converse import route
from tests.test_snapshot_input import setup_route,cleanup,text
from tests.test_snapshot_order import until

@pytest.mark.parametrize('signal',['count_overflow','byte_overflow','cancel','stop'])
async def test_gate_open_stalled_write_keeps_bounds_and_priority(monkeypatch,caplog,signal):
    monkeypatch.setattr(route,'MAX_PENDING_CLIENT_FRAMES',2)
    monkeypatch.setattr(route,'MAX_PENDING_CLIENT_BYTES',4096)
    env=await setup_route(monkeypatch)
    entered,gate,cancelled=asyncio.Event(),asyncio.Event(),asyncio.Event()
    original=env.ws.send_json
    async def send(frame):
        if frame.get('type')=='commands':
            entered.set()
            try:await gate.wait()
            except asyncio.CancelledError:cancelled.set();raise
        await original(frame)
    try:
        env.ws.gate.set()
        text(env.ws,{'type':'commands'})
        await until(lambda:any(f.get('type')=='commands' for f in env.ws.frames))
        env.events.clear()
        env.ws.send_json=send
        text(env.ws,{'type':'commands'})
        await asyncio.wait_for(entered.wait(),1)
        assert env.events==['commands']
        if signal=='byte_overflow':
            monkeypatch.setattr(route,'MAX_PENDING_CLIENT_BYTES',40)
            env.ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.BINARY,data=bytes(41)))
        else:
            env.ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.BINARY,data=b'\x01\x02'))
            if signal=='count_overflow':
                env.ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.BINARY,data=b'\x03\x04'))
            else:text(env.ws,{'type':'cancel'} if signal=='cancel' else {'stop':True})
        if signal=='cancel':
            await until(lambda:env.events==['commands','cancel'])
            assert not env.ws.closed and 'backlog exceeded' not in caplog.text
            gate.set()
            env.ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.BINARY,data=b'\x03\x04'))
            await until(lambda:env.events==['commands','cancel','pcm:0304'])
            assert 'pcm:0102' not in env.events
        else:
            await asyncio.wait_for(env.task,1)
            assert env.ws.closed and cancelled.is_set()
            if signal.endswith('overflow'):assert 'ordinary input backlog exceeded' in caplog.text
            else:assert 'backlog exceeded' not in caplog.text
            before=len(env.ws.frames);gate.set();await asyncio.sleep(0)
            assert len(env.ws.frames)==before
            assert env.events==['commands']
    finally:
        gate.set();await cleanup(env)
