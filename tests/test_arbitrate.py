"""Wake elections are advisory and consume only client-reported wake signals."""
import asyncio

import pytest

from hermes_converse.arbitrate import (
    Arbitrator, DeviceAnnounce, LocalBus, POLICY_FIRST_TO_ENDPOINT, WakeClaim,
)
from hermes_converse.route import MAX_WAKE_MESSAGE_CHARS, _trace_immediate_wake, _wake_response
from hermes_converse.settings import load_settings


async def _arbitrator(**kwargs):
    arb = Arbitrator(wake_window=0.02, **kwargs)
    await arb.register('d1')
    await arb.register('d2')
    return arb


async def _pair(arb, first=None, second=None):
    return await asyncio.gather(
        arb.claim_wake('d1', claim_id='client-1', wake_word='Hey Arya', **(first or {})),
        arb.claim_wake('d2', claim_id='client-2', wake_word='Hey Arya', **(second or {})),
    )


@pytest.mark.parametrize('first,second,winner', [
    ({'confidence': 0.6, 'volume': 1}, {'confidence': 0.9, 'volume': 0}, 'd2'),
    ({'confidence': 0.9, 'volume': 0.2}, {'confidence': 0.9, 'volume': 0.8}, 'd2'),
    ({'volume': 0.5, 'heard_at': 500}, {'volume': 0.5, 'heard_at': 200}, 'd2'),
    ({}, {}, 'd1'),
    ({'heard_at': 100}, {'confidence': 0}, 'd2'),
    ({'heard_at': 100}, {'volume': 0}, 'd2'),
    ({}, {'heard_at': 100}, 'd2'),
])
@pytest.mark.asyncio
async def test_rank_and_echo_client_ids(first, second, winner):
    results = await _pair(await _arbitrator(), first, second)
    assert sum(r[0] for r in results) == 1
    assert [r[1] for r in results] == [winner, winner]
    assert [r[2] for r in results] == ['client-1', 'client-2']


@pytest.mark.asyncio
async def test_election_records_model_per_claim(monkeypatch):
    claims = []
    monkeypatch.setattr('hermes_converse.arbitrate.emit_span',
                        lambda *args, events: claims.extend(event for _, _, event in events))
    arb = await _arbitrator()
    wake = {'type': 'wake', 'wake_word': 'Hey Arya'}
    replies = await asyncio.gather(*(
        _wake_response(dict(wake, claim_id=device, model_sha256=digest, confidence=score),
                       arbitrator=arb, device_id=device)
        for device, digest, score in [('d1', 'f' * 64, .4), ('d2', '0' * 64, .9)]))
    assert [reply['type'] for reply in replies] == ['wake_deny', 'wake_grant']
    assert {e['claim_id']: e['wake.model.sha256'] for e in claims} == {'d1': 'f' * 64, 'd2': '0' * 64}


@pytest.mark.parametrize('metadata,expected', [
    ({'model_sha256': 'ab' * 32}, 'ab' * 32), ({}, None),
    ({'model_sha256': 42}, None), ({'model_sha256': 'A' * 64}, None),
    ({'model_sha256': '0' * 63}, None),
])
def test_immediate_wake_model_is_optional(monkeypatch, metadata, expected):
    claims = []
    monkeypatch.setattr('hermes_converse.route.emit_span',
                        lambda *args, events: claims.extend(event for _, _, event in events))
    _trace_immediate_wake(dict(metadata, claim_id='one', wake_word='Arya'), session=None, sent=True)
    assert claims[0]['claim.outcome'] == 'granted'
    if expected is None:
        assert 'wake.model.sha256' not in claims[0]
    else:
        assert claims[0]['wake.model.sha256'] == expected


@pytest.fixture
def voice_debug(monkeypatch):
    monkeypatch.setenv('HERMES_VOICE_DEBUG', '1')


@pytest.fixture(autouse=True)
def _voice_debug_off(monkeypatch):
    monkeypatch.delenv('HERMES_VOICE_DEBUG', raising=False)


