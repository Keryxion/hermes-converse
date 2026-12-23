"""Two-base preservation: explicit approval listen plus reliability terminal cancellation guards."""
import asyncio
import numpy as np
import pytest
from hermes_converse import loop as cl
from tests.test_loop import _FakeConverseSession,_run_driver,_turn_done_frame,_Ids

@pytest.mark.parametrize('believes_listening',[False,True])
@pytest.mark.parametrize('mode',['question','cancelled','unheard','ordinary','tts_failure'])
def test_explicit_question_listen_and_ending_guards(believes_listening,mode):
    class Session(_FakeConverseSession):
        def exchange_listening(self):return believes_listening
        def begin_turn(self,turn_id=None,*,tts_stop=None,on_interrupt=None):
            super().begin_turn(turn_id)
            if mode=='cancelled':tts_stop.set()
    item=('question' if mode=='ordinary' else cl.ConversationOutput(
        'Okay?','approval',next_action='listen',unheard=mode=='unheard'))
    kwargs={}
    if mode=='tts_failure':
        class Broken:
            sample_rate=24000
            def synth(self,text):raise RuntimeError('synthetic synthesis failure')
        kwargs['synth']=Broken()
    frames=_run_driver(Session([item]),[],['Ordinary reply.'] if mode=='ordinary' else [],**kwargs)
    ending=_turn_done_frame(frames)
    if mode=='question':assert ending.get('next_action')=='listen',ending
    else:assert 'next_action' not in ending,ending

@pytest.mark.parametrize('believes_listening',[False,True])
async def test_effective_cancel_during_question_output_id_lookup_omits_listen_and_cursor(believes_listening):
    session=cl.ConverseSession(np,vad_model='energy',transcribe=lambda path:'')
    session.record_next_action('listen' if believes_listening else 'standby')
    session.transcripts.put(cl.ConversationOutput('Okay?','approval',next_action='listen'))
    session.transcripts.put(None)
    entered,release=asyncio.Event(),asyncio.Event();frames=[];control={}
    class Ids(_Ids):
        async def output_id(self,text):entered.set();await release.wait();return 'approval-message'
    class Synth:
        sample_rate=24000
        def synth(self,text):yield bytes(960)
    async def send(frame):frames.append(frame)
    async def unused(*a,**kw):raise AssertionError('prepared question unexpectedly ran agent')
    task=asyncio.create_task(cl.drive_converse_turns(session=session,synth=Synth(),cap=4000,
        loop=asyncio.get_running_loop(),send_json=send,send_bytes=lambda data:asyncio.sleep(0),
        run_turn=unused,history=[],transcripts=True,message_ids=Ids(),tail_fallback=0,control=control))
    try:
        await asyncio.wait_for(entered.wait(),2)
        turn=next(f['turn_id'] for f in frames if f.get('type')=='thinking')
        assert session.cancel(turn)
        release.set();await asyncio.wait_for(task,2)
        assert any(f.get('type')=='interrupted' for f in frames),frames
        assert not any(f.get('message_id')=='approval-message' for f in frames),frames
        ending=next(f for f in reversed(frames) if f.get('type')=='turn_done')
        assert 'next_action' not in ending,ending
    finally:
        release.set();task.cancel();await asyncio.gather(task,return_exceptions=True)
