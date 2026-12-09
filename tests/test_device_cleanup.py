"""Temporary device lifecycle and verified deletion against Hermes's real history database."""
import asyncio
import time

import pytest
from hermes_state import SessionDB

from hermes_converse.named import DeviceStore
from tests.support.fake_hermes import FakeHermes, FakeStore
from tests.test_named import connect
from tests.test_route import Harness, _end, _patch_speech, _FakeStreamer


class HistoryStore(FakeStore):
    def __init__(self, path):
        super().__init__()
        self.db = SessionDB(path / 'history.db')
        self.sessions_dir = path / 'sessions'
        self.sessions_dir.mkdir()

    def _db_for_key(self, key):
        return self.db

    def get_or_create_session(self, source, **kwargs):
        entry = super().get_or_create_session(source, **kwargs)
        self.db.create_session(entry.session_id, source='converse', session_key=entry.session_key,
                               chat_id=source.chat_id, user_id=source.user_id)
        return entry

    def remove_by_session_id(self, sid):
        for key in [key for key, value in self.ids.items() if value == sid]:
            self.ids.pop(key)


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    _patch_speech(monkeypatch, _FakeStreamer([b'\x01\x02']))
    from tests.test_route import API_KEY
    fake = FakeHermes(API_KEY)
    fake.store = HistoryStore(tmp_path)
    harness = Harness(fake, device_store=DeviceStore(tmp_path / 'devices.db'))
    async with harness as client:
        yield harness, client, fake.store
    fake.store.db.close()


async def detached(harness, ws):
    await _end(ws)
    async with asyncio.timeout(3):
        while harness.route.admin._attached:
            await asyncio.sleep(0.01)
    await asyncio.gather(*harness.route.admin._tasks)


async def test_forget_deletes_history_after_ordinary_expiry_and_survives_restart(rig, tmp_path):
    harness, client, store = rig
    ws, ready = await connect(client)
    sid = next(iter(store.ids.values()))
    key = next(iter(store.ids))
    # Include old /new sessions, archived history, and another device's history.
    store.db.create_session('old', source='converse', session_key=key)
    store.db.create_session('unrelated', source='converse', session_key='other-key')
    store.db.append_message(sid, 'user', 'disposable test conversation')
    store.db.append_message('old', 'assistant', 'old test history')
    snapshot = store.sessions_dir / f'session_{sid}.json'
    snapshot.write_text('{}')
    await detached(harness, ws)
    devices = harness.route._devices
    devices.update_settings('Den Echo', last_attached=time.time() - 31 * 86400)
    await harness.route.admin.purge()
    assert 'Den Echo' not in devices.settings()
    assert store.db.get_session(sid) is not None
    devices.close()  # retained ownership must survive reopening
    assert devices.owned_chats('Den Echo')
    assert await harness.route.admin._forget({'device_name': 'Den Echo'}) == {'device_name': 'Den Echo'}
    assert store.db.get_session(sid) is None
    assert store.db.get_session('old') is None
    assert not store.db.get_messages(sid)
    assert not snapshot.exists()
    assert store.db.get_session('unrelated') is not None
    assert not store.ids
    assert await harness.route.admin._forget({'device_name': 'Den Echo'}) == {'device_name': 'Den Echo'}


async def test_temporary_ready_reconnect_and_expiry(rig):
    harness, client, store = rig
    ws, first = await connect(client, temporary=True)
    assert first['temporary'] is True
    assert await harness.route.admin._forget({'device_name': 'Den Echo'}) == {'error': 'attached'}
    await detached(harness, ws)
    ws, again = await connect(client, temporary=True)
    assert again['recipient_id'] == first['recipient_id']
    await detached(harness, ws)
    devices = harness.route._devices
    devices.update_settings('Den Echo', last_attached=time.time() - 3590)
    await harness.route.admin.purge()
    assert 'Den Echo' in devices.settings()
    devices.update_settings('Den Echo', last_attached=time.time() - 3601)
    await harness.route.admin.purge()
    assert not devices.settings()
    assert not store.ids


@pytest.mark.parametrize('value', [None, 1, 'true', [], {}])
async def test_invalid_temporary_is_rejected_without_creating_a_device(rig, value):
    harness, client, _ = rig
    ws, result = await connect(client, temporary=value)
    assert result == {'type': 'error', 'error': 'bad_start'}
    assert not harness.route._devices.settings()
    await ws.close()


async def test_cannot_change_existing_lifetime(rig):
    harness, client, _ = rig
    ws, _ = await connect(client)
    await detached(harness, ws)
    ws, result = await connect(client, temporary=True)
    assert result == {'type': 'error', 'error': 'bad_start'}
    await ws.close()


async def test_failed_history_deletion_keeps_ownership_for_retry(rig, monkeypatch):
    harness, client, store = rig
    ws, _ = await connect(client, temporary=True)
    await detached(harness, ws)
    original = store.db.delete_session
    monkeypatch.setattr(store.db, 'delete_session', lambda *a, **kw: False)
    assert await harness.route.admin._forget({'device_name': 'Den Echo'}) == {'error': 'failed'}
    assert harness.route._devices.settings()['Den Echo']['temporary'] is True
    assert store.ids
    monkeypatch.setattr(store.db, 'delete_session', original)
    assert await harness.route.admin._forget({'device_name': 'Den Echo'}) == {'device_name': 'Den Echo'}
    # Missing ownership must never be treated as proof of deletion.
    assert await harness.route.admin._forget({'device_name': 'Unknown'}) == {'error': 'failed'}


async def test_admin_forget_request_broadcasts_removal(rig):
    from tests.test_admin import _admin, _json
    harness, client, _ = rig
    ws, _ = await connect(client, temporary=True)
    await detached(harness, ws)
    admin, devices = await _admin(client)
    assert devices[0]['device_name'] == 'Den Echo'
    await admin.send_json({'type': 'forget', 'request_id': 'cleanup', 'device_name': 'Den Echo'})
    frames = [await _json(admin), await _json(admin)]
    assert {'type': 'device_removed', 'device_name': 'Den Echo'} in frames
    assert {'type': 'result', 'request_id': 'cleanup', 'device_name': 'Den Echo'} in frames
    await admin.close()


async def test_reconnect_waits_until_history_deletion_finishes(rig, monkeypatch):
    harness, client, _ = rig
    ws, first = await connect(client, temporary=True)
    await detached(harness, ws)
    entered, release = asyncio.Event(), asyncio.Event()
    original = harness.adapter.forget_chat

    async def delayed(chat):
        entered.set()
        await release.wait()
        await original(chat)

    monkeypatch.setattr(harness.adapter, 'forget_chat', delayed)
    deleting = asyncio.create_task(harness.route.admin._forget({'device_name': 'Den Echo'}))
    await entered.wait()
    reconnecting = asyncio.create_task(connect(client, temporary=True))
    await asyncio.sleep(0.05)
    assert not reconnecting.done()
    release.set()
    assert await deleting == {'device_name': 'Den Echo'}
    ws, second = await reconnecting
    assert second['recipient_id'] != first['recipient_id']
    await detached(harness, ws)


def test_upgrade_backfills_ownership_before_expiry(tmp_path):
    devices = DeviceStore(tmp_path / 'devices.db')
    device = devices.reserve('Arya', 'Den Echo')
    devices._connection().execute('DROP TABLE session_owners')
    devices._connection().commit()
    devices.close()
    devices.update_settings('Den Echo', last_attached=0)
    assert devices.remove_stale(time.time(), set()) == ['Den Echo']
    assert devices.owned_chats('Den Echo') == [device.candidate_id.removeprefix('voice_')]
    devices.close()