async def _named_pair(winner_name='Family', loser=None, winner=None, loser_name='Kitchen'):
    """d2 wins (on confidence unless signals are given). Returns d1's deny and d2's grant."""
    arb = Arbitrator(wake_window=0.02)
    await arb.register('d1', device_name=loser_name)
    await arb.register('d2', device_name=winner_name)
    loser = {'confidence': 0.93, 'volume': 0.1} if loser is None else loser
    winner = {'confidence': 0.97, 'volume': 0.12} if winner is None else winner
    deny, grant = await asyncio.gather(
        _wake_response({'claim_id': 'lose', 'wake_word': 'Hey Arya', **loser},
                       arbitrator=arb, device_id='d1'),
        _wake_response({'claim_id': 'win', 'wake_word': 'Hey Arya', **winner},
                       arbitrator=arb, device_id='d2'),
    )
    assert (deny['type'], grant['type']) == ('wake_deny', 'wake_grant')
    return deny, grant


@pytest.mark.asyncio
async def test_deny_message_names_the_winner():
    deny, grant = await _named_pair()
    assert deny == {'type': 'wake_deny', 'claim_id': 'lose', 'wake_word': 'Hey Arya',
                    'winner_device_id': 'd2', 'message': 'Family'}
    assert grant == {'type': 'wake_grant', 'claim_id': 'win', 'wake_word': 'Hey Arya'}


@pytest.mark.parametrize('name', [None, '', '   '])
@pytest.mark.asyncio
async def test_no_message_when_the_winner_has_no_name(name):
    deny, grant = await _named_pair(name)
    assert deny == {'type': 'wake_deny', 'claim_id': 'lose', 'wake_word': 'Hey Arya',
                    'winner_device_id': 'd2'}
    assert 'message' not in grant


@pytest.mark.parametrize('name,shown', [
    ('Küche', 'Küche'), ('居間のスピーカー', '居間のスピーカー'),
    ('N' * 98, 'N' * 32), ('Upstairs Guest Bedroom Speaker West', 'Upstairs Guest Bedroom Speaker W'),
    ('x' * 31 + ' y', 'x' * 31),
])
@pytest.mark.asyncio
async def test_deny_message_is_the_name_cut_to_the_limit(name, shown):
    deny, _ = await _named_pair(name)
    assert deny['message'] == shown
    assert len(deny['message']) <= MAX_WAKE_MESSAGE_CHARS == 32


@pytest.mark.asyncio
async def test_single_claimant_grant_has_no_message():
    arb = Arbitrator(wake_window=0.02)
    await arb.register('d1', device_name='Family')
    reply = await _wake_response({'claim_id': 'only', 'wake_word': 'Hey Arya', 'confidence': 0.9},
                                 arbitrator=arb, device_id='d1')
    assert reply == {'type': 'wake_grant', 'claim_id': 'only', 'wake_word': 'Hey Arya'}


@pytest.mark.asyncio
async def test_debug_messages_carry_the_election_numbers(voice_debug):
    deny, grant = await _named_pair()
    assert deny == {'type': 'wake_deny', 'claim_id': 'lose', 'wake_word': 'Hey Arya',
                    'winner_device_id': 'd2', 'message': 'Family c.97 v.12 > c.93 v.10'}
    assert grant == {'type': 'wake_grant', 'claim_id': 'win', 'wake_word': 'Hey Arya',
                     'message': 'c.97 v.12 1of2'}


@pytest.mark.parametrize('loser,winner,deny_message,grant_message', [
    # Volume decides: both inputs are shown, since confidence was compared first.
    ({'confidence': 0.9, 'volume': 0.2}, {'confidence': 0.9, 'volume': 0.8},
     'Family c.90 v.80 > c.90 v.20', 'c.90 v.80 1of2'),
    # An input the device did not send.
    ({'volume': 1}, {'confidence': 1}, 'Family c1.00 v- > c- v1.00', 'c1.00 v- 1of2'),
    # Detection time decides.
    ({'heard_at': 1235}, {'heard_at': 1200}, 'Family t-35ms', 'c- v- 1of2'),
    ({}, {'heard_at': 1200}, 'Family t > t-', 'c- v- 1of2'),
])
@pytest.mark.asyncio
async def test_debug_messages_show_the_deciding_input(voice_debug, loser, winner, deny_message,
                                                      grant_message):
    deny, grant = await _named_pair(loser=loser, winner=winner)
    assert (deny['message'], grant['message']) == (deny_message, grant_message)


