import asyncio
import pytest
from hermes_converse import loop as cl
from tests.test_loop import _Ids
from tests.test_transcript_safety import Session, Synth, until

async def test_cancelled_resume_does_not_cancel_shared_user_frame(monkeypatch):
    frames, turns, control = [], [], {}
    release, generated, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    base = cl._Turn
    class Turn(base):
        def __init__(self,*a,**kw): super().__init__(*a,**kw); turns.append(self)
    monkeypatch.setattr(cl,'_Turn',Turn)
    class Ids(_Ids):
        async def user_message(self,*args):
            await release.wait()
            return 'stored-user','question'
    async def run(text,on_delta,**kw):
        on_delta('Prepared reply while storage is pending.')
        generated.set()
        await finish.wait()
        return 'Prepared reply while storage is pending.',None
    async def send(f): frames.append(f)
    task=asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']),synth=Synth(),cap=4000,loop=asyncio.get_running_loop(),
        send_json=send,send_bytes=lambda d:asyncio.sleep(0),run_turn=run,history=[],
        transcripts=True,message_ids=Ids(),tail_fallback=0,control=control))
    resume=None
    try:
        await generated.wait()
        raw=turns[0].user_frame
        resume=asyncio.create_task(control['resume'](True))
        await asyncio.sleep(.02)
        resume.cancel(); await asyncio.gather(resume,return_exceptions=True)
        assert not raw.cancelled()
        release.set()
        await control['resume'](True)
        finish.set(); await asyncio.wait_for(task,2)
        user=next(i for i,f in enumerate(frames) if f.get('role')=='user')
        reply=next(i for i,f in enumerate(frames) if f.get('role')=='assistant')
        assert frames[user]['message_id']=='stored-user' and user<reply
        assert frames[-1]['type']=='turn_done'
    finally:
        release.set();finish.set();task.cancel()
        if resume:resume.cancel()
        await asyncio.gather(task,*([resume] if resume else []),return_exceptions=True)

async def test_driver_abandonment_joins_raw_user_frame(monkeypatch):
    frames, turns, control=[],[],{}
    entered, blocked=asyncio.Event(),asyncio.Event()
    base=cl._Turn
    class Turn(base):
        def __init__(self,*a,**kw):super().__init__(*a,**kw);turns.append(self)
    monkeypatch.setattr(cl,'_Turn',Turn)
    class Ids(_Ids):
        async def user_message(self,*args):
            entered.set();await blocked.wait();return 'stored-user','question'
    async def run(text,on_delta,**kw):
        on_delta('Prepared reply before cancellation.');await blocked.wait();return 'reply',None
    async def send(f):frames.append(f)
    task=asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']),synth=Synth(),cap=4000,loop=asyncio.get_running_loop(),
        send_json=send,send_bytes=lambda d:asyncio.sleep(0),run_turn=run,history=[],
        transcripts=True,message_ids=Ids(),tail_fallback=0,control=control))
    resume=None
    try:
        await entered.wait();raw=turns[0].user_frame
        resume=asyncio.create_task(control['resume'](True));await asyncio.sleep(.02)
        task.cancel();await asyncio.wait_for(asyncio.gather(task,return_exceptions=True),2)
        assert raw.done() and raw.cancelled()
        count=len(frames);blocked.set();await asyncio.sleep(.01)
        assert len(frames)==count
    finally:
        blocked.set();task.cancel()
        if resume:resume.cancel()
        await asyncio.gather(task,*([resume] if resume else []),return_exceptions=True)

@pytest.mark.parametrize('phase',['working','finishing'])
async def test_driver_cancel_joins_stalled_snapshot_operation(monkeypatch,phase):
    frames,control,turns=[],{},[]
    entered,blocked,finish,cancelled=(asyncio.Event() for _ in range(4))
    base=cl._Turn
    class Turn(base):
        def __init__(self,*a,**kw):super().__init__(*a,**kw);turns.append(self)
    monkeypatch.setattr(cl,'_Turn',Turn)
    async def run(text,on_delta,**kw):
        on_delta('Prepared reply long enough to display.');await finish.wait();return 'reply',None
    async def send(f):
        if f.get('replay'):
            entered.set()
            try:await blocked.wait()
            except asyncio.CancelledError:cancelled.set();raise
        frames.append(f)
    task=asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']),synth=Synth(),cap=4000,loop=asyncio.get_running_loop(),
        send_json=send,send_bytes=lambda d:asyncio.sleep(0),run_turn=run,history=[],
        transcripts=True,message_ids=_Ids(),tail_fallback=0,control=control))
    resume=None
    try:
        await until(lambda:any(f.get('role')=='assistant' for f in frames))
        resume=asyncio.create_task(control['resume'](True));await entered.wait()
        if phase=='finishing':
            finish.set()
            await until(lambda:turns[0].settled.is_set())
            await asyncio.sleep(.02)  # driver has reached terminal lock admission
        task.cancel()
        await asyncio.wait_for(asyncio.gather(task,return_exceptions=True),.5)
        assert cancelled.is_set()
        assert not turns[0].transcript_lock.locked()
        assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and
                    getattr(t.get_coro(),'__name__','') in ('_prepare_reply','_produce_speech','_snapshot')]
        count=len(frames);blocked.set();await asyncio.sleep(.01);assert len(frames)==count
    finally:
        blocked.set();finish.set();task.cancel()
        if resume:resume.cancel()
        await asyncio.gather(task,*([resume] if resume else []),return_exceptions=True)

