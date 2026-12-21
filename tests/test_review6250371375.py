"""Desired regressions for review claims, exercising production driver/route orchestration."""
import asyncio
from types import SimpleNamespace
import pytest
from aiohttp import web
from hermes_converse import loop as cl, route
from hermes_converse.catchup import Relay
from tests.test_loop import _Ids
from tests.test_transcript_safety import Session, Synth
from tests.test_snapshot_order import Socket, until
from tests.test_snapshot_input import setup_route, cleanup, text

async def launch(monkeypatch, *, ids=None, send=None):
    old,new=Socket(),Socket(); new.gate.set()
    relay=Relay(old);finish=asyncio.Event();control={};turns=[]
    original=cl._Turn
    class Turn(original):
        def __init__(self,*a,**kw):super().__init__(*a,**kw);turns.append(self)
    monkeypatch.setattr(cl,'_Turn',Turn)
    monkeypatch.setattr(Session,'_tail_active',False,raising=False)
    session=Session(['question'])
    async def run(text,on_delta,**kw):
        on_delta('Prepared reply before the handoff.')
        await finish.wait()
        return 'Prepared reply before the handoff.',None
    driver=asyncio.create_task(cl.drive_converse_turns(session=session,synth=Synth(),cap=4000,
        loop=asyncio.get_running_loop(),send_json=send or relay.send_json,send_bytes=relay.send_bytes,
        run_turn=run,history=[],transcripts=True,message_ids=ids or _Ids(),tail_fallback=0,
        control=control,present=lambda:relay.attached))
    return SimpleNamespace(old=old,new=new,relay=relay,finish=finish,control=control,
                           turns=turns,session=session,driver=driver)

async def stop(env,*tasks):
    env.finish.set();env.new.gate.set();env.driver.cancel()
    for task in tasks:task.cancel()
    await asyncio.gather(env.driver,*tasks,return_exceptions=True)

async def test_attachment_during_terminal_cursor_lookup_receives_text_before_cursor(monkeypatch):
    entered,release=asyncio.Event(),asyncio.Event()
    class Ids(_Ids):
        async def assistant_id(self,key):entered.set();await release.wait();return 'assistant-1'
    env=await launch(monkeypatch,ids=Ids());resume=None
    try:
        await until(lambda:any(f.get('role')=='assistant' for f in env.old.frames))
        env.finish.set();await asyncio.wait_for(entered.wait(),1)
        env.relay.attach(env.new)  # history was fetched before storage returned the assistant id
        resume=asyncio.create_task(env.control['resume'](True))
        release.set()
        await asyncio.wait_for(asyncio.gather(env.driver,resume),1)
        visible=''.join(f.get('text','') for f in env.new.frames if f.get('role')=='assistant')
        cursors=[f for f in env.new.frames if f.get('message_id')=='assistant-1']
        assert visible or not cursors, env.new.frames
    finally:
        release.set();await stop(env,*([resume] if resume else []))

async def test_snapshot_delivery_error_does_not_abort_driver_settlement(monkeypatch):
    entered,release,terminal=asyncio.Event(),asyncio.Event(),asyncio.Event()
    relay_ref={}
    async def send(frame):
        if frame.get('replay'):
            entered.set();await release.wait();raise RuntimeError('socket write delivery failure')
        await relay_ref['relay'].send_json(frame)
    env=await launch(monkeypatch,send=send);relay_ref['relay']=env.relay
    resume=None
    original=getattr(cl,'_wait_for_resume',None)
    if original:
        async def wait(turn):
            if asyncio.current_task() is env.driver:terminal.set()
            await original(turn)
        monkeypatch.setattr(cl,'_wait_for_resume',wait)
    try:
        await until(lambda:any(f.get('role')=='assistant' for f in env.old.frames))
        env.relay.attach(env.new);resume=asyncio.create_task(env.control['resume'](True))
        await asyncio.wait_for(entered.wait(),1)
        env.finish.set()
        if original:await asyncio.wait_for(terminal.wait(),1)
        else:await asyncio.sleep(.02)
        release.set()
        results=await asyncio.wait_for(asyncio.gather(env.driver,resume,return_exceptions=True),1)
        assert env.session.turns_ended==1, results
    finally:
        release.set();await stop(env,*([resume] if resume else []))

