"""Latched timeout retention must not bypass later explicit-stop/driver-done cleanup."""
import asyncio,json
from types import SimpleNamespace
import pytest
from aiohttp import web
from hermes_converse import route
from hermes_converse.catchup import Relay,Detached
from tests.test_snapshot_order import Socket,Recording,Synth

@pytest.mark.parametrize('reason',['stop','driver_done'])
async def test_latched_timeout_retention_still_stops_unfinished_client_on_terminal_owner_exit(monkeypatch,reason):
    monkeypatch.setattr(route.diagnostic,'ServerRecording',Recording)
    monkeypatch.setattr(route,'REPLACEMENT_TIMEOUT',.01)
    ws=Socket();ws.gate.set();relay=Relay(None)
    abort_requested,ack_release=asyncio.Event(),asyncio.Event()
    never=asyncio.Event();stops=[]
    async def resume(transcripts):
        try:await never.wait()
        except asyncio.CancelledError:
            abort_requested.set();await ack_release.wait();raise
    async def stop_client():stops.append('client')
    client=SimpleNamespace(settled=False,stop=stop_client)
    session=SimpleNamespace(enable_turn_control=lambda:None,_active_turn_id='turn',
        stream=SimpleNamespace(discard=lambda:None),stop=lambda:stops.append('session'))
    driver=asyncio.get_running_loop().create_future()
    control={'resume':resume,'active':lambda:True}
    hub=SimpleNamespace(gateway=None,detached={})
    handler=asyncio.create_task(route._serve(ws,session=session,synth=Synth(),cap=4000,client=client,
        settings=SimpleNamespace(),name='Arya',guidance='',quiet_interval=0,
        named_device=SimpleNamespace(device_name='override'),named_connection=route._NamedConnection(),
        hub=hub,attachment=SimpleNamespace(conversation_id='override'),transcripts=True,relay=relay,
        adopted=Detached(relay,client,session,driver,control)))
    try:
        await asyncio.wait_for(abort_requested.wait(),1)
        if reason=='stop':
            ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.TEXT,data=json.dumps({'stop':True})))
        else:driver.set_result(None)
        await asyncio.wait_for(handler,1)
        assert 'client' in stops, {'reason':reason,'stops':stops,'driver_done':driver.done(),
                                  'retained':bool(hub.detached),'detached':control.get('detached')}
    finally:
        ack_release.set();never.set();handler.cancel()
        if not driver.done():driver.cancel()
        await asyncio.gather(handler,driver,return_exceptions=True)