async def test_detached_over_cap_does_not_consume_fresh_attached_speech():
    frames,spoken,control=[],[],{}
    generated,release=asyncio.Event(),asyncio.Event()
    attached=False
    prefix='Detached sentence long enough to exceed the entire speech cap. '*8
    suffix='Fresh suffix after reconnect must be spoken.'
    class Recording(Synth):
        def synth(self,text):spoken.append(text);yield bytes(960)
    async def run(text,on_delta,**kw):
        on_delta('<reasoning mode="private">hidden</reasoning>'+prefix)
        generated.set();await release.wait();on_delta(suffix);return prefix+suffix,None
    async def send(f):frames.append(f)
    task=asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']),synth=Recording(),cap=4000,max_tts_chars=60,
        loop=asyncio.get_running_loop(),send_json=send,send_bytes=lambda d:asyncio.sleep(0),
        run_turn=run,history=[],transcripts=True,message_ids=_Ids(),tail_fallback=0,
        present=lambda:attached,control=control))
    try:
        await generated.wait();await asyncio.sleep(.03)
        attached=True;await control['resume'](True)
        snapshot=next(f for f in frames if f.get('replay'))
        assert snapshot['text']==prefix
        release.set();await asyncio.wait_for(task,2)
        assert spoken==[suffix]
        assert ''.join(f.get('text','') for f in frames[frames.index(snapshot)+1:] if f.get('role')=='assistant')==suffix
        assert all('hidden' not in f.get('text','') for f in frames)
    finally:
        release.set();task.cancel();await asyncio.gather(task,return_exceptions=True)

async def test_attached_speech_still_obeys_existing_sentence_cap():
    spoken=[]
    first='The first sentence already fills the whole character budget. '
    second='This second sentence must not be synthesized.'
    class Recording(Synth):
        def synth(self,text):spoken.append(text);yield bytes(960)
    async def run(text,on_delta,**kw):on_delta(first+second);return first+second,None
    await cl.drive_converse_turns(session=Session(['question']),synth=Recording(),cap=4000,
        max_tts_chars=40,loop=asyncio.get_running_loop(),send_json=lambda f:asyncio.sleep(0),
        send_bytes=lambda d:asyncio.sleep(0),run_turn=run,history=[],tail_fallback=0)
    assert spoken==[first.strip()]

async def test_finishing_turn_remains_owned_during_cursor_lookup():
    frames,control=[],{}
    entered,release=asyncio.Event(),asyncio.Event()
    session=Session(['question']);session._tail_active=False
    class Ids(_Ids):
        async def assistant_id(self,*args):
            entered.set();await release.wait();return 'stored-assistant'
    async def run(text,on_delta,**kw):
        on_delta('Prepared prefix before terminal bookkeeping.');return 'Prepared prefix before terminal bookkeeping.',None
    async def send(frame):frames.append(frame)
    task=asyncio.create_task(cl.drive_converse_turns(session=session,synth=Synth(),cap=4000,
        loop=asyncio.get_running_loop(),send_json=send,send_bytes=lambda d:asyncio.sleep(0),
        run_turn=run,history=[],transcripts=True,message_ids=Ids(),tail_fallback=0,control=control))
    resume=None
    try:
        await asyncio.wait_for(entered.wait(),2)
        assert control['active'](), 'settled agent does not mean its terminal bookkeeping is finished'
        resume=asyncio.create_task(control['resume'](True));await asyncio.sleep(0)
        release.set();await asyncio.wait_for(task,2);await asyncio.wait_for(resume,2)
        closing=next(f for f in frames if f.get('message_id')=='stored-assistant')
        assert closing['text']=='' and frames[-1]['type']=='turn_done'
        replay=next(f for f in frames if f.get('replay'))
        assert replay['text']=='Prepared prefix before terminal bookkeeping.'
        assert frames.index(replay)<frames.index(closing)<len(frames)-1
        assert session.turns_ended==1
    finally:
        release.set();task.cancel()
        if resume:resume.cancel()
        await asyncio.gather(task,*([resume] if resume else []),return_exceptions=True)