@pytest.mark.parametrize('transport',['socket','opus_audio'])
async def test_progress_state_await_cannot_publish_to_replacement_before_snapshot(monkeypatch,transport):
    entered,release=asyncio.Event(),asyncio.Event()
    monkeypatch.setattr(cl,'THINKING_FRAME_INTERVAL',.001)
    monkeypatch.setattr(cl,'STATE_POLL_SECONDS',.001)
    env=await launch(monkeypatch);waiting={'value':False}
    env.session.awaiting_answer=lambda:waiting['value']
    original=env.old.send_json;resume=None;audio=None
    async def state(frame):
        if frame.get('type')=='state' and asyncio.current_task().get_coro().__name__=='_report_thinking':
            entered.set();await release.wait()  # Relay captured old socket before this awaited send
        await original(frame)
    if transport=='socket':env.old.send_json=state
    else:
        from hermes_converse import catchup
        from hermes_converse.audio_transport import AudioTransport
        audio=AudioTransport('opus',16000,24000)
        env.relay.audio=audio;env.relay.source_rate=24000
        original_thread=catchup.on_audio_thread
        async def thread(fn,*args,**kwargs):
            if (args and isinstance(args[-1],dict) and args[-1].get('state')=='listening'
                    and asyncio.current_task().get_coro().__name__=='_report_thinking'):
                entered.set();await release.wait()
            return await original_thread(fn,*args,**kwargs)
        monkeypatch.setattr(catchup,'on_audio_thread',thread)
    try:
        await until(lambda:any(f.get('role')=='assistant' for f in env.old.frames))
        await until(lambda:env.turns[0].pcm_chunks>0)  # first speaking transition has completed
        if transport=='socket':env.turns[0].state='listening'
        else:waiting['value']=True
        await asyncio.wait_for(entered.wait(),1)
        env.new.gate.clear();env.relay.attach(env.new)
        resume=asyncio.create_task(env.control['resume'](True));release.set()
        await asyncio.wait_for(env.new.entered.wait(),1)
        await asyncio.sleep(.02)  # include the previously awaited old audio-thread send's completion
        assert not any(f.get('type')=='thinking' for f in env.new.frames), env.new.frames
    finally:
        release.set();await stop(env,*([resume] if resume else []))
        if audio:audio.close()

@pytest.mark.parametrize('authority',['replaced','revoked'])
async def test_dequeued_ordinary_work_does_not_run_after_authority_loss(monkeypatch,authority):
    admitted=asyncio.Event(); queued=set()
    original_queue=asyncio.Queue
    class AdmissionQueue(original_queue):
        def put_nowait(self,item):
            super().put_nowait(item)
            if self.maxsize==route.MAX_PENDING_CLIENT_FRAMES and isinstance(item,tuple):
                msg=item[0]
                if msg.type==web.WSMsgType.BINARY: queued.add('pcm')
                elif msg.type==web.WSMsgType.TEXT and 'queued' in msg.data: queued.add('typed')
                if queued=={'typed','pcm'}: admitted.set()
    monkeypatch.setattr(route.asyncio,'Queue',AdmissionQueue)
    env=await setup_route(monkeypatch)
    try:
        env.ws.gate.set()
        text(env.ws,{'type':'commands'})
        await until(lambda:any(f.get('type')=='commands' for f in env.ws.frames))
        env.events.clear()
        # Reader admits while authoritative; worker waits for the first command's write.
        entered,release=asyncio.Event(),asyncio.Event();original=env.ws.send_json
        async def send(frame):
            if frame.get('type')=='commands':entered.set();await release.wait()
            await original(frame)
        env.ws.send_json=send
        text(env.ws,{'type':'commands'});await asyncio.wait_for(entered.wait(),1)
        text(env.ws,{'type':'typed','text':'queued'})
        env.ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.BINARY,data=b'\x01\x02'))
        # Both frames must have entered the ordinary queue before authority changes.
        await asyncio.wait_for(admitted.wait(),2)
        if authority=='replaced':env.named.replaced.set()
        else:env.ws._voice_revoked=True
        release.set()  # work already queued is runnable before owner teardown necessarily executes
        await asyncio.wait_for(env.task,2)
        assert env.events==['commands'],env.events
    finally:
        await cleanup(env)

async def test_snapshot_text_and_count_describe_same_prefix_when_hook_appends(monkeypatch):
    env=await launch(monkeypatch);resume=None;original=cl.speech.display_text
    def display(value,*a,**kw):
        if asyncio.current_task() and asyncio.current_task().get_coro().__name__ in ('_snapshot','resume'):
            env.turns[0].on_delta(' Later hook delta.')  # deterministic hook interleave at text/count boundary
        return original(value,*a,**kw)
    try:
        await until(lambda:any(f.get('role')=='assistant' for f in env.old.frames))
        monkeypatch.setattr(cl.speech,'display_text',display)
        env.relay.attach(env.new);resume=asyncio.create_task(env.control['resume'](True))
        await asyncio.wait_for(resume,1)
        snapshot=next(f for f in env.new.frames if f.get('replay'))
        assert snapshot['text']=='Prepared reply before the handoff.'
        assert env.turns[0].replayed_deltas==1, (snapshot,env.turns[0].replayed_deltas)
    finally:await stop(env,*([resume] if resume else []))