@pytest.mark.asyncio
async def test_debug_message_when_arrival_order_decides(voice_debug):
    arb = Arbitrator(wake_window=0.05)
    await arb.register('d1', device_name='Family')
    await arb.register('d2', device_name='Kitchen')
    first = asyncio.create_task(_wake_response({'claim_id': '1', 'wake_word': 'Arya'},
                                               arbitrator=arb, device_id='d1'))
    await asyncio.sleep(0.005)
    deny = await _wake_response({'claim_id': '2', 'wake_word': 'Arya'}, arbitrator=arb, device_id='d2')
    assert deny['message'] == 'Family first'
    assert (await first)['message'] == 'c- v- 1of2'


@pytest.mark.parametrize('name', ['N' * 98, 'Upstairs Guest Bedroom Speaker', '居間のスピーカー', None])
@pytest.mark.asyncio
async def test_debug_messages_keep_the_numbers_within_the_limit(voice_debug, name):
    deny, grant = await _named_pair(name, loser={'confidence': 1, 'volume': 1},
                                    winner={'confidence': 1, 'volume': 1, 'heard_at': 1})
    numbers = 't > t-'
    assert deny['message'].endswith(numbers) and len(deny['message']) <= 32
    deny, grant = await _named_pair(name, loser={'confidence': 0, 'volume': 1},
                                    winner={'confidence': 1, 'volume': 1})
    assert deny['message'].endswith('c1.00 v1.00 > c.00 v1.00') and len(deny['message']) <= 32
    assert deny['message'].startswith((name or 'c')[:5])
    assert len(grant['message']) <= 32


@pytest.mark.asyncio
async def test_debug_single_claimant_and_no_election(voice_debug):
    arb = Arbitrator(wake_window=0.02)
    await arb.register('d1', device_name='Family')
    reply = await _wake_response({'claim_id': 'only', 'wake_word': 'Hey Arya', 'confidence': 0.93,
                                  'volume': 0.1}, arbitrator=arb, device_id='d1')
    assert reply['message'] == 'c.93 v.10 1of1'
    # No election: arbitration off, or a device the arbitrator does not know.
    assert 'message' not in await _wake_response({'claim_id': '1', 'wake_word': 'Hey Arya'},
                                                 arbitrator=None, device_id='d1')
    assert await _wake_response({'claim_id': '1', 'wake_word': 'Hey Arya'},
                                arbitrator=arb, device_id='stranger') == {
        'type': 'wake_deny', 'claim_id': '1', 'wake_word': 'Hey Arya'}


@pytest.mark.asyncio
async def test_messages_stay_inside_their_arbitrator(voice_debug):
    """Elections never cross arbitrators, so no name or number reaches another server's devices."""
    ours, theirs = Arbitrator(wake_window=0.02), Arbitrator(wake_window=0.02)
    await ours.register('d1', device_name='Family')
    await theirs.register('d2', device_name='Kitchen')
    replies = await asyncio.gather(
        _wake_response({'claim_id': '1', 'wake_word': 'Hey Arya', 'confidence': 0.9},
                       arbitrator=ours, device_id='d1'),
        _wake_response({'claim_id': '2', 'wake_word': 'Hey Arya', 'confidence': 0.2},
                       arbitrator=theirs, device_id='d2'),
    )
    assert [r['message'] for r in replies] == ['c.90 v- 1of1', 'c.20 v- 1of1']


@pytest.mark.asyncio
async def test_exact_phrases_elect_independently():
    arb = await _arbitrator()
    results = await asyncio.gather(
        arb.claim_wake('d1', claim_id='1', wake_word='Arya'),
        arb.claim_wake('d2', claim_id='2', wake_word='Hey Arya'),
    )
    assert all(r[0] for r in results)


@pytest.mark.asyncio
async def test_later_activation_needs_no_release():
    arb = await _arbitrator()
    assert (await arb.claim_wake('d1', claim_id='1', wake_word='Arya'))[0]
    assert (await arb.claim_wake('d2', claim_id='2', wake_word='Arya'))[0]
    assert arb._wake_open == {}


@pytest.mark.asyncio
async def test_cancelled_claim_does_not_win():
    arb = await _arbitrator()
    first = asyncio.create_task(arb.claim_wake('d1', claim_id='1', wake_word='Arya', confidence=1))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert (await arb.claim_wake('d2', claim_id='2', wake_word='Arya', confidence=0))[0]


