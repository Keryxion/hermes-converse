"""Review precondition: playback-tail-only resume has no thinking completion token."""
import asyncio
from hermes_converse import loop as cl
from tests.test_transcript_safety import Session, Synth
from tests.test_loop import _Ids

async def test_live_tail_only_resume_returns_without_thinking():
    entered, release = asyncio.Event(), asyncio.Event()
    frames, control = [], {}
    class TailSession(Session):
        _tail_active = False
        def begin_playback_tail(self, turn_id, fallback_seconds):
            super().begin_playback_tail(turn_id, fallback_seconds)
            self._tail_active = True
        async def wait_for_playback_tail(self):
            entered.set()
            await release.wait()
            self._tail_active = False
    async def send(frame): frames.append(frame)
    async def run(text, on_delta, **kwargs):
        on_delta('Completed reply with queued playback tail.')
        return 'Completed reply with queued playback tail.', None
    task = asyncio.create_task(cl.drive_converse_turns(
        session=TailSession(['question']), synth=Synth(), cap=4000,
        loop=asyncio.get_running_loop(), send_json=send,
        send_bytes=lambda data: asyncio.sleep(0), run_turn=run, history=[],
        transcripts=True, message_ids=_Ids(), tail_fallback=1, control=control))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert not task.done() and control['active']()
        assert frames[-1]['type'] == 'turn_done'
        before = len(frames)
        await asyncio.wait_for(control['resume'](True), 1)
        assert frames[before:] == []
        assert control['active']()
    finally:
        release.set()
        await asyncio.wait_for(task, 1)

async def test_already_runnable_progress_observes_synchronous_resume_admission(monkeypatch):
    from hermes_converse.catchup import Relay
    from tests.test_snapshot_order import Socket,until
    old,new=Socket(),Socket()
    control={};finish=asyncio.Event()
    arm,ready,wake=asyncio.Event(),asyncio.Event(),asyncio.Event()
    real_sleep=asyncio.sleep
    async def sleep(seconds):
        task=asyncio.current_task()
        if (task and getattr(task.get_coro(),'__name__','')=='_report_thinking'
                and arm.is_set() and not ready.is_set()):
            ready.set();await wake.wait()
            return  # resume directly into the progress send, with no further timer yield
        await real_sleep(seconds)
    monkeypatch.setattr(cl.asyncio,'sleep',sleep)
    monkeypatch.setattr(cl,'THINKING_FRAME_INTERVAL',.001)
    monkeypatch.setattr(cl,'STATE_POLL_SECONDS',.001)
    relay=Relay(old)
    async def run(text,on_delta,**kw):
        on_delta('Prefix prepared before a new attachment.');await finish.wait()
        return 'Prefix prepared before a new attachment.',None
    driver=asyncio.create_task(cl.drive_converse_turns(session=Session(['question']),synth=Synth(),
        cap=4000,loop=asyncio.get_running_loop(),send_json=relay.send_json,send_bytes=relay.send_bytes,
        run_turn=run,history=[],transcripts=True,message_ids=_Ids(),tail_fallback=0,control=control))
    waiter=resume=None
    try:
        await until(lambda:any(f.get('role')=='assistant' for f in old.frames))
        arm.set();await asyncio.wait_for(ready.wait(),1)
        wake.set()  # progress is already runnable ahead of the snapshot task
        relay.attach(new)
        waiter=control['resume'](True)
        assert control.get('resume_task') is not None  # registered before the caller first yields
        resume=asyncio.create_task(waiter)
        await asyncio.wait_for(new.entered.wait(),1)
        await real_sleep(.01)
        assert not new.frames
        new.gate.set();await resume
        assert new.frames[0].get('replay')
    finally:
        wake.set();new.gate.set();finish.set();driver.cancel()
        if resume:resume.cancel()
        elif waiter:waiter.close()
        await asyncio.gather(driver,*([resume] if resume else []),return_exceptions=True)

async def test_route_joins_installed_operation_if_timeout_waiter_never_starts(monkeypatch):
    from types import SimpleNamespace
    from hermes_converse import route
    from hermes_converse.catchup import Relay,Detached
    from tests.test_snapshot_order import Socket,Recording,until
    monkeypatch.setattr(route.diagnostic,'ServerRecording',Recording)
    old,new=Socket(),Socket();relay=Relay(old);control={};finish=asyncio.Event()
    session=Session(['question'])
    session.stream=SimpleNamespace(discard=lambda:None)
    async def run(text,on_delta,**kw):
        on_delta('Owned prefix before replacement.');await finish.wait();return 'reply',None
    driver=asyncio.create_task(cl.drive_converse_turns(session=session,synth=Synth(),cap=4000,
        loop=asyncio.get_running_loop(),send_json=relay.send_json,send_bytes=relay.send_bytes,
        run_turn=run,history=[],transcripts=True,message_ids=_Ids(),tail_fallback=0,control=control))
    await until(lambda:any(f.get('role')=='assistant' for f in old.frames))
    session._active_turn_id=next(f['turn_id'] for f in old.frames if f.get('role')=='assistant')
    session.stop=lambda:setattr(session,'stopped',True)  # route owns shutdown, not this helper's stop Event
    async def stop_client():pass
    client=SimpleNamespace(settled=False,stop=stop_client)
    real_create=asyncio.create_task;installed=[]
    def create(coro,*a,**kw):
        task=real_create(coro,*a,**kw)
        if getattr(coro,'__name__','')=='resume_connection':
            installed.append(control.get('resume_task'))
            task.cancel()  # its finally has never executed
            asyncio.current_task().cancel()  # explicit request owner cleanup must join admission
        return task
    monkeypatch.setattr(route.asyncio,'create_task',create)
    hub=SimpleNamespace(gateway=None,detached={});named=route._NamedConnection()
    handler=real_create(route._serve(new,session=session,synth=Synth(),cap=4000,client=client,
        settings=SimpleNamespace(),name='Arya',guidance='',quiet_interval=0,
        named_device=SimpleNamespace(device_name='admission'),named_connection=named,hub=hub,
        attachment=SimpleNamespace(conversation_id='admission'),transcripts=True,relay=relay,
        adopted=Detached(relay,client,session,driver,control)))
    try:
        await asyncio.wait_for(asyncio.gather(handler,return_exceptions=True),1)
        assert installed and installed[0] is not None and installed[0].done()
        assert installed[0].cancelled()
        assert not driver.cancelled()  # the retained driver is not the request owner
        count=len(new.frames);new.gate.set();await asyncio.sleep(0)
        assert len(new.frames)==count
    finally:
        new.gate.set();finish.set();driver.cancel();handler.cancel()
        await asyncio.gather(driver,handler,return_exceptions=True)
