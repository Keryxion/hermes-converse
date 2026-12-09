"""Wake corrections label real elections and persist Bayesian learning."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from hermes_converse.arbitrate import Arbitrator, WakeClaim
from hermes_converse.named import DeviceStore
from hermes_converse import wake_model
from hermes_converse.voice_tools import make_handlers, register_tools


def claim(name, confidence, volume, time):
    return WakeClaim('same-id', name, 'Hey Arya', confidence, time, volume, (time or 0) / 1000,
                     device_name=name)


def test_issue_288_early_living_beats_small_confidence_and_volume_advantage():
    claims = [claim('Living', .9098, .01848, 1000), claim('Office', .9333, .03475, 1471)]
    probabilities = wake_model.probabilities(claims, {})
    assert probabilities[0] > probabilities[1]
    assert sum(probabilities) == pytest.approx(1)


def test_missing_signals_and_extreme_timestamps_are_finite():
    claims = [claim('a', None, None, None), claim('b', None, 0., None)]
    claims = [WakeClaim(c.claim_id, c.device_id, c.wake_word, c.confidence, c.heard_at,
                       c.volume, 1, device_name=c.device_name) for c in claims]
    assert sum(wake_model.probabilities(claims, {})) == pytest.approx(1)
    claims = [claim('a', 1., 0., 0), claim('b', 0., 1., 1e308)]
    assert sum(wake_model.probabilities(claims, {})) == pytest.approx(1)


async def election(arb, n='wake'):
    return await asyncio.gather(
        arb.decide_wake('d1', claim_id=n, wake_word='Hey Arya', confidence=.9, volume=.01, heard_at=1000),
        arb.decide_wake('d2', claim_id=n, wake_word='Hey Arya', confidence=.9, volume=.01, heard_at=1000))


async def test_feedback_updates_once_persists_and_changes_future_probability(tmp_path):
    path = tmp_path / 'devices.db'
    store = DeviceStore(path)
    for name in ('Living', 'Office', 'Kitchen'):
        store.reserve('Arya', name)
    store.update_settings('Living', unrelated={'keep': True})
    arb = Arbitrator(device_store=store)
    await arb.register('d1', device_name='Living')
    await arb.register('d2', device_name='Office')
    before = await election(arb)
    assert before[0].granted  # deterministic tie; client claim IDs can collide across sockets
    assert before[0].probability == before[1].probability == .5
    assert (await arb.correct_wake('d1', 'wrong', 'Office'))['result'] == 'no_recent_election'
    assert (await arb.correct_wake('stranger', 'wake', 'Office'))['result'] == 'no_recent_election'
    assert (await arb.correct_wake('d1', 'wake', 'Kitchen'))['result'] == 'not_a_claimant'
    assert (await arb.correct_wake('d1', 'wake', 'Office'))['result'] == 'ok'
    assert (await arb.correct_wake('d1', 'wake', 'Living'))['result'] == 'already_corrected'
    reloaded = DeviceStore(path)
    assert reloaded.settings()['Living']['unrelated'] == {'keep': True}
    assert reloaded.settings()['Office']['wake_model']['target']['confidence']['count'] == 1
    arb2 = Arbitrator(device_store=reloaded)
    await arb2.register('d1', device_name='Living')
    await arb2.register('d2', device_name='Office')
    after = await election(arb2)
    assert after[1].granted
    assert after[1].probability > before[1].probability


async def test_correction_rejects_expired_or_single_candidate(tmp_path):
    store = DeviceStore(tmp_path / 'devices.db')
    store.reserve('Arya', 'Living')
    arb = Arbitrator(device_store=store)
    await arb.register('d1', device_name='Living')
    await arb.decide_wake('d1', claim_id='w', wake_word='Arya')
    assert (await arb.correct_wake('d1', 'w', 'Living'))['result'] == 'insufficient_candidates'
    _, e, claims = arb._recent.pop()
    arb._recent.append((time.monotonic() - 601, e, claims))
    assert (await arb.correct_wake('d1', 'w', 'Living'))['result'] == 'no_recent_election'


async def test_server_tool_routes_to_callers_attachment(monkeypatch):
    env = {'HERMES_SESSION_PLATFORM': 'converse', 'HERMES_SESSION_CHAT_ID': 'office'}
    monkeypatch.setattr('gateway.session_context.get_session_env', lambda k, d='': env.get(k, d))
    from concurrent.futures import Future
    called = []
    def correct(name, turn_id):
        called.append(name)
        future = Future()
        future.set_result({'result': 'ok', 'device_name': name})
        return future
    attachment = SimpleNamespace(correct_wake=correct)
    hub = SimpleNamespace(attachment=lambda chat: attachment if chat == 'office' else None)
    handler = make_handlers(hub)['correct_wake_device']
    assert json.loads(await handler({'device_name': 'Living'}))['result'] == 'ok'
    assert called == ['Living']
    assert json.loads(await handler({'device_name': ''}))['result'] == 'bad_device_name'
    env['HERMES_SESSION_PLATFORM'] = 'telegram'
    assert json.loads(await handler({'device_name': 'Living'}))['result'] == 'not_a_device'
    tools = {}
    register_tools(SimpleNamespace(register_tool=lambda **kw: tools.update({kw['name']: kw})), hub)
    assert tools['correct_wake_device']['is_async']
    assert tools['correct_wake_device']['default_platforms'] == ('converse',)


async def test_failed_save_does_not_report_learning(tmp_path, monkeypatch):
    store = DeviceStore(tmp_path / 'devices.db')
    for name in ('Living', 'Office'):
        store.reserve('Arya', name)
    arb = Arbitrator(device_store=store)
    await arb.register('d1', device_name='Living')
    await arb.register('d2', device_name='Office')
    await election(arb)
    def fail(*args):
        raise OSError('disk full')
    monkeypatch.setattr(store, 'correct_wake', fail)
    assert (await arb.correct_wake('d1', 'wake', 'Office'))['result'] == 'save_failed'
    assert all('wake_model' not in item for item in store.settings().values())


async def test_slow_model_refresh_does_not_delay_election_or_cancellation(tmp_path, monkeypatch):
    store = DeviceStore(tmp_path / 'devices.db')
    for name in ('Living', 'Office'):
        store.reserve('Arya', name)
    arb = Arbitrator(device_store=store)
    await arb.register('d1', device_name='Living')
    await arb.register('d2', device_name='Office')
    loading, release = asyncio.Event(), asyncio.Event()
    async def slow_refresh():
        loading.set()
        await release.wait()
    monkeypatch.setattr(arb, '_refresh_models', slow_refresh)
    registering = asyncio.create_task(arb.register('d3', device_name='Kitchen'))
    await loading.wait()
    first = asyncio.create_task(arb.decide_wake('d1', claim_id='1', wake_word='Arya', confidence=1))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(first, 1)
    try:
        decision = await asyncio.wait_for(arb.decide_wake('d2', claim_id='2', wake_word='Arya'), 1)
        assert decision.granted
        assert not registering.done()  # storage is still slow, election finished anyway
    finally:
        release.set()
        await registering


async def test_recreated_name_cannot_receive_old_training(tmp_path):
    store = DeviceStore(tmp_path / 'devices.db')
    for name in ('Living', 'Office'):
        store.reserve('Arya', name)
    arb = Arbitrator(device_store=store)
    await arb.register('d1', device_name='Living')
    await arb.register('d2', device_name='Office')
    await election(arb)
    # A removed device with a reused name is a new stored identity.
    with store._lock, store._connection():
        store._connection().execute('DELETE FROM conversations WHERE recipient_id IN '
                                    '(SELECT recipient_id FROM devices WHERE device_name=?)', ('Office',))
        store._connection().execute('DELETE FROM devices WHERE device_name=?', ('Office',))
    store.reserve('Arya', 'Office')
    assert (await arb.correct_wake('d1', 'wake', 'Office'))['result'] == 'save_failed'
    assert all('wake_model' not in item for item in store.settings().values())


def test_turn_origin_is_not_replaced_by_a_new_wake():
    import numpy as np
    from hermes_converse.loop import ConverseSession
    session = ConverseSession(np, vad_model='energy')
    session.note_wake(claim_id='first')
    session.bind_wake_origin('turn1', session.take_origin()[0])
    session.bind_wake_origin('followup', session.take_origin()[0])
    assert session.wake_origin('followup') == 'first'
    session.note_wake(claim_id='second')
    session.bind_wake_origin('turn2', session.take_origin()[0])
    assert session.wake_origin('turn1') is None
    assert session.wake_origin('followup') is None
    assert session.wake_origin('turn2') == 'second'
    assert session.wake_origin('unknown') is None
