import asyncio
import pytest
from hermes_converse.catchup import Relay
from hermes_converse.named import DeviceStore
from tests.test_arbitrate_integration import _patch
from tests.test_gateway_route import _connect
from tests.test_route import Harness,_collect_turn

@pytest.mark.parametrize('action',['cancel','replace','disconnect','write_timeout','committed_timeout'])
async def test_stalled_reconnect_is_owned_while_input_and_fence_progress(tmp_path,monkeypatch,action):
    from hermes_converse import route as route_module
    fake=_patch(monkeypatch);fake.hang=True
    entered,cancelled=asyncio.Event(),asyncio.Event()
    abort_requested,ack_release=asyncio.Event(),asyncio.Event()
    never=asyncio.Event()
    original=Relay.send_json
    async def send(self,frame):
        if frame.get('replay') and frame.get('role')=='assistant' and not entered.is_set():
            if action=='committed_timeout':
                await original(self,frame)  # bytes are already queued; cancellation cannot retract them
            entered.set()
            try:await never.wait()
            except asyncio.CancelledError:
                abort_requested.set()
                if action in ('write_timeout','committed_timeout'):
                    await ack_release.wait()  # asynchronous write cleanup still owns its snapshot
                cancelled.set();raise
        await original(self,frame)
    monkeypatch.setattr(Relay,'send_json',send)
    # Exercise the production reconnect owner budget, not a timeout around the test's send.
    if action in ('write_timeout','committed_timeout'):monkeypatch.setattr(route_module,'REPLACEMENT_TIMEOUT',.1)
    harness=Harness(fake,device_store=DeviceStore(tmp_path/'devices.db'))
    async with harness as client:
        try:
            ws,first_ready=await _connect(client)
            await ws.send_json({'type':'typed','text':'question'})
            live=[]
            while not any(f.get('role')=='assistant' for f in live):
                live.append(await ws.receive_json(timeout=3))
            await ws.close()
            async with asyncio.timeout(2):
                while not harness.route.hub.detached:await asyncio.sleep(.001)
            entry=next(iter(harness.route.hub.detached.values()))
            replacement,_=await _connect(client)
            await asyncio.wait_for(entered.wait(),2)
            if action=='cancel':
                await replacement.send_json({'type':'cancel'})
                await asyncio.wait_for(cancelled.wait(),.5)
                frames,_=await _collect_turn(replacement)
                assert frames[-1]['type']=='turn_done'
                assert any(f['type']=='interrupted' for f in frames)
                assert not any(f.get('replay') and f.get('role')=='assistant' for f in frames)
                assert not entry.driver.done()  # route remains usable; driver awaits another request
                fake.hang=False
                await replacement.send_json({'type':'typed','text':'another question'})
                frames,_=await _collect_turn(replacement)
                assert frames[-1]['type']=='turn_done'
            elif action=='replace':
                # A third attachment must fence/cancel the stalled second owner, not receive busy.
                monkeypatch.setattr(Relay,'send_json',original)
                third,ready=await _connect(client)
                assert ready['type']=='ready'
                await asyncio.wait_for(cancelled.wait(),.5)
                assert not fake.stopped
                fake.hang=False
                frames,_=await _collect_turn(third)
                assert ready['recipient_id']==first_ready['recipient_id']
                snapshot=next(f for f in frames if f.get('role')=='assistant' and f.get('replay'))
                closing=next(f for f in frames if f.get('role')=='assistant' and not f.get('replay') and f.get('message_id'))
                assert snapshot['text']=='Hello.' and closing['text']==''
                assert closing['turn_id']==snapshot['turn_id']
                assert frames[-1]['type']=='turn_done'
                await third.close()
            elif action=='disconnect':
                await replacement.close()
                await asyncio.wait_for(cancelled.wait(),.5)
                assert not fake.stopped
                fake.hang=False
                async with asyncio.timeout(2):
                    while entry.session._turn_active.is_set():
                        await asyncio.sleep(.001)
                assert fake.turns[0]['status']=='completed'
                assert not entry.driver.cancelled()
            else:
                fake.hang=False  # complete the run before acknowledging the owned write abort
                async with asyncio.timeout(.5):
                    while fake.turns[0]['status']!='completed':
                        await asyncio.sleep(.001)
                await asyncio.wait_for(abort_requested.wait(),.5)
                operation=entry.control.get('resume_task')
                assert operation is not None and not operation.done()
                assert entry.control['active']()
                assert not cancelled.is_set()  # requested, but cleanup has not acknowledged it
                ack_release.set()
                await asyncio.wait_for(cancelled.wait(),.5)
                async with asyncio.timeout(2):
                    while entry.session._turn_active.is_set():
                        await asyncio.sleep(.001)
                assert fake.turns[0]['status']=='completed'
                assert not entry.driver.cancelled()
                old_frames,_=await _collect_turn(replacement)
                assert not any(f.get('role')=='assistant' and f.get('text')=='' and f.get('message_id') for f in old_frames)
                old_text=[f['text'] for f in old_frames if f.get('role')=='assistant']
                assert old_text==(['Hello.'] if action=='committed_timeout' else [])
                monkeypatch.setattr(Relay,'send_json',original)
                fresh,ready=await _connect(client)
                assert ready['recipient_id']==first_ready['recipient_id']
                replay=[]
                while not any(f.get('role')=='assistant' for f in replay):
                    replay.append(await fresh.receive_json(timeout=3))
                assistant=next(f for f in replay if f.get('role')=='assistant')
                assert assistant['replay'] and assistant['text']=='Hello.' and assistant['message_id']
                assert any(f.get('role')=='user' and f.get('message_id') for f in replay[:replay.index(assistant)])
                await fresh.close()
            never.set()
            await replacement.close()
        finally:
            ack_release.set()
            never.set()
            fake.hang=False

