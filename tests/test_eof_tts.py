"""Generation EOF can precede audio completion; its literal tail must survive reconnect."""
import asyncio,threading
from tests import test_review6252336238 as helper
from tests.test_snapshot_order import until

async def test_finished_generation_literal_tail_survives_snapshot_while_tts_waits(monkeypatch):
    entered,release=threading.Event(),threading.Event()
    class Synth:
        sample_rate=24000
        def synth(self,text):
            entered.set()
            if not release.wait(2):raise TimeoutError('test TTS gate')
            yield bytes(960)
    monkeypatch.setattr(helper,'Synth',Synth)
    env=await helper.launch(monkeypatch,'Use <thi');resume=None
    try:
        env.finish.set()
        await until(lambda:entered.is_set())
        await until(lambda:''.join(f.get('text','') for f in env.old.frames if f.get('role')=='assistant')=='Use <thi')
        assert env.turns[0].ns.get('agent_end') and not env.turns[0].settled.is_set()
        env.relay.attach(env.new)
        resume=asyncio.create_task(env.control['resume'](True));await asyncio.wait_for(resume,2)
        replay=next(f for f in env.new.frames if f.get('replay'))
        assert replay['text']=='Use <thi',replay
    finally:
        release.set();await helper.cleanup(env,*([resume] if resume else []))
