"""Generation EOF is independent of TTS drain and precedes final private filtering."""
import asyncio
import threading
import pytest
from tests import test_review6252336238 as helper
from tests.test_snapshot_order import until

@pytest.mark.parametrize('private', ['<think mode="private">secret', '<reasoning mode="private">secret'])
async def test_generation_eof_hides_recognized_private_blocks_while_tts_waits(monkeypatch, private):
    entered, release = threading.Event(), threading.Event()
    class Synth:
        sample_rate = 24000
        def synth(self, text):
            entered.set()
            if not release.wait(2): raise TimeoutError('TTS gate')
            yield bytes(960)
    monkeypatch.setattr(helper, 'Synth', Synth)
    env = await helper.launch(monkeypatch, 'Visible. '+private); resume = None
    try:
        env.finish.set()
        await until(lambda: entered.is_set() and 'agent_end' in env.turns[0].ns)
        assert not env.turns[0].settled.is_set()
        env.relay.attach(env.new)
        resume = asyncio.create_task(env.control['resume'](True)); await asyncio.wait_for(resume, 2)
        replay = next(f for f in env.new.frames if f.get('replay'))
        assert replay['text'] == 'Visible. '
        assert 'secret' not in ''.join(f.get('text', '') for f in env.new.frames)
    finally:
        release.set(); await helper.cleanup(env, *([resume] if resume else []))

async def test_running_prefix_stays_private_while_first_sentence_tts_waits(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    class Synth:
        sample_rate = 24000
        def synth(self, text):
            entered.set()
            if not release.wait(2): raise TimeoutError('TTS gate')
            yield bytes(960)
    monkeypatch.setattr(helper, 'Synth', Synth)
    env = await helper.launch(monkeypatch, 'Visible. <thi'); resume = None
    try:
        await until(entered.is_set)
        assert 'agent_end' not in env.turns[0].ns
        env.relay.attach(env.new)
        resume = asyncio.create_task(env.control['resume'](True)); await asyncio.wait_for(resume, 2)
        assert next(f for f in env.new.frames if f.get('replay'))['text'] == 'Visible. '
    finally:
        release.set(); await helper.cleanup(env, *([resume] if resume else []))

async def test_cut_generation_marks_eof_only_after_last_private_delta(monkeypatch):
    env = await helper.launch(monkeypatch, 'Use <thi', actual_session=True,
                              cut_delta='nk mode="private">secret')
    resume = None; held = False
    try:
        await until(lambda: bool(env.turns and env.turns[0].reply_parts))
        assert 'agent_end' not in env.turns[0].ns
        lock = env.turns[0].transcript_lock
        await lock.acquire(); held = True
        assert env.session.cancel(env.turns[0].turn_id)
        await until(lambda: 'agent_end' in env.turns[0].ns)
        assert ''.join(env.turns[0].reply_parts) == 'Use <think mode="private">secret'
        env.relay.attach(env.new)
        resume = asyncio.create_task(env.control['resume'](True))
        lock.release(); held = False
        await asyncio.wait_for(asyncio.gather(env.driver, resume), 2)
        assert next(f for f in env.new.frames if f.get('replay'))['text'] == 'Use '
        assert any(f['type'] == 'interrupted' for f in env.new.frames)
        assert not any(f.get('message_id') == 'assistant-1' for f in env.new.frames)
        assert env.new.frames[-1]['type'] == 'turn_done'
    finally:
        if held: lock.release()
        await helper.cleanup(env, *([resume] if resume else []))