async def test_cancel_and_join_captured_relay_send_prevents_late_frame():
    entered,cancelled,gate=asyncio.Event(),asyncio.Event(),asyncio.Event()
    frames=[]
    class Socket:
        async def send_json(self,frame):
            entered.set()
            try:await gate.wait()
            except asyncio.CancelledError:cancelled.set();raise
            frames.append(frame)
    relay=Relay(Socket())
    operation=asyncio.create_task(relay.send_json({'type':'transcript','replay':True}))
    await entered.wait()
    relay.ws=None  # detachment alone cannot retract this captured old-socket send
    assert not operation.done()
    operation.cancel();await asyncio.gather(operation,return_exceptions=True)
    assert cancelled.is_set()
    gate.set();await asyncio.sleep(0)
    assert not frames

@pytest.mark.parametrize('signal',['driver_done','child_cancel','handler_cancel'])
async def test_actual_serve_classifies_resume_operation_ownership(monkeypatch,signal):
    from types import SimpleNamespace
    from hermes_converse import route
    from hermes_converse.catchup import Detached
    class Recording:
        def __init__(self,*a,**kw):pass
        def frame(self,*a,**kw):pass
        def close(self):pass
        async def wait_closed(self, *, wait_for_samples=True):pass
    monkeypatch.setattr(route.diagnostic,'ServerRecording',Recording)
    class Socket:
        closed=False
        close_code=None
        def __init__(self):self.inbox=asyncio.Queue();self.pump_started=asyncio.Event()
        async def send_json(self,frame):pass
        async def send_bytes(self,data):pass
        async def close(self,**kw):self.closed=True;self.inbox.put_nowait(None)
        def get(self,k,default=None):return default
        def __aiter__(self):self.pump_started.set();return self
        async def __anext__(self):
            item=await self.inbox.get()
            if item is None:raise StopAsyncIteration
            return item
    entered,release,cancelled=asyncio.Event(),asyncio.Event(),asyncio.Event()
    ws=Socket();driver=asyncio.get_running_loop().create_future()
    stopped=[]
    session=SimpleNamespace(enable_turn_control=lambda:None,_active_turn_id=None,
        stream=SimpleNamespace(discard=lambda:None),stop=lambda:stopped.append(True))
    async def stop_client():pass
    client=SimpleNamespace(settled=True,stop=stop_client)
    operations=[]
    async def resume(transcripts):
        operations.append(asyncio.current_task());entered.set()
        try:await release.wait()
        except asyncio.CancelledError:cancelled.set();raise
    control={'resume':resume,'active':lambda:False}
    relay=Relay(None);attachment=SimpleNamespace(conversation_id='conversation')
    hub=SimpleNamespace(gateway=None,detached={});named=route._NamedConnection()
    adopted=Detached(relay,client,session,driver,control)
    task=asyncio.create_task(route._serve(ws,session=session,synth=SimpleNamespace(sample_rate=24000),
        cap=4000,client=client,settings=SimpleNamespace(),name='Arya',guidance='',quiet_interval=0,
        named_device=SimpleNamespace(device_name='probe'),named_connection=named,hub=hub,
        attachment=attachment,transcripts=True,relay=relay,adopted=adopted))
    try:
        await asyncio.wait_for(entered.wait(),1);await asyncio.wait_for(ws.pump_started.wait(),.5)
        if signal=='child_cancel':
            operations[0].cancel();await cancelled.wait();await asyncio.sleep(.02)
            assert task.cancelling()==0 and not task.done()
            assert not driver.cancelled() and not ws.closed
            driver.set_result(None)
        elif signal=='driver_done':driver.set_result(None)
        else:task.cancel()
        await asyncio.wait_for(asyncio.gather(task,return_exceptions=True),.5)
        assert cancelled.is_set() and ws.closed
        assert driver.cancelled() if signal=='handler_cancel' else not driver.cancelled()
    finally:
        release.set();task.cancel()
        if not driver.done():driver.cancel()
        await asyncio.gather(task,return_exceptions=True)
