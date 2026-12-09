"""Desired driver ordering controls for the published review head."""
import asyncio
from types import SimpleNamespace
import numpy as np
import pytest
from hermes_converse import loop as cl
from hermes_converse.catchup import Relay
from tests.test_loop import _Ids
from tests.test_snapshot_order import Socket, until
from tests.test_transcript_safety import Session, Synth

async def launch(monkeypatch, reply, *, actual_session=False, cut_delta=None):
    old, new = Socket(), Socket(); new.gate.set()
    relay = Relay(old)
    finish, ids_entered, ids_release, progress_waiting = (asyncio.Event() for _ in range(4))
    turns, control = [], {}
    class Lock(asyncio.Lock):
        async def acquire(self):
            if self.locked() and asyncio.current_task().get_coro().__name__ == '_report_thinking':
                progress_waiting.set()
            return await super().acquire()
    original = cl._Turn
    class Turn(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs); self.transcript_lock = Lock(); turns.append(self)
    monkeypatch.setattr(cl, '_Turn', Turn)
    class Ids(_Ids):
        async def assistant_id(self, key):
            ids_entered.set(); await ids_release.wait(); return 'assistant-1'
    if actual_session:
        session = cl.ConverseSession(np, vad_model='energy', transcribe=lambda path: '')
        session.transcripts.put('question'); session.transcripts.put(None)
    else:
        session = Session(['question']); session._tail_active = False
    waiting = {"value": False}
    if not actual_session:
        session.awaiting_answer = lambda: waiting["value"]
    async def run(text, on_delta, **kwargs):
        on_delta(reply)
        try:
            await finish.wait()
        except asyncio.CancelledError:
            if cut_delta is not None: on_delta(cut_delta)
            raise
        return reply, None
    driver = asyncio.create_task(cl.drive_converse_turns(session=session, synth=Synth(), cap=4000,
        loop=asyncio.get_running_loop(), send_json=relay.send_json, send_bytes=relay.send_bytes,
        run_turn=run, history=[], transcripts=True, message_ids=Ids(), tail_fallback=0,
        standby=lambda: True, control=control, present=lambda: relay.attached))
    return SimpleNamespace(old=old, new=new, relay=relay, finish=finish, ids_entered=ids_entered,
        ids_release=ids_release, progress_waiting=progress_waiting, turns=turns, control=control,
        driver=driver, session=session, waiting=waiting)

async def cleanup(env, *tasks):
    env.finish.set(); env.ids_release.set(); env.new.gate.set(); env.driver.cancel()
    for task in tasks: task.cancel()
    await asyncio.wait_for(asyncio.gather(env.driver, *tasks, return_exceptions=True), 2)

@pytest.mark.parametrize('reply,expected', [
    ('Use <thi', 'Use <thi'), ('Use </thi', 'Use </thi'), ('Use <reason', 'Use <reason'),
    ('Use <think mode="private">secret', 'Use '),
    ('Use <reasoning mode="private">secret', 'Use '),
])
async def test_settled_snapshot_preserves_eof_literals_but_hides_private_blocks(monkeypatch, reply, expected):
    env = await launch(monkeypatch, reply); resume = None
    try:
        env.finish.set()
        await asyncio.wait_for(env.ids_entered.wait(), 2)
        assert env.turns[0].settled.is_set()
        env.relay.attach(env.new)
        resume = asyncio.create_task(env.control['resume'](True))
        await asyncio.wait_for(resume, 2)
        snapshot = next(f for f in env.new.frames if f.get('replay'))
        assert snapshot['text'] == expected
        assert snapshot.get('message_id') is None
        env.ids_release.set(); await asyncio.wait_for(env.driver, 2)
        cursor = next(i for i, f in enumerate(env.new.frames) if f.get('message_id') == 'assistant-1')
        assert env.new.frames.index(snapshot) < cursor and env.new.frames[-1]['type'] == 'turn_done'
    finally:
        await cleanup(env, *([resume] if resume else []))

async def test_running_partial_private_prefix_remains_hidden_until_eof(monkeypatch):
    env = await launch(monkeypatch, 'Use <thi'); resume = None
    try:
        await until(lambda: bool(env.turns and env.turns[0].reply_parts))
        assert not env.turns[0].settled.is_set()
        env.relay.attach(env.new)
        resume = asyncio.create_task(env.control['resume'](True)); await asyncio.wait_for(resume, 2)
        assert next(f for f in env.new.frames if f.get('replay'))['text'] == 'Use '
    finally:
        await cleanup(env, *([resume] if resume else []))

@pytest.mark.parametrize('phase', ['storage', 'replay'])
async def test_effective_cancel_during_terminal_wait_is_interrupted_without_cursor_or_standby(monkeypatch, phase):
    env = await launch(monkeypatch, 'Prepared reply before terminal cancel.', actual_session=True)
    resume = None
    try:
        env.finish.set(); await asyncio.wait_for(env.ids_entered.wait(), 2)
        if phase == 'replay':
            env.new.gate.clear(); env.relay.attach(env.new)
            resume = asyncio.create_task(env.control['resume'](True))
            await asyncio.wait_for(env.new.entered.wait(), 2)
            env.ids_release.set()
        assert env.session.cancel(env.turns[0].turn_id)
        env.ids_release.set(); env.new.gate.set()
        await asyncio.wait_for(env.driver, 2)
        if resume is not None: await asyncio.wait_for(resume, 2)
        frames = env.new.frames if phase == 'replay' else env.old.frames
        assert any(f.get('type') == 'interrupted' for f in frames), frames
        assert not any(f.get('message_id') == 'assistant-1' for f in frames), frames
        assert frames[-1]['type'] == 'turn_done' and 'next_action' not in frames[-1]
    finally:
        await cleanup(env, *([resume] if resume else []))

async def test_progress_queued_before_resume_cannot_send_state_before_replay(monkeypatch):
    monkeypatch.setattr(cl, 'STATE_POLL_SECONDS', .001)
    monkeypatch.setattr(cl, 'THINKING_FRAME_INTERVAL', .005)
    env = await launch(monkeypatch, 'Prepared reply before replacement state.')
    resume = None; held = False
    try:
        await until(lambda: bool(env.turns and env.turns[0].pcm_chunks))
        lock = env.turns[0].transcript_lock
        await lock.acquire(); held = True
        env.waiting["value"] = True
        env.turns[0].state = 'thinking'
        await asyncio.wait_for(env.progress_waiting.wait(), 2)
        env.new.gate.clear(); env.relay.attach(env.new)
        resume = asyncio.create_task(env.control['resume'](True))
        lock.release(); held = False
        await asyncio.wait_for(env.new.entered.wait(), 2)
        assert env.new.frames == [], env.new.frames
        env.new.gate.set(); await asyncio.wait_for(resume, 2)
        assert [f['type'] for f in env.new.frames[:3]] == ['transcript', 'state', 'thinking']
    finally:
        if held: lock.release()
        await cleanup(env, *([resume] if resume else []))
