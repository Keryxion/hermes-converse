"""A valid transient speech cap can leave serial stage shown empty before admitted replay."""
import asyncio,json
from hermes_converse import loop as cl
from hermes_converse.catchup import Relay
from tests.test_loop import _Ids
from tests.test_snapshot_order import Socket,until
from tests.test_transcript_safety import Session,Synth

async def test_first_visible_replay_after_serial_aside_cap_still_closes_assistant_id(monkeypatch,record_property):
    old,new=Socket(),Socket();new.gate.set();relay=Relay(old)
    finish=asyncio.Event();control={};turns=[];calls=[];resumes=[];admission=[]
    original_turn=cl._Turn;original_gather=asyncio.gather
    class Turn(original_turn):
        def __init__(self,*a,**kw):super().__init__(*a,**kw);turns.append(self)
    monkeypatch.setattr(cl,'_Turn',Turn)
    class Ids(_Ids):
        async def assistant_id(self,key):calls.append(key);return 'assistant-1'
    async def run(text,on_delta,**kw):
        on_delta(cl.Aside('A transient approval question that consumes the speech budget.'))
        await finish.wait()
        on_delta('Visible final assistant reply.')
        return 'Visible final assistant reply.',None
    def gather(*tasks,**kwargs):
        future=original_gather(*tasks,**kwargs)
        names={getattr(getattr(t,'get_coro',lambda:None)(),'__name__','') for t in tasks}
        if {'_report_thinking','_produce_speech'}<=names and not admission:
            # Route.resume admission is runnable ahead of driver wake; snapshot runs later.
            def attach(completed):
                admission.append({'shown_before':list(turns[0].shown),'producer_done':all(t.done() for t in tasks)})
                relay.attach(new)
                resumes.append(asyncio.create_task(control['resume'](True)))
            future.add_done_callback(attach)
        return future
    monkeypatch.setattr(cl.asyncio,'gather',gather)
    driver=asyncio.create_task(cl.drive_converse_turns(session=Session(['question']),synth=Synth(),cap=4000,
        loop=asyncio.get_running_loop(),send_json=relay.send_json,send_bytes=relay.send_bytes,
        run_turn=run,history=[],transcripts=True,message_ids=Ids(),tail_fallback=0,
        max_tts_chars=1,control=control,present=lambda:relay.attached))
    try:
        await until(lambda:turns and turns[0].pcm_chunks>0)
        assert turns[0].shown==[]
        finish.set();await asyncio.wait_for(driver,2)
        await asyncio.wait_for(original_gather(*resumes),2)
        record_property('admission',json.dumps(admission));record_property('new_frames',json.dumps(new.frames))
        record_property('assistant_id_calls',json.dumps(calls))
        assert new.frames[-1]['type']=='turn_done'
        assert not any(f.get('type') in ('error','interrupted') for f in new.frames)
        assert next(f for f in new.frames if f.get('replay'))['text']=='Visible final assistant reply.'
        assert calls==[turns[0].turn_id], {'admission':admission,'calls':calls,'frames':new.frames}
        assert any(f.get('message_id')=='assistant-1' for f in new.frames)
    finally:
        finish.set();driver.cancel()
        for task in resumes:task.cancel()
        await original_gather(driver,*resumes,return_exceptions=True)
