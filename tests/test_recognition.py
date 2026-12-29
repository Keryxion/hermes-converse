import asyncio
import json

import numpy as np
import pytest
from websockets.asyncio.server import serve

from hermes_converse.recognition import BufferedRecognition, WhisperLiveRecognition


async def test_buffered_preserves_existing_transcriber():
    calls = []
    session = BufferedRecognition(lambda path: calls.append(path) or 'Groq result')
    await session.push_audio(np.zeros(480, np.int16))
    assert calls == []
    assert await session.finish('capture.wav') == 'Groq result'
    assert calls == ['capture.wav']
    await session.close()


async def test_stream_protocol_revisions_and_completion():
    received = []
    partials = []

    async def server(ws):
        options = json.loads(await ws.recv())
        received.append(options)
        uid = options['uid']
        await ws.send(json.dumps({'uid': uid, 'message': 'SERVER_READY', 'backend': 'faster_whisper'}))
        received.append(await ws.recv())
        for text, completed in [('unstable', False), ('unstable', False), ('hello', True), ('hello', True)]:
            await ws.send(json.dumps({'uid': uid, 'segments': [
                {'start': '0.000', 'end': '0.500', 'text': text, 'completed': completed}]}))
        assert await ws.recv() == b'END_OF_AUDIO'
        await ws.send(json.dumps({'uid': uid, 'segments': [
            {'start': '0.500', 'end': '1.000', 'text': 'world', 'completed': True}]}))

    async with serve(server, '127.0.0.1', 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        session = WhisperLiveRecognition(f'ws://127.0.0.1:{port}', on_partial=partials.append)
        await session.push_audio(np.array([-32768, 0, 16384], np.int16))
        assert await session.finish('unused.wav') == 'hello world'
        await session.close()
    assert partials == ['unstable', '']
    np.testing.assert_array_equal(np.frombuffer(received[1], dtype='<f4'), [-1, 0, .5])
    assert received[0]['use_vad'] is False
    assert received[0]['task'] == 'transcribe'


@pytest.mark.parametrize('mode', ['wait', 'error', 'early_close', 'timeout', 'wrong_uid'])
async def test_stream_failure_never_returns_partial(mode):
    async def server(ws):
        uid = json.loads(await ws.recv())['uid']
        if mode in ('wait', 'error'):
            await ws.send(json.dumps({'uid': uid, 'status': mode.upper(), 'message': 'refused'}))
        elif mode == 'wrong_uid':
            await ws.send(json.dumps({'uid': 'other', 'message': 'SERVER_READY'}))
        elif mode == 'timeout':
            await ws.wait_closed()
        else:
            await ws.send(json.dumps({'uid': uid, 'message': 'SERVER_READY'}))
            await ws.recv()
            await ws.send(json.dumps({'uid': uid, 'segments': [
                {'start': '0', 'end': '1', 'text': 'do not execute', 'completed': False}]}))
    async with serve(server, '127.0.0.1', 0) as listener:
        session = WhisperLiveRecognition(f'ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}', timeout=.1)
        try:
            with pytest.raises((RuntimeError, TimeoutError)):
                await session.push_audio(np.zeros(480, np.int16))
                await asyncio.sleep(.01)
                await session.finish('unused')
        finally:
            await session.close()


async def test_cancel_closes_socket_and_reader():
    connected = asyncio.Event()
    closed = asyncio.Event()

    async def server(ws):
        options = json.loads(await ws.recv())
        await ws.send(json.dumps({'uid': options['uid'], 'message': 'SERVER_READY'}))
        connected.set()
        await ws.wait_closed()
        closed.set()

    async with serve(server, '127.0.0.1', 0) as listener:
        session = WhisperLiveRecognition(f'ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}')
        await session.push_audio(np.zeros(480, np.int16))
        await connected.wait()
        task = asyncio.create_task(session.finish('unused'))
        await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await session.close()
        await asyncio.wait_for(closed.wait(), 1)
        assert session._reader.done()

@pytest.mark.parametrize('outcome', ['ok', 'transport_error', 'no_data', 'cancel'])
async def test_real_capture_lifecycle(outcome):
    from hermes_converse.loop import ConverseSession
    from tests.support.converse_audio import silence

    pushed = []
    closed = []
    finished = []
    started = asyncio.Event()

    class Adapter:
        async def push_audio(self, pcm):
            pushed.append(pcm.copy())
            started.set()
            if outcome == 'transport_error':
                raise OSError('lost connection')

        async def finish(self, path):
            finished.append(path)
            return 'committed only'

        async def close(self):
            closed.append(True)

    session = ConverseSession(np, vad_model='energy', capture_no_data_seconds=.03,
                              recognition_factory=Adapter,
                              transcribe=lambda path: pytest.fail('must not call Groq'))
    session._pre_roll.append(np.full(session._block, 123, np.int16))
    if outcome not in ('no_data', 'cancel'):
        session.stream.feed(silence(seconds=2).tobytes())
    task = asyncio.create_task(session._capture_and_transcribe())
    if outcome == 'cancel':
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        text, _ = await task
        assert text == ('committed only' if outcome == 'ok' else '')
    assert closed and pushed
    assert bool(finished) == (outcome == 'ok')
    assert session._recognition is None


async def test_capture_pushes_before_endpoint_and_no_partial_request():
    from hermes_converse.loop import ConverseSession
    seen = asyncio.Event()
    partials = []

    async def server(ws):
        uid = json.loads(await ws.recv())['uid']
        await ws.send(json.dumps({'uid': uid, 'message': 'SERVER_READY'}))
        await ws.recv()
        await ws.send(json.dumps({'uid': uid, 'segments': [
            {'start': '0', 'end': '1', 'text': 'unsafe partial', 'completed': False}]}))
        seen.set()
        while await ws.recv() != b'END_OF_AUDIO':
            pass
        await ws.send(json.dumps({'uid': uid, 'segments': [
            {'start': '0', 'end': '1', 'text': 'safe final', 'completed': True}]}))

    async with serve(server, '127.0.0.1', 0) as listener:
        url = f'ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}'
        session = ConverseSession(np, vad_model='energy', capture_no_data_seconds=1,
                                  recognition_factory=lambda: WhisperLiveRecognition(url, on_partial=partials.append))
        session._pre_roll.append(np.full(session._block, 123, np.int16))
        task = asyncio.create_task(session._capture_and_transcribe())
        await asyncio.wait_for(seen.wait(), 1)
        await asyncio.sleep(.01)
        assert not task.done() and partials == ['unsafe partial']
        assert session.transcripts.empty()
        session.commit()
        assert (await asyncio.wait_for(task, 2))[0] == 'safe final'


def test_settings_opt_in_and_validation():
    from hermes_converse.settings import load_settings
    assert load_settings({}.get).recognition_backend == 'buffered'
    assert load_settings({'recognition_backend': 'whisperlive'}.get).recognition_backend == 'whisperlive'
    for config in ({'recognition_backend': 'WhisperLiveKit'}, {'whisperlive_url': 'http://localhost'},
                   {'whisperlive_url': 'ws://user:password@localhost'}):
        with pytest.raises(ValueError):
            load_settings(config.get)

async def test_committed_revisions_do_not_duplicate_and_repeat_words_are_kept():
    async def server(ws):
        uid = json.loads(await ws.recv())['uid']
        await ws.send(json.dumps({'uid': uid, 'message': 'SERVER_READY'}))
        await ws.recv()
        await ws.send(json.dumps({'uid': uid, 'segments': [
            {'start': '0', 'end': '1', 'text': 'old', 'completed': True}]}))
        assert await ws.recv() == b'END_OF_AUDIO'
        await ws.send(json.dumps({'uid': uid, 'segments': [
            {'start': '0.000', 'end': '1.1', 'text': 'yes', 'completed': True},
            {'start': '1.1', 'end': '2', 'text': 'yes', 'completed': True},
            {'start': '2', 'end': '3', 'text': 'unfinished', 'completed': False}]}))

    async with serve(server, '127.0.0.1', 0) as listener:
        session = WhisperLiveRecognition(f'ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}')
        await session.push_audio(np.zeros(480, np.int16))
        assert await session.finish('unused') == 'yes yes'
        await session.close()


@pytest.mark.parametrize('segment_count', [12, 500])
async def test_final_update_preserves_full_server_segment_history(segment_count):
    segments = [
        {'start': f'{i * .1:.3f}', 'end': f'{(i + 1) * .1:.3f}',
         'text': f'word{i}', 'completed': True}
        for i in range(segment_count)
    ]
    options_seen = []

    async def server(ws):
        options = json.loads(await ws.recv())
        options_seen.append(options)
        uid = options['uid']
        await ws.send(json.dumps({'uid': uid, 'message': 'SERVER_READY'}))
        await ws.recv()
        assert await ws.recv() == b'END_OF_AUDIO'
        # Pinned upstream prepare_segments sends only this trailing history,
        # even when finish_stream commits all these segments in one inference.
        history = options.get('send_last_n_segments', 10)
        await ws.send(json.dumps({'uid': uid, 'segments': segments[-history:]}))

    async with serve(server, '127.0.0.1', 0) as listener:
        session = WhisperLiveRecognition(f'ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}')
        await session.push_audio(np.zeros(480, np.int16))
        assert await session.finish('unused') == ' '.join(s['text'] for s in segments)
        await session.close()
    assert options_seen[0]['send_last_n_segments'] == 500


async def test_flush_timeout_discards_already_committed_text():
    async def server(ws):
        uid = json.loads(await ws.recv())['uid']
        await ws.send(json.dumps({'uid': uid, 'message': 'SERVER_READY'}))
        await ws.recv()
        await ws.send(json.dumps({'uid': uid, 'segments': [
            {'start': '0', 'end': '1', 'text': 'incomplete request', 'completed': True}]}))
        await ws.wait_closed()

    async with serve(server, '127.0.0.1', 0) as listener:
        session = WhisperLiveRecognition(f'ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}', timeout=.05)
        await session.push_audio(np.zeros(480, np.int16))
        with pytest.raises(TimeoutError):
            await session.finish('unused')
        assert session._reader.done()


def test_route_wires_opt_in_factory_and_rejects_other_rates(monkeypatch, tmp_path):
    from hermes_converse import route, speech, synth
    from hermes_converse.named import DeviceStore
    from hermes_converse.settings import load_settings

    monkeypatch.setattr(speech, 'stt_model_override', lambda: 'existing-groq-model')
    monkeypatch.setattr(speech, 'load_tts_config', lambda: {})
    monkeypatch.setattr(speech, 'tts_text_cap', lambda config: 100)
    monkeypatch.setattr(synth, 'resolve_synthesizer', lambda config: object())
    monkeypatch.setattr(synth, 'resample_synth', lambda obj, rate: obj)
    devices = DeviceStore(tmp_path / 'devices.db')
    settings = load_settings({'recognition_backend': 'whisperlive', 'whisperlive_model': 'tiny'}.get)
    _, _, session = route._resolve_session(settings, 16000, 24000, 0, 'Test', devices)
    assert isinstance(session._recognition_factory(), WhisperLiveRecognition)
    assert session._recognition_factory().model == 'tiny'
    with pytest.raises(ValueError, match='16000'):
        route._resolve_session(settings, 24000, 24000, 0, 'Test', devices)
    _, _, session = route._resolve_session(load_settings({}.get), 24000, 24000, 0, 'Test', devices)
    assert session._recognition_factory is None

async def test_capture_cap_split_restarts_and_replays_retained_prefix():
    from hermes_converse.loop import ConverseSession

    adapters = []

    class Adapter:
        def __init__(self):
            self.frames = []
            self.closed = False
            self.finished = False
            adapters.append(self)

        async def push_audio(self, pcm):
            self.frames.append(pcm.copy())

        async def finish(self, path):
            self.finished = True
            return 'retained prefix'

        async def close(self):
            self.closed = True

    session = ConverseSession(np, vad_model='energy', recognition_factory=Adapter)
    session._max_blocks = 3
    session._endpointing = False
    session._pre_roll.append(np.full(session._block, 123, np.int16))
    session.stream.feed(np.full(session._block * 3, 456, np.int16).tobytes())
    original_take = session._take

    def take(capture, blocks, wake, decide=True):
        result = original_take(capture, blocks, wake, decide)
        capture.split = 1
        return result

    session._take = take
    text, _ = await session._capture_and_transcribe()
    assert text == 'retained prefix'
    assert len(adapters) == 2 and all(a.closed for a in adapters)
    assert not adapters[0].finished and adapters[1].finished
    assert len(adapters[1].frames) == 1
    np.testing.assert_array_equal(adapters[1].frames[0], np.full(session._block, 123, np.int16))
    assert session.stream.ready_blocks(session._block)
