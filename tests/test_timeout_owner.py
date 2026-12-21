"""Actual HTTP timeout ownership: force DB completion on either side of snapshot cancellation."""
import asyncio,json
import pytest
from aiohttp import web
from hermes_converse import route
from hermes_converse.catchup import Relay,MessageIds
from hermes_converse.named import DeviceStore
from tests.test_arbitrate_integration import _patch
from tests.test_gateway_route import _connect
from tests.test_route import Harness

@pytest.mark.parametrize('schedule',['owner_first','settlement_first','idle_policy_late'])
async def test_timeout_detaches_before_child_cancel_wakes_terminal(tmp_path,monkeypatch,record_property,schedule):
    fake=_patch(monkeypatch);fake.hang=True
    replay_entered,lookup_entered,lookup_release,cancelled=(asyncio.Event() for _ in range(4))
    never=asyncio.Event();original_send=Relay.send_json;original_id=MessageIds.assistant_id
    async def assistant_id(self,key):
        value=await original_id(self,key)
        if replay_entered.is_set():
            lookup_entered.set();await lookup_release.wait()
        return value
    async def send(self,frame):
        if frame.get('replay') and frame.get('role')=='assistant' and not replay_entered.is_set():
            replay_entered.set()
            try:await never.wait()
            except asyncio.CancelledError:
                # A coincident DB completion can wake the terminal driver before the timeout
                # wrapper handles child cancellation. No production asyncio implementation is patched.
                if schedule in ('settlement_first','idle_policy_late'):lookup_release.set()
                cancelled.set();raise
        await original_send(self,frame)
    monkeypatch.setattr(MessageIds,'assistant_id',assistant_id)
    monkeypatch.setattr(Relay,'send_json',send)
    monkeypatch.setattr(route,'REPLACEMENT_TIMEOUT',.3)
    # Valid idle-tail setting makes completed-vs-owned policy explicit; no new runtime knobs.
    harness=Harness(fake,{'playback_tail_timeout_seconds':0},device_store=DeviceStore(tmp_path/'devices.db'))
    failed_frames=[];after_replay=[];entry_box={}
    original_wait=asyncio.wait
    async def wait(tasks,*args,**kwargs):
        values=list(tasks)
        result=await original_wait(values,*args,**kwargs)
        if schedule=='idle_policy_late' and any(
                getattr(getattr(t,'get_coro',lambda:None)(),'__name__','')=='resume_connection'
                for t in values):
            async with asyncio.timeout(2):
                while entry_box.get('entry') and entry_box['entry'].control['active']():
                    await asyncio.sleep(0)
        return result
    monkeypatch.setattr(asyncio,'wait',wait)
    async with harness as client:
        old=failed=fresh=None
        try:
            old,ready=await _connect(client)
            await old.send_json({'type':'typed','text':'question'})
            while True:
                frame=await old.receive_json(timeout=3)
                if frame.get('role')=='assistant':break
            await old.close()
            async with asyncio.timeout(2):
                while not harness.route.hub.detached:await asyncio.sleep(.001)
            entry=next(iter(harness.route.hub.detached.values()));entry_box['entry']=entry
            failed,_=await _connect(client)
            await asyncio.wait_for(replay_entered.wait(),2)
            fake.hang=False
            await asyncio.wait_for(lookup_entered.wait(),2)
            await asyncio.wait_for(cancelled.wait(),1)
            async with asyncio.timeout(2):
                async for msg in failed:
                    if msg.type==web.WSMsgType.TEXT:failed_frames.append(json.loads(msg.data))
            lookup_release.set()
            async with asyncio.timeout(2):
                while entry.session._turn_active.is_set():await asyncio.sleep(.001)
            assert fake.turns[0]['status']=='completed'
            cursors=[f['message_id'] for f in failed_frames if f.get('role')=='assistant' and f.get('message_id')]
            record_property('schedule',schedule);record_property('driver_cancelled',str(entry.driver.cancelled()))
            record_property('failed_frames',json.dumps(failed_frames))
            monkeypatch.setattr(Relay,'send_json',original_send)
            monkeypatch.setattr(MessageIds,'assistant_id',original_id)
            fresh,again=await _connect(client,after=cursors[-1] if cursors else None)
            assert again['recipient_id']==ready['recipient_id']
            try:
                async with asyncio.timeout(.15):
                    while True:after_replay.append(await fresh.receive_json())
            except TimeoutError:pass
            record_property('fresh_after_replay',json.dumps(after_replay))
            assert not cursors, {'schedule':schedule,'failed_frames':failed_frames,
                                 'driver_cancelled':entry.driver.cancelled(),'fresh_after_replay':after_replay}
            assert any(f.get('role')=='assistant' and f.get('text')=='Hello.' and f.get('message_id') for f in after_replay)
        finally:
            lookup_release.set();never.set();fake.hang=False
            for ws in [old,failed,fresh]:
                if ws is not None:await ws.close()
