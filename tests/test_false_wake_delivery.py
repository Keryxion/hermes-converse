"""Native tool-thread delivery and accepted-writer shutdown controls; synthetic audio only."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
import pytest
from hermes_converse import _server_recording as recording
from tests import test_false_wake as original_test
from tests.test_false_wake import den, heard, wake
from tests.test_recording_privacy import configure

@pytest.mark.parametrize('workers', [1, 2])
async def test_awaited_report_admits_before_close_and_drains_pending_write(den, tmp_path, monkeypatch, record_property, workers):
    configure(monkeypatch, tmp_path)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=workers + 1))  # one worker runs the tool awaiting index commit
    trace = []
    def mark(event, **values):
        trace.append(dict(event=event, monotonic_ns=time.monotonic_ns(), unix_ns=time.time_ns(),
                          thread=threading.get_ident(), **values))
    make_handlers = original_test.make_handlers
    def handlers(hub):
        result = make_handlers(hub); report = result['report_false_wake']
        async def tool(args):
            value = await report(args); mark('tool_worker_return', result=value); return value
        result['report_false_wake'] = tool
        return result
    monkeypatch.setattr(original_test, 'make_handlers', handlers)
    recorder = recording.ServerRecording(den.session)
    enqueue = recorder._record
    def accepted(item):
        frame = item.get("frame", {}) if isinstance(item, dict) else {}
        if frame.get('type') == 'false_wake':
            queue = recorder._queue
            before = queue.qsize() if queue is not None else None
            result = enqueue(item)
            assert queue is not None and recorder._queue is queue
            assert queue.qsize() == before + 1
            mark('loop_admitted', queue_size=queue.qsize())
            return result
        else:
            return enqueue(item)
    monkeypatch.setattr(recorder, '_record', accepted)
    write_entered, release_write = asyncio.Event(), threading.Event()
    write = recorder._write_if_armed
    def delayed(operation, *args):
        is_label = bool(operation.__name__ == "mirror_report" and args and isinstance(args[0], dict)
                        and args[0].get('frame', {}).get('type') == 'false_wake')
        if is_label:
            mark('writer_started'); loop.call_soon_threadsafe(write_entered.set)
            if not release_write.wait(3): raise TimeoutError('synthetic writer checkpoint')
        result = write(operation, *args)
        if is_label: mark('writer_finished', accepted=bool(result))
        return result
    monkeypatch.setattr(recorder, '_write_if_armed', delayed)
    den.session.start()
    try:
        wake(den.session)
        await heard(den.session, recorder.audio)
        await heard(den.session, recorder.audio)
        den.session.begin_turn('t2', tts_stop=threading.Event(), on_interrupt=lambda run: None)
        assert await den.report(reason='television') == 'ok'
        mark('awaited_tool_result')
        await asyncio.wait_for(write_entered.wait(), 2)
        assert not any(item['event'] == 'writer_finished' for item in trace)
        den.session.stop(); recorder.close(); mark('recorder_closed')
        release_write.set(); await asyncio.wait_for(recorder.wait_closed(), 3)
        await asyncio.wait_for(den.session._worker, 2)
        paths = list(recording.ROOT.glob('input-*.jsonl'))
        assert len(paths) == 1
        rows = [json.loads(line) for line in paths[0].read_text().splitlines()]
        frames = [row['frame'] for row in rows if row['event'] == 'diagnostic']
        captures = [frame for frame in frames if frame['type'] == 'capture_started']
        assert len(captures) == 2 and captures[0]['wake'] and not captures[1]['wake']
        assert [frame for frame in frames if frame['type'] == 'false_wake'] == [dict(
            type='false_wake', capture_id=captures[0]['capture_id'], claim_id='w1', wake_word='Hey Arya',
            turn_id='t2', device_name='Den', conversation_id='den', reason='television')]
        events = [item['event'] for item in trace]
        assert events.index('loop_admitted') < events.index('awaited_tool_result')
        assert events.index('recorder_closed') < events.index('writer_finished')
        assert rows[-1]['event'] == 'recording_ended' and rows[-1]['reason'] == 'disconnected'
        assert paths[0].with_suffix('.wav').exists()
        assert den.turn.standby and den.turn.exclusive
        record_property('trace', json.dumps(trace))
        record_property('all_files', json.dumps([dict(path=str(path), mtime_ns=path.stat().st_mtime_ns,
                                                     size=path.stat().st_size) for path in recording.ROOT.iterdir()]))
        record_property('boundary_rows', json.dumps([row for row in rows if row['event'] in (
            'recording_started', 'recording_ended') or row.get('frame', {}).get('type') in (
                'capture_started', 'capture_finished', 'false_wake')]))
    finally:
        release_write.set(); den.session.stop(); recorder.close()
        await asyncio.wait_for(recorder.wait_closed(), 3)
        await asyncio.wait_for(den.session._worker, 2)

async def test_missing_label_keeps_original_failure_and_reports_delivery_checkpoints(den, tmp_path, monkeypatch, record_property):
    # A controlled writer omission tests the assertion's evidence, not a claimed CI cause.
    write = recording._ConversationFiles.mirror_report
    def omit_label(files, item):
        if isinstance(item, dict) and item.get('frame', {}).get('type') == 'false_wake':
            return True
        return write(files, item)
    monkeypatch.setattr(recording._ConversationFiles, 'mirror_report', omit_label)
    private = 'PRIVATE_TRANSCRIPT_SENTINEL'
    den.session._transcribe = lambda path: private
    captured = []
    context = original_test._label_failure_evidence
    def capture_context(receipts):
        evidence = context(receipts); captured.append(evidence); return evidence
    monkeypatch.setattr(original_test, '_label_failure_evidence', capture_context)
    with pytest.raises(AssertionError) as missing:
        await original_test.test_the_report_names_the_wake_capture_even_from_a_follow_up(den, tmp_path, monkeypatch)
    assert len(captured) == 1
    evidence = json.loads(captured[0])
    assert isinstance(evidence, dict)
    assert 'diagnostic_callback' in str(missing.value) and 'all_jsonl' in str(missing.value)
    delivery = evidence['delivery']
    admitted = next(row for row in delivery if row['point'] == 'diagnostic_callback')
    receipt = next(row for row in delivery if row['point'] == 'writer')
    assert admitted['queue_open'] and admitted['still_open']
    assert admitted['queue_after'] == admitted['queue_before'] + 1
    assert receipt['returned'] is True and receipt['events_before'] == receipt['events_after']
    assert not receipt['capture_closed'] and not receipt['turn_closed']
    assert receipt['stem_before'] == receipt['stem_after']
    assert len(evidence['all_jsonl']) == 1
    boundaries = evidence['all_jsonl'][0]['boundaries']
    assert sum(row.get('frame', {}).get('type') == 'capture_started' for row in boundaries) == 2
    assert not any(row.get('frame', {}).get('type') == 'false_wake' for row in boundaries)
    assert boundaries[-1]['event'] == 'recording_ended' and boundaries[-1]['reason'] == 'disconnected'
    assert private not in json.dumps(evidence) and private not in str(missing.value)
    record_property('controlled_original_assertion_failure', json.dumps(evidence))