@pytest.mark.asyncio
async def test_disconnected_claim_does_not_win():
    arb = await _arbitrator()
    first = asyncio.create_task(arb.claim_wake('d1', claim_id='1', wake_word='Arya', confidence=1))
    await asyncio.sleep(0)
    await arb.unregister('d1')
    second = await arb.claim_wake('d2', claim_id='2', wake_word='Arya')
    assert second[0]
    assert not (await first)[0]


@pytest.mark.asyncio
async def test_multiple_claims_from_one_socket_still_choose_one_claim():
    arb = await _arbitrator()
    results = await asyncio.gather(*[
        arb.claim_wake('d1', claim_id=str(n), wake_word='Arya') for n in range(2)
    ])
    assert [r[0] for r in results] == [True, False]


@pytest.mark.asyncio
async def test_legacy_policy_grants_without_transcript_election():
    arb = await _arbitrator(policy=POLICY_FIRST_TO_ENDPOINT)
    assert all(r[0] for r in await _pair(arb))
    assert arb._wake_open == {}


@pytest.mark.asyncio
async def test_disabled_echoes_id_and_exact_phrase():
    reply = await _wake_response({'claim_id': 'from-client', 'wake_word': 'Hey Arya'},
                                 arbitrator=None, device_id='d1')
    assert reply == {'type': 'wake_grant', 'claim_id': 'from-client', 'wake_word': 'Hey Arya'}


@pytest.mark.parametrize('frame', [
    {}, {'claim_id': 3, 'wake_word': 'Arya'}, {'claim_id': '', 'wake_word': 'Arya'},
    {'claim_id': '1', 'wake_word': []}, {'claim_id': '1', 'wake_word': ' '},
])
@pytest.mark.asyncio
async def test_invalid_required_wake_fields(frame):
    assert (await _wake_response(frame, arbitrator=None, device_id='d1'))['error'] == 'bad_wake'


@pytest.mark.parametrize('bad', [float('nan'), float('inf'), -1, 1.1, True, '0.9', {}, 10**400])
@pytest.mark.asyncio
async def test_invalid_optional_signals_rank_as_missing(bad):
    arb = await _arbitrator()
    results = await asyncio.gather(
        _wake_response({'claim_id': 'bad', 'wake_word': 'Arya', 'confidence': bad, 'volume': bad},
                       arbitrator=arb, device_id='d1'),
        _wake_response({'claim_id': 'good', 'wake_word': 'Arya', 'confidence': 0, 'volume': 0},
                       arbitrator=arb, device_id='d2'),
    )
    assert [r['type'] for r in results] == ['wake_deny', 'wake_grant']


@pytest.mark.asyncio
async def test_bus_fanout_unsubscribe_and_registration():
    bus = LocalBus()
    q1, q2 = await bus.subscribe(), await bus.subscribe()
    arb = Arbitrator(bus=bus, wake_window=0)
    dev = await arb.register('d1')
    assert dev is await arb.register('d1')
    assert isinstance(await q1.get(), DeviceAnnounce)
    await bus.unsubscribe(q2)
    while not q2.empty():
        q2.get_nowait()
    await arb.claim_wake('d1', claim_id='client-id', wake_word='Arya')
    assert q2.empty()
    await q1.get()  # repeated registration
    assert isinstance(await q1.get(), WakeClaim)
    await arb.unregister('d1')
    assert arb.devices == {}


@pytest.mark.parametrize('raw', ['unknown', 'proximity', None])
def test_default_policy_is_ranked_wake_selection(raw):
    assert load_settings({'arbitrate_policy': raw}.get).arbitrate_policy == 'wake_signal'


@pytest.mark.parametrize('raw', [float('nan'), float('inf'), -1, 'invalid'])
def test_invalid_window_uses_default(raw):
    assert load_settings({'arbitrate_wake_window_seconds': raw}.get).arbitrate_wake_window_seconds == 0.75


def test_default_window_is_shared_by_settings_and_arbitrator():
    from hermes_converse.settings import Settings

    assert Arbitrator().wake_window == Settings().arbitrate_wake_window_seconds == 0.75
    assert load_settings({}.get).arbitrate_wake_window_seconds == 0.75
    assert load_settings({'arbitrate_wake_window_seconds': 0.25}.get).arbitrate_wake_window_seconds == 0.25


