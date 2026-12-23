"""The timing queue can detach between preparation and synthesis admission."""
import asyncio
from hermes_converse import loop as cl
from tests.test_loop import _Ids
from tests.test_transcript_safety import Session,Synth

async def test_queued_sentence_detached_before_tts_does_not_charge_cap(monkeypatch):
    attached=True
    queued,release=asyncio.Event(),asyncio.Event()
    spoken,frames,control=[],[],{}
    prefix='Prepared while attached but detached before synthesis begins. '
    suffix='Fresh sentence after reconnect.'
    class Queue(asyncio.Queue):
        async def get(self):
            nonlocal attached
            item=await super().get()
            if not queued.is_set():
                attached=False
                queued.set()
            return item
    base=cl._Turn
    class Turn(base):
        def __init__(self,*a,**kw):
            super().__init__(*a,**kw);self.speech_q=Queue()
    monkeypatch.setattr(cl,'_Turn',Turn)
    class Recording(Synth):
        def synth(self,text):spoken.append(text);yield bytes(960)
    async def run(text,on_delta,**kw):
        on_delta(prefix);await release.wait();on_delta(suffix);return prefix+suffix,None
    async def send(frame):frames.append(frame)
    task=asyncio.create_task(cl.drive_converse_turns(session=Session(['question']),synth=Recording(),
        cap=4000,max_tts_chars=40,loop=asyncio.get_running_loop(),send_json=send,
        send_bytes=lambda d:asyncio.sleep(0),run_turn=run,history=[],transcripts=True,
        message_ids=_Ids(),tail_fallback=0,present=lambda:attached,control=control))
    try:
        await asyncio.wait_for(queued.wait(),2);await asyncio.sleep(.01)
        attached=True;await control['resume'](True)
        release.set();await asyncio.wait_for(task,2)
        assert spoken==[suffix]
        assert next(f for f in frames if f.get('replay'))['text']==prefix
        assert frames[-1]['type']=='turn_done'
    finally:
        release.set();task.cancel();await asyncio.gather(task,return_exceptions=True)
