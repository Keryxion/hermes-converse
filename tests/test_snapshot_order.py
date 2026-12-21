"""Independent requirements on exact packaged heads; source implementation is not altered."""
import asyncio
import json
from types import SimpleNamespace
import pytest
from aiohttp import web
from hermes_converse import loop as cl, route
from hermes_converse.catchup import Relay, Detached
from tests.test_loop import _Ids
from tests.test_transcript_safety import Session, Synth

async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate(): await asyncio.sleep(0)

class Socket:
    def __init__(self):
        self.frames, self.inbox = [], asyncio.Queue()
        self.entered, self.gate, self.started, self.received = (asyncio.Event() for _ in range(4))
        self.closed, self.close_code = False, None
    async def send_json(self, frame):
        if frame.get('replay'):
            self.entered.set()
            await self.gate.wait()
        self.frames.append(frame)
    async def send_bytes(self, data): pass
    async def close(self, **kwargs):
        self.closed = True
        self.inbox.put_nowait(None)
    def get(self, key, default=None): return default
    def __aiter__(self): self.started.set(); return self
    async def __anext__(self):
        item = await self.inbox.get()
        if item is None: raise StopAsyncIteration
        self.received.set()
        return item

@pytest.mark.parametrize("phase", ["socket_write", "user_prerequisite"])
async def test_progress_must_not_precede_running_snapshot_on_replacement(monkeypatch, phase):
    monkeypatch.setattr(cl, 'THINKING_FRAME_INTERVAL', .005)
    monkeypatch.setattr(cl, 'STATE_POLL_SECONDS', .001)
    old, new, finish, control = Socket(), Socket(), asyncio.Event(), {}
    relay = Relay(old)
    ids_entered, ids_release = asyncio.Event(), asyncio.Event()
    class Ids(_Ids):
        async def user_message(self, *args):
            ids_entered.set()
            if phase == 'user_prerequisite': await ids_release.wait()
            return 'user-1', 'question'
    async def run(text, on_delta, **kwargs):
        on_delta('Prepared prefix long enough to display.')
        await finish.wait()
        return 'Prepared prefix long enough to display.', None
    task = asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']), synth=Synth(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=relay.send_json, send_bytes=relay.send_bytes, run_turn=run, history=[],
        transcripts=True, message_ids=Ids(), tail_fallback=0, control=control))
    resume = None
    try:
        if phase == 'user_prerequisite': await asyncio.wait_for(ids_entered.wait(), 1)
        else: await until(lambda:any(f.get('role')=='assistant' for f in old.frames))
        relay.attach(new)
        resume = asyncio.create_task(control['resume'](True))
        if phase == 'socket_write': await asyncio.wait_for(new.entered.wait(), 1)
        await asyncio.sleep(.025)
        assert new.frames == [], f'frames overtook blocked running snapshot: {new.frames}'
    finally:
        if resume: resume.cancel()
        ids_release.set(); new.gate.set(); finish.set(); task.cancel()
        await asyncio.gather(task,*([resume] if resume else []),return_exceptions=True)

class Recording:
    def __init__(self,*a,**kw):pass
    def frame(self,*a,**kw):pass
    def close(self):pass
    async def wait_closed(self, *, wait_for_samples=True):pass

async def test_actual_serve_command_response_must_wait_for_running_snapshot(monkeypatch):
    monkeypatch.setattr(route.diagnostic,'ServerRecording',Recording)
    ws, relay = Socket(), Relay(None)
    driver = asyncio.get_running_loop().create_future()
    command_called = asyncio.Event()
    real_thread = asyncio.to_thread
    def commands(): return [{'name':'help'}]
    async def thread(fn,*args,**kwargs):
        if fn is commands:
            command_called.set()
            return commands()
        return await real_thread(fn,*args,**kwargs)
    monkeypatch.setattr(route.asyncio,'to_thread',thread)
    async def stop_client():pass
    client = SimpleNamespace(settled=False,stop=stop_client,commands=commands)
    session = SimpleNamespace(enable_turn_control=lambda:None,_active_turn_id=None,
                              stream=SimpleNamespace(discard=lambda:None),stop=lambda:None)
    async def resume(transcripts):
        await relay.send_json({'type':'transcript','role':'assistant','text':'prefix','replay':True})
    control={'resume':resume,'active':lambda:True}
    hub=SimpleNamespace(gateway=None,detached={});attachment=SimpleNamespace(conversation_id='review')
    task=asyncio.create_task(route._serve(
        ws,session=session,synth=Synth(),cap=4000,client=client,settings=SimpleNamespace(),
        name='Arya',guidance='',quiet_interval=0,named_device=SimpleNamespace(device_name='review'),
        named_connection=route._NamedConnection(),hub=hub,attachment=attachment,transcripts=True,
        relay=relay,adopted=Detached(relay,client,session,driver,control)))
    try:
        await asyncio.wait_for(ws.entered.wait(),1)
        ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.TEXT,data=json.dumps({'type':'commands'})))
        for _ in range(20): await asyncio.sleep(0)
        assert ws.frames == [], f'ordinary command response overtook snapshot: {ws.frames}'
        ws.gate.set()
        await asyncio.wait_for(command_called.wait(),1)
        await until(lambda: any(f.get('type')=='commands' for f in ws.frames))
        assert ws.frames[0].get('replay') and ws.frames[1]['type']=='commands'
    finally:
        task.cancel()
        await asyncio.wait_for(asyncio.gather(task,return_exceptions=True),1)
        ws.gate.set()
        if not driver.done(): driver.cancel()

