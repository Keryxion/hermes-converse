"""Attachment failures are isolated from raw prerequisites and terminal ownership."""
import asyncio
import pytest
from hermes_converse import loop as cl
from tests.test_loop import _Ids
from tests.test_snapshot_order import Socket, until
from tests.test_review6250371375 import launch, stop

@pytest.mark.parametrize('phase', ['prefix', 'state', 'thinking'])
async def test_delivery_failure_detaches_captured_socket_and_settles(monkeypatch, phase):
    env = await launch(monkeypatch)
    resume = None
    try:
        await until(lambda: any(f.get('role') == 'assistant' for f in env.old.frames))
        env.relay.attach(env.new)
        def detach():
            if env.relay.ws is env.new:
                env.relay.ws = None
        env.control['resume_failure'] = detach
        original = env.new.send_json
        async def send(frame):
            if ((phase == 'prefix' and frame.get('replay')) or frame.get('type') == phase):
                raise RuntimeError('attachment delivery failed')
            await original(frame)
        env.new.send_json = send
        resume = asyncio.create_task(env.control['resume'](True))
        with pytest.raises(ConnectionResetError, match='reconnect delivery failed'):
            await asyncio.wait_for(resume, 2)
        assert env.relay.ws is None
        before = list(env.new.frames)
        env.finish.set()
        await asyncio.wait_for(env.driver, 1)
        assert env.session.turns_ended == 1
        assert env.new.frames == before
        assert not any(f.get('message_id') == 'assistant-1' for f in env.new.frames)
    finally:
        await stop(env, *([resume] if resume else []))

async def test_delivery_callback_is_captured_per_operation_and_socket(monkeypatch):
    env = await launch(monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()
    fresh = Socket(); fresh.gate.set()
    resume = None
    try:
        await until(lambda: any(f.get('role') == 'assistant' for f in env.old.frames))
        env.relay.attach(env.new)
        def detach():
            if env.relay.ws is env.new:
                env.relay.ws = None
        env.control['resume_failure'] = detach
        async def send(frame):
            entered.set(); await release.wait()
            raise RuntimeError('old socket failed')
        env.new.send_json = send
        resume = asyncio.create_task(env.control['resume'](True))
        await asyncio.wait_for(entered.wait(), 2)
        env.relay.attach(fresh)
        env.control['resume_failure'] = lambda: pytest.fail('new attachment callback used by old operation')
        release.set()
        with pytest.raises(ConnectionResetError):
            await asyncio.wait_for(resume, 2)
        assert env.relay.ws is fresh
    finally:
        release.set(); await stop(env, *([resume] if resume else []))

@pytest.mark.parametrize('source', ['user', 'storage', 'filter'])
async def test_non_delivery_failures_remain_failures(monkeypatch, source):
    entered, release = asyncio.Event(), asyncio.Event()
    class Ids(_Ids):
        async def user_message(self, *args):
            if source == 'user':
                entered.set(); await release.wait(); raise RuntimeError('user prerequisite failed')
            return await super().user_message(*args)
        async def assistant_id(self, *args):
            if source == 'storage':
                entered.set(); await release.wait(); raise RuntimeError('storage failed')
            return await super().assistant_id(*args)
    env = await launch(monkeypatch, ids=Ids())
    resume = None
    try:
        if source == 'user':
            await asyncio.wait_for(entered.wait(), 2)
        else:
            await until(lambda: any(f.get('role') == 'assistant' for f in env.old.frames))
        if source == 'storage':
            env.finish.set(); await asyncio.wait_for(entered.wait(), 2)
        if source == 'filter':
            original = cl.speech.display_text
            def display(*args, **kwargs):
                if asyncio.current_task().get_coro().__name__ == '_snapshot':
                    raise ValueError('filter failed')
                return original(*args, **kwargs)
            monkeypatch.setattr(cl.speech, 'display_text', display)
        env.relay.attach(env.new)
        waiter = env.control['resume'](True)
        # Keep the failed operation registered until its driver waiter observes it.
        # Scheduling its route waiter first could legitimately clear it before terminal admission.
        if source == 'filter':
            env.finish.set()
            await asyncio.wait_for(asyncio.gather(env.driver, return_exceptions=True), 1)
        resume = asyncio.create_task(waiter)
        if source == 'storage':
            await asyncio.wait_for(resume, 2)
        release.set(); env.finish.set()
        results = await asyncio.wait_for(asyncio.gather(env.driver, resume, return_exceptions=True), 1)
        assert any(type(result) is (ValueError if source == 'filter' else RuntimeError) for result in results)
        assert not any(isinstance(result, cl._ResumeDeliveryError) for result in results)
        assert env.session.turns_ended == 0
    finally:
        release.set(); await stop(env, *([resume] if resume else []))

async def test_terminal_lookup_waits_owned_replay_without_holding_its_lock(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    class Ids(_Ids):
        async def assistant_id(self, *args):
            entered.set(); await release.wait(); return 'assistant-1'
    env = await launch(monkeypatch, ids=Ids())
    resume = None
    try:
        await until(lambda: any(f.get('role') == 'assistant' for f in env.old.frames))
        env.finish.set(); await asyncio.wait_for(entered.wait(), 2)
        env.new.gate.clear(); env.relay.attach(env.new)
        resume = asyncio.create_task(env.control['resume'](True))
        await asyncio.wait_for(env.new.entered.wait(), 2)  # replay starts even while storage is still suspended
        release.set()
        await asyncio.sleep(.01)
        assert not env.driver.done() and env.session.turns_ended == 0
        assert env.new.frames == []
        env.new.gate.set()
        await asyncio.wait_for(asyncio.gather(env.driver, resume), 1)
        frames = env.new.frames
        replay = next(i for i, f in enumerate(frames) if f.get('replay'))
        cursor = next(i for i, f in enumerate(frames) if f.get('message_id') == 'assistant-1')
        assert frames[replay]['text'] == 'Prepared reply before the handoff.'
        assert replay < cursor < len(frames) - 1 and frames[-1]['type'] == 'turn_done'
        count = len(frames); await asyncio.sleep(0)
        assert len(frames) == count and env.session.turns_ended == 1
    finally:
        release.set(); await stop(env, *([resume] if resume else []))