@pytest.mark.asyncio
async def test_logs_correlate_claims_elections_and_decisions_without_phrase(caplog):
    import logging

    caplog.set_level(logging.INFO, logger='hermes_converse.arbitrate')
    arb = await _arbitrator()
    await _pair(arb)
    await arb.claim_wake('d1', claim_id='later', wake_word='Hey Arya')
    messages = [r.getMessage() for r in caplog.records]
    opened = [m for m in messages if 'wake election opened' in m]
    assert len(opened) == 2
    election_ids = [m.split('election_id=')[1].split()[0] for m in opened]
    assert election_ids[0] != election_ids[1]
    for event in ('wake claim received', 'wake decision'):
        entries = [m for m in messages if event in m]
        assert len(entries) == 3
        assert sum(f'election_id={election_ids[0]}' in m for m in entries) == 2
        assert sum(f'election_id={election_ids[1]}' in m for m in entries) == 1
    assert sum('wake election closed' in m for m in messages) == 2
    assert any('received_unix_ms=' in m and 'election_age_ms=' in m for m in messages)
    assert any('decision=wake_deny' in m and "claim_id='client-2'" in m for m in messages)
    assert any('decision=wake_grant' in m and 'wait_ms=' in m for m in messages)
    assert 'Hey Arya' not in caplog.text


@pytest.mark.asyncio
async def test_single_registered_device_is_granted_without_waiting_the_window():
    arb = Arbitrator(wake_window=5)
    await arb.register('d1')
    result = await asyncio.wait_for(
        arb.claim_wake('d1', claim_id='1', wake_word='Arya'), timeout=1)
    assert result == (True, 'd1', '1')


@pytest.mark.asyncio
async def test_election_closes_early_once_every_device_has_claimed():
    arb = Arbitrator(wake_window=5)
    await arb.register('d1')
    await arb.register('d2')
    results = await asyncio.wait_for(asyncio.gather(
        arb.claim_wake('d1', claim_id='1', wake_word='Arya', confidence=0.6),
        arb.claim_wake('d2', claim_id='2', wake_word='Arya', confidence=0.9),
    ), timeout=1)
    assert [r[:2] for r in results] == [(False, 'd2'), (True, 'd2')]


@pytest.mark.asyncio
async def test_partial_claims_keep_the_full_window():
    arb = Arbitrator(wake_window=0.2)
    await arb.register('d1')
    await arb.register('d2')
    started = asyncio.get_running_loop().time()
    assert (await arb.claim_wake('d1', claim_id='1', wake_word='Arya'))[0]
    assert asyncio.get_running_loop().time() - started >= 0.18


@pytest.mark.asyncio
async def test_election_closes_when_the_only_silent_device_unregisters():
    arb = Arbitrator(wake_window=5)
    await arb.register('d1')
    await arb.register('d2')
    claim = asyncio.create_task(arb.claim_wake('d1', claim_id='1', wake_word='Arya'))
    await asyncio.sleep(0)
    await arb.unregister('d2')
    assert (await asyncio.wait_for(claim, timeout=1))[0]


async def test_diagnostic_election_explains_confidence_winner(monkeypatch):
    from hermes_converse import arbitrate
    recorded = []
    monkeypatch.setattr(arbitrate.diagnostic, 'record_for_sessions', lambda sessions, frame: recorded.append((sessions, frame)))
    arb = Arbitrator(wake_window=.02)
    await arb.register('d1', device_name='Office', session_id='s1')
    await arb.register('d2', device_name='MacBook Pro', session_id='s2')
    await _pair(arb, {'confidence': .91, 'volume': .1, 'heard_at': 100},
                {'confidence': .98, 'volume': .01, 'heard_at': 200})
    assert len(recorded) == 1
    sessions, frame = recorded[0]
    assert sessions == {'s1', 's2'}
    assert frame['decided_by'] == 'confidence'
    assert frame['winner_session_id'] == 's2'
    assert [(c['device_name'], c['claim.outcome']) for c in frame['claims']] == [('Office', 'denied'), ('MacBook Pro', 'granted')]