@pytest.mark.parametrize('failure',['lookup_error','lookup_cancel','terminal_send_error','terminal_send_cancel'])
async def test_exception_or_cancel_during_terminal_releases_owner_and_queued_resume(monkeypatch,failure):
    frames,control,turns=[],{},[]
    monkeypatch.setattr(Session, '_tail_active', False, raising=False)
    entered,gate=asyncio.Event(),asyncio.Event()
    original=cl._Turn
    class Turn(original):
        def __init__(self,*args,**kwargs):
            super().__init__(*args,**kwargs);turns.append(self)
    monkeypatch.setattr(cl,'_Turn',Turn)
    class Ids(_Ids):
        async def assistant_id(self,*args):
            if failure.startswith('lookup'):
                entered.set();await gate.wait()
                if failure=='lookup_error': raise RuntimeError('fake cursor lookup')
            return 'assistant-1'
    async def run(text,on_delta,**kwargs):
        on_delta('Prepared terminal phase prefix.')
        return 'Prepared terminal phase prefix.',None
    async def send(frame):
        if frame.get('type')=='turn_done' and failure.startswith('terminal_send'):
            entered.set();await gate.wait()
            if failure=='terminal_send_error': raise RuntimeError('fake terminal send')
        frames.append(frame)
    task=asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']),synth=Synth(),cap=4000,loop=asyncio.get_running_loop(),
        send_json=send,send_bytes=lambda d:asyncio.sleep(0),run_turn=run,history=[],
        transcripts=True,message_ids=Ids(),tail_fallback=0,control=control))
    resume=None
    try:
        await asyncio.wait_for(entered.wait(),1)
        assert control['active']()
        resume=asyncio.create_task(control['resume'](True))
        await asyncio.sleep(0)
        if failure.endswith('cancel'):task.cancel()
        else:gate.set()
        await asyncio.wait_for(asyncio.gather(task,return_exceptions=True),1)
        await asyncio.wait_for(asyncio.gather(resume,return_exceptions=True),1)
        assert not control['active']()
        assert not turns[0].transcript_lock.locked()
        assert turns[0].resume_task is None or turns[0].resume_task.done()
        if failure.startswith('lookup'):
            replay=next(f for f in frames if f.get('replay'))
            assert replay['text']=='Prepared terminal phase prefix.'
            assert not any(f.get('message_id')=='assistant-1' for f in frames)
        else:
            assert not any(f.get('replay') for f in frames)
        count=len(frames);gate.set();await asyncio.sleep(0)
        assert len(frames)==count  # completed/abandoned owner cannot emit late replay
        before=len(frames);gate.set();await asyncio.sleep(0)
        assert len(frames)==before
    finally:
        gate.set();task.cancel()
        if resume:resume.cancel()
        await asyncio.gather(task,*([resume] if resume else []),return_exceptions=True)


async def test_fresh_suffix_waits_for_snapshot_then_appends_once(monkeypatch):
    monkeypatch.setattr(cl, 'THINKING_FRAME_INTERVAL', 100)
    old,new,control=Socket(),Socket(),{}
    prefix='Prepared old prefix with enough text. '
    suffix='Fresh suffix generated during the snapshot. '
    emit,emitted,finish=(asyncio.Event() for _ in range(3))
    relay=Relay(old)
    async def run(text,on_delta,**kwargs):
        on_delta(prefix)
        await emit.wait()
        on_delta(suffix)
        emitted.set()
        await finish.wait()
        return prefix+suffix,None
    task=asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']),synth=Synth(),cap=4000,loop=asyncio.get_running_loop(),
        send_json=relay.send_json,send_bytes=relay.send_bytes,run_turn=run,history=[],
        transcripts=True,message_ids=_Ids(),tail_fallback=0,control=control))
    resume=None
    try:
        await until(lambda:any(f.get('role')=='assistant' for f in old.frames))
        relay.attach(new)
        resume=asyncio.create_task(control['resume'](True))
        await asyncio.wait_for(new.entered.wait(),1)
        emit.set();await asyncio.wait_for(emitted.wait(),1)
        await asyncio.sleep(.025)
        assert new.frames==[], f'fresh assistant piece overtook snapshot: {new.frames}'
        new.gate.set();await asyncio.wait_for(resume,1)
        finish.set();await asyncio.wait_for(task,1)
        assert new.frames[0].get('replay') and new.frames[0]['text']==prefix
        live=[f for f in new.frames if f.get('role')=='assistant' and not f.get('replay')]
        assert ''.join(f['text'] for f in live)==suffix
        assert live[-1]['text']=='' and live[-1]['message_id']=='m-2'
        assert new.frames[-1]['type']=='turn_done'
    finally:
        new.gate.set();emit.set();finish.set();task.cancel()
        if resume:resume.cancel()
        await asyncio.gather(task,*([resume] if resume else []),return_exceptions=True)
