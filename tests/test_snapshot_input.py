"""Ordinary FIFO is bounded without making lifecycle input wait behind replay."""
import asyncio,json
from types import SimpleNamespace
import pytest
from aiohttp import web
from hermes_converse import route
from hermes_converse.catchup import Relay,Detached
from tests.test_snapshot_order import Socket,Recording,Synth,until

async def setup_route(monkeypatch):
    monkeypatch.setattr(Recording,'audio',lambda *a,**kw:None,raising=False)
    monkeypatch.setattr(route.diagnostic,'ServerRecording',Recording)
    ws=Socket();relay=Relay(None);events=[]
    def commands():events.append('commands');return [{'name':'help'}]
    async def stop_client():pass
    client=SimpleNamespace(settled=False,stop=stop_client,commands=commands)
    driver=asyncio.get_running_loop().create_future()
    session=SimpleNamespace(enable_turn_control=lambda:None,_active_turn_id='turn',
        stream=SimpleNamespace(discard=lambda:None),stop=lambda:None,
        transcripts=SimpleNamespace(put=lambda text:events.append('typed:'+str(text))),
        feed_audio=lambda data,*a:events.append('pcm:'+data.hex()),
        cancel=lambda target:(events.append('cancel') or True))
    async def resume(transcripts):
        await relay.send_json({'type':'transcript','role':'assistant','text':'prefix','replay':True})
        await relay.send_json({'type':'state','state':'thinking'})
        await relay.send_json({'type':'thinking'})
    control={'resume':resume,'active':lambda:True}
    named=route._NamedConnection();hub=SimpleNamespace(gateway=None,detached={})
    attachment=SimpleNamespace(conversation_id='ordering')
    task=asyncio.create_task(route._serve(ws,session=session,synth=Synth(),cap=4000,client=client,
        settings=SimpleNamespace(),name='Arya',guidance='',quiet_interval=0,
        named_device=SimpleNamespace(device_name='ordering'),named_connection=named,
        hub=hub,attachment=attachment,transcripts=True,relay=relay,
        adopted=Detached(relay,client,session,driver,control)))
    await asyncio.wait_for(ws.entered.wait(),1)
    return SimpleNamespace(ws=ws,driver=driver,task=task,events=events,named=named,hub=hub)

def text(ws,frame):ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.TEXT,data=json.dumps(frame)))

async def cleanup(env):
    env.ws.gate.set();env.task.cancel()
    await asyncio.wait_for(asyncio.gather(env.task,return_exceptions=True),1)
    if not env.driver.done():env.driver.cancel()

@pytest.mark.parametrize('signal',['release','cancel','stop','disconnect','replacement','driver_done'])
async def test_mixed_input_waits_fifo_but_lifecycle_stays_responsive(monkeypatch,signal):
    env=await setup_route(monkeypatch)
    try:
        text(env.ws,{'type':'commands'})
        text(env.ws,{'type':'typed','text':'first'})
        env.ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.BINARY,data=b'\x01\x02'))
        text(env.ws,{'type':'commands'})
        await asyncio.sleep(.02)
        assert env.events==[] and env.ws.frames==[]
        if signal in ('release','cancel'):
            if signal=='release':env.ws.gate.set()
            else:
                text(env.ws,{'type':'cancel','turn_id':'turn'})
                await until(lambda:env.events and env.events[0]=='cancel')
            expected=(['cancel','commands','typed:first','commands'] if signal=='cancel'
                      else ['commands','typed:first','pcm:0102','commands'])
            await until(lambda:len(env.events)==len(expected))
            assert env.events==expected
            if signal=='cancel':
                env.ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.BINARY,data=b'\x03\x04'))
                await until(lambda:env.events[-1]=='pcm:0304')
                assert env.events==expected+['pcm:0304']
            await until(lambda:sum(f['type']=='commands' for f in env.ws.frames)==2)
            if signal=='release':
                assert [f['type'] for f in env.ws.frames[:3]]==['transcript','state','thinking']
                assert env.ws.frames[0]['text']=='prefix'
            else:
                assert not any(f.get('replay') for f in env.ws.frames)
        else:
            if signal=='stop':text(env.ws,{'stop':True})
            elif signal=='disconnect':await env.ws.close()
            elif signal=='replacement':env.named.replaced.set()
            else:env.driver.set_result(None)
            await asyncio.wait_for(env.task,1)
            assert env.ws.closed and env.events==[]
            env.ws.gate.set();await asyncio.sleep(0)
            assert env.ws.frames==[]
    finally:await cleanup(env)

@pytest.mark.parametrize('bound',['count','bytes'])
async def test_ordinary_overflow_aborts_attachment_explicitly(monkeypatch,caplog,bound):
    monkeypatch.setattr(route,'MAX_PENDING_CLIENT_FRAMES',2 if bound=='count' else 32)
    monkeypatch.setattr(route,'MAX_PENDING_CLIENT_BYTES',40 if bound=='bytes' else 4096)
    env=await setup_route(monkeypatch)
    try:
        for _ in range(3):text(env.ws,{'type':'typed','text':'a deliberately long queued message'})
        await asyncio.wait_for(env.task,1)
        assert env.ws.closed and not env.driver.cancelled()  # retain existing unfinished turn
        assert env.events==[] and env.ws.frames==[]
        assert 'ordinary input backlog exceeded' in caplog.text
        assert 'deliberately long' not in caplog.text
        env.ws.gate.set();await asyncio.sleep(0)
        assert env.ws.frames==[]
    finally:await cleanup(env)

@pytest.mark.parametrize('signal',['cancel','stop'])
async def test_full_ordinary_fifo_still_admits_priority_control(monkeypatch,signal):
    monkeypatch.setattr(route,'MAX_PENDING_CLIENT_FRAMES',2)
    env=await setup_route(monkeypatch)
    try:
        text(env.ws,{'type':'commands'});text(env.ws,{'type':'commands'})
        await asyncio.sleep(.01)
        assert not env.events
        text(env.ws,{'type':'cancel'} if signal=='cancel' else {'stop':True})
        if signal=='cancel':
            await until(lambda:env.events==['cancel','commands','commands'])
        else:
            await asyncio.wait_for(env.task,1)
            assert env.ws.closed and not env.events
    finally:await cleanup(env)
