"""Actual session/VAD/capture + actual route: priority cancel cannot resurrect earlier queued PCM."""
import asyncio,json
from types import SimpleNamespace
import numpy as np
import pytest
from aiohttp import web
from hermes_converse import loop as cl,route
from hermes_converse.catchup import Relay,Detached
from tests.test_snapshot_order import Socket,Recording,Synth,until
from tests.support.converse_audio import calibration,speech_like,silence

async def setup(monkeypatch):
    monkeypatch.setattr(Recording,'audio',lambda *a,**kw:None,raising=False)
    monkeypatch.setattr(route.diagnostic,'ServerRecording',Recording)
    calls=[];diagnostics=[];fed=[]
    def transcribe(path):calls.append(path);return 'accepted microphone request'
    session=cl.ConverseSession(np,vad_model='energy',transcribe=transcribe)
    # Same existing small endpoint tuning used by the production session unit fixtures.
    session._endpoint_blocks=2;session._max_silence_blocks=8
    session._record_diagnostic=lambda frame:diagnostics.append(frame)
    original_feed=session.feed_audio
    def feed(pcm,record):fed.append(pcm);return original_feed(pcm,record)
    session.feed_audio=feed
    session.start()
    ws=Socket();ws.gate.set();relay=Relay(None);driver=asyncio.get_running_loop().create_future()
    command_entered,command_release,cancel_seen=(asyncio.Event() for _ in range(3))
    original_send=ws.send_json
    async def send(frame):
        if frame.get('type')=='commands':command_entered.set();await command_release.wait()
        await original_send(frame)
    ws.send_json=send
    original_cancel=session.cancel
    def cancel(target=None):
        result=original_cancel(target);cancel_seen.set();return result
    session.cancel=cancel
    async def noop(*a,**kw):pass
    client=SimpleNamespace(settled=False,stop=noop,commands=lambda:[])
    hub=SimpleNamespace(gateway=None,detached={});named=route._NamedConnection()
    handler=asyncio.create_task(route._serve(ws,session=session,synth=Synth(),cap=4000,client=client,
        settings=SimpleNamespace(),name='Arya',guidance='',quiet_interval=0,
        named_device=SimpleNamespace(device_name='cancel-probe'),named_connection=named,
        hub=hub,attachment=SimpleNamespace(conversation_id='cancel-probe'),transcripts=True,
        relay=relay,adopted=Detached(relay,client,session,driver,{'resume':noop,'active':lambda:False})))
    await asyncio.wait_for(ws.started.wait(),1)
    return SimpleNamespace(session=session,ws=ws,driver=driver,handler=handler,calls=calls,fed=fed,
        diagnostics=diagnostics,command_entered=command_entered,command_release=command_release,cancel_seen=cancel_seen)

def text(env,frame):env.ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.TEXT,data=json.dumps(frame)))
def pcm(env,data):env.ws.inbox.put_nowait(SimpleNamespace(type=web.WSMsgType.BINARY,data=data))
async def wait(predicate,timeout=2):
    async with asyncio.timeout(timeout):
        while not predicate():await asyncio.sleep(.001)
async def cleanup(env):
    env.command_release.set();env.handler.cancel()
    await asyncio.gather(env.handler,return_exceptions=True)
    env.session.stop();env.session._worker.cancel()
    if not env.driver.done():env.driver.cancel()
    await asyncio.gather(env.session._worker,env.driver,return_exceptions=True)

def audio(seed,quiet=True):
    parts=[speech_like(5000,seconds=.6,seed=seed)]
    if quiet:parts.append(silence(.6))
    return np.concatenate(parts).astype('<i2').tobytes()

@pytest.mark.parametrize('target',[None,'stale-other-turn'])
async def test_queued_pre_cancel_pcm_is_abandoned_but_later_pcm_valid(monkeypatch,target):
    env=await setup(monkeypatch)
    initial=np.concatenate([calibration(),speech_like(5000,seconds=.6,seed=1)]).astype('<i2').tobytes()
    before=audio(2);later=audio(3)
    try:
        pcm(env,initial)
        await wait(lambda:env.session._capturing)
        text(env,{'type':'commands'});await asyncio.wait_for(env.command_entered.wait(),1)
        pcm(env,before)
        text(env,{'type':'cancel',**({'turn_id':target} if target else {})})
        # Let priority cancel run and finish abandoning active capture before blocked write resumes.
        # On the original inline pump cancel is unread until release; retain that baseline ordering.
        await asyncio.sleep(.03)
        priority=env.cancel_seen.is_set()
        if priority and target is None:
            await wait(lambda:any(f.get('type')=='capture_finished' and f.get('outcome')=='abandoned' for f in env.diagnostics))
        env.command_release.set()
        await asyncio.wait_for(env.cancel_seen.wait(),1)
        await wait(lambda:any(f.get('type')=='commands' for f in env.ws.frames))
        # Include real audio-thread/capture completion, not only route feed bookkeeping.
        await asyncio.sleep(.15)
        before_calls=len(env.calls)
        if before_calls:env.session.release_capture()  # fake driver acknowledges any already accepted request
        pcm(env,later)
        await wait(lambda:len(env.calls)==before_calls+1)  # genuine later input remains usable
        assert before_calls==(0 if target is None else 1), {
            'stt_calls_before_later':before_calls,'stt_calls_including_later':len(env.calls),
            'priority':priority,'diagnostics':env.diagnostics}
    finally:await cleanup(env)

async def test_post_cancel_pcm_queued_before_unblock_remains_valid(monkeypatch):
    env=await setup(monkeypatch)
    try:
        initial=np.concatenate([calibration(),speech_like(5000,seconds=.6,seed=1)]).astype('<i2').tobytes()
        pcm(env,initial);await wait(lambda:env.session._capturing)
        text(env,{'type':'commands'});await asyncio.wait_for(env.command_entered.wait(),1)
        pcm(env,audio(2));text(env,{'type':'cancel'})
        await asyncio.wait_for(env.cancel_seen.wait(),1)
        await wait(lambda:any(f.get('type')=='capture_finished' and f.get('outcome')=='abandoned' for f in env.diagnostics))
        pcm(env,audio(3))  # later input is itself queued behind the same write, after cancel admission
        env.command_release.set()
        await wait(lambda:len(env.calls)>=1)
        await asyncio.sleep(.15)
        assert len(env.calls)==1, {'stt_calls':len(env.calls),'diagnostics':env.diagnostics}
    finally:await cleanup(env)
