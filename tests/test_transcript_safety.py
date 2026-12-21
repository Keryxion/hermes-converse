import asyncio
import pytest
from hermes_converse import loop as cl, speech
from tests.test_loop import _Ids, _run_driver
from tests.test_loop import _FakeConverseSession

class Session(_FakeConverseSession):
    def begin_turn(self, turn_id=None, *, tts_stop=None, on_interrupt=None):
        super().begin_turn(turn_id)
        self.stop, self.interrupt = tts_stop, on_interrupt

class Synth:
    sample_rate = 24000
    def synth(self, text):
        yield bytes(960)

async def until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(.001)

async def test_resume_waits_for_pending_user_id():
    frames, control = [], {}
    release, emitted, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    class Ids(_Ids):
        async def user_message(self, *args):
            await release.wait()
            return 'user-id', 'question'
    async def run(text, on_delta, **kwargs):
        on_delta('Visible prepared reply before storage is available.')
        emitted.set()
        await finish.wait()
        return 'Visible prepared reply before storage is available.', None
    async def send(frame): frames.append(frame)
    task = asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']), synth=Synth(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=send, send_bytes=lambda data: asyncio.sleep(0), run_turn=run,
        history=[], transcripts=True, message_ids=Ids(), tail_fallback=0, control=control))
    resume = None
    try:
        await asyncio.wait_for(emitted.wait(), 2)
        resume = asyncio.create_task(control['resume'](True))
        await asyncio.sleep(.03)
        assert not [f for f in frames if f.get('role') == 'assistant'], frames
        release.set()
        await asyncio.wait_for(resume, 2)
        user = next(i for i,f in enumerate(frames) if f.get('role') == 'user')
        snapshot = next(i for i,f in enumerate(frames) if f.get('replay'))
        assert frames[user]['message_id'] == 'user-id' and user < snapshot
    finally:
        release.set(); finish.set()
        if resume is not None: await asyncio.gather(resume, return_exceptions=True)
        await asyncio.wait_for(task, 2)

@pytest.mark.parametrize('text', ['Use x < y', 'Print a literal <', 'Use <thi', 'Use </thi', 'A literal <reason', '```python\nx = 1 <\n```'])
def test_literal_text_remains_verbatim(text):
    frames = _run_driver(Session(['question']), [], [text], transcripts=True, message_ids=_Ids(), synth=Synth())
    actual = ''.join(f['text'] for f in frames if isinstance(f, dict) and f.get('role') == 'assistant')
    assert actual == text

def test_attribute_reasoning_keeps_state_across_flush():
    c = speech.sentence_chunker()
    out = c.feed('Visible prefix. <reasoning mode="private">secret first half')
    out += speech.flush_sentences(c)
    out += c.feed('secret continuation</reasoning> Visible suffix.')
    out += speech.flush_sentences(c)
    assert 'secret' not in ''.join(out), out

async def test_reconnect_snapshot_does_not_finish_after_turn_done():
    frames, control = [], {}
    entered, release, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def run(text, on_delta, **kwargs):
        on_delta('Prepared reply that is complete enough to be sent.')
        await finish.wait()
        return 'Prepared reply that is complete enough to be sent.', None
    async def send(frame):
        if frame.get('replay'):
            entered.set()
            await release.wait()
        frames.append(frame)
    task = asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']), synth=Synth(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=send, send_bytes=lambda data: asyncio.sleep(0), run_turn=run,
        history=[], transcripts=True, message_ids=_Ids(), tail_fallback=0, control=control))
    resume = None
    try:
        await until(lambda: any(f.get('role') == 'assistant' for f in frames))
        resume = asyncio.create_task(control['resume'](True))
        await asyncio.wait_for(entered.wait(), 2)
        finish.set()
        await asyncio.sleep(.03)
        assert not any(f['type'] == 'turn_done' for f in frames)
        release.set()
        await asyncio.wait_for(resume, 2)
        await asyncio.wait_for(task, 2)
        done = next(i for i,f in enumerate(frames) if f['type'] == 'turn_done')
        assert not frames[done+1:], frames[done+1:]
    finally:
        release.set(); finish.set(); task.cancel()
        if resume is not None: resume.cancel()
        await asyncio.gather(task, *([resume] if resume else []), return_exceptions=True)

async def test_attribute_reasoning_idle_flush_actual_driver(monkeypatch):
    frames, release, emitted = [], asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(cl, 'IDLE_POLL_SECONDS', .005)
    monkeypatch.setattr(cl, 'IDLE_POLLS_TO_FLUSH', 1)
    async def run(text, on_delta, **kwargs):
        on_delta('Visible prefix. <reasoning mode="private">secret first half')
        emitted.set()
        await release.wait()
        on_delta('secret continuation</reasoning> Visible suffix.')
        return 'Visible prefix. Visible suffix.', None
    async def send(frame): frames.append(frame)
    task=asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']), synth=Synth(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=send, send_bytes=lambda data: asyncio.sleep(0), run_turn=run,
        history=[], transcripts=True, message_ids=_Ids(), tail_fallback=0))
    try:
        await asyncio.wait_for(emitted.wait(),2)
        await asyncio.sleep(.04)
        release.set()
        await asyncio.wait_for(task,2)
        text=''.join(f.get('text','') for f in frames if f.get('role')=='assistant')
        assert 'secret' not in text, text
    finally:
        release.set(); task.cancel(); await asyncio.gather(task,return_exceptions=True)


def test_known_reasoning_markers_remain_reserved_even_inside_code():
    text = '```xml\n<thinking>private example</thinking>\n```'
    assert speech.display_text(text) == '```xml\n\n```'

@pytest.mark.parametrize('tag', ['thinking', 'reasoning', '思考', 'mm:think', 'REASONING_SCRATCHPAD'])
@pytest.mark.parametrize('split', [1, 4, 9])
def test_private_grammar_survives_partial_attribute_tags_and_aside_flush(tag, split):
    text = '<' + tag + ' mode="private">hidden text</' + tag + '>'
    c = speech.sentence_chunker()
    out = c.feed('Visible prefix. ' + text[:split])
    out += speech.flush_sentences(c)  # idle or Aside boundary, not EOF
    out += c.feed(text[split:] + ' Visible suffix.')
    out += speech.flush_sentences(c, final=True)
    assert ''.join(out) == 'Visible prefix.  Visible suffix.'
    assert speech.display_text('Before <' + tag + ' mode="private">hidden') == 'Before '

@pytest.mark.parametrize('tail', ['<', '<thi', '</thi', '<reason'])
def test_completed_replay_keeps_ordinary_partial_tag_tails(tail):
    from hermes_converse.catchup import replay_frames
    from tests.test_catchup import row
    text = 'Ordinary tail ' + tail
    frames = replay_frames([row(1,'user','question',platform_message_id='turn'), row(2,'assistant',text)],None)
    assert frames[-1]['text'] == text

async def test_stale_resume_rechecks_turn_after_waiting_for_lock(monkeypatch):
    turns, frames, control = [], [], {}
    real_turn = cl._Turn
    class Turn(real_turn):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            turns.append(self)
    monkeypatch.setattr(cl, '_Turn', Turn)
    finish = asyncio.Event()
    async def run(text, on_delta, **kwargs):
        on_delta('Prepared reply long enough to show.')
        await finish.wait()
        return 'Prepared reply long enough to show.', None
    terminal_entered, terminal_release = asyncio.Event(), asyncio.Event()
    async def send(frame):
        if frame.get('type')=='turn_done':
            terminal_entered.set()
            await terminal_release.wait()
        frames.append(frame)
    task=asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']), synth=Synth(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=send, send_bytes=lambda data: asyncio.sleep(0), run_turn=run,
        history=[], transcripts=True, message_ids=_Ids(), tail_fallback=0, control=control))
    resume = None
    try:
        await until(lambda: any(f.get('role')=='assistant' for f in frames))
        lock=turns[0].transcript_lock
        finish.set()
        await asyncio.wait_for(terminal_entered.wait(), 2)  # terminal owns the lock; queued resume will be stale
        resume=asyncio.create_task(control['resume'](True))
        await until(lambda: bool(lock._waiters))
        terminal_release.set()
        await asyncio.wait_for(task,2)
        count=len(frames)
        await asyncio.wait_for(resume,2)
        assert len(frames)==count
        assert frames[-1]['type']=='turn_done'
        assert not any(f.get('replay') for f in frames)
    finally:
        terminal_release.set(); finish.set(); task.cancel()
        if resume is not None: resume.cancel()
        await asyncio.gather(task,*([resume] if resume else []),return_exceptions=True)

@pytest.mark.parametrize('tag', ['reasoning', '思考', 'mm:think'])
@pytest.mark.parametrize('boundary', ['idle', 'aside', 'reconnect'])
async def test_private_attribute_state_survives_driver_boundaries(monkeypatch, tag, boundary):
    frames, control, spoken = [], {}, []
    release, emitted = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(cl, 'IDLE_POLL_SECONDS', .005)
    monkeypatch.setattr(cl, 'IDLE_POLLS_TO_FLUSH', 1)
    class RecordingSynth(Synth):
        def synth(self, text):
            spoken.append(text)
            yield bytes(960)
    async def run(text, on_delta, **kwargs):
        on_delta('Visible prefix. <' + tag[:2])
        if boundary != 'reconnect':
            on_delta(tag[2:] + ' mode="private">hidden first half')
        if boundary == 'aside':
            on_delta(cl.Aside('Private approval question?'))
        emitted.set()
        await release.wait()
        if boundary == 'reconnect':
            on_delta(tag[2:] + ' mode="private">hidden first half')
        on_delta('hidden continuation</' + tag + '> Visible suffix.')
        return 'Visible prefix.  Visible suffix.', None
    async def send(frame): frames.append(frame)
    task=asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']), synth=RecordingSynth(), cap=4000,
        loop=asyncio.get_running_loop(), send_json=send, send_bytes=lambda data: asyncio.sleep(0),
        run_turn=run, history=[], transcripts=True, message_ids=_Ids(), tail_fallback=0, control=control))
    try:
        await asyncio.wait_for(emitted.wait(),2)
        await asyncio.sleep(.03)
        if boundary == 'reconnect':
            await control['resume'](True)
        release.set()
        await asyncio.wait_for(task,2)
        text=''
        for f in frames:
            if f.get('role')=='assistant':
                text=f['text'] if f.get('replay') else text+f['text']
        assert text=='Visible prefix.  Visible suffix.'
        assert all('hidden' not in f.get('text','') and 'Private' not in f.get('text','') for f in frames)
        assert not any('hidden' in text for text in spoken)
        if boundary == 'aside':
            assert any('Private approval' in text for text in spoken)
    finally:
        release.set(); task.cancel(); await asyncio.gather(task,return_exceptions=True)

@pytest.mark.parametrize('tail', ['<thinking', '<reasoning mode="private"', '<思考', '<mm:think>', '<thinking>hidden'])
def test_true_eof_never_releases_recognized_unfinished_private_blocks(tail):
    text = 'Visible prefix. ' + tail
    assert speech.display_text(text) == 'Visible prefix. '
    c = speech.sentence_chunker()
    out = c.feed(text[:18]) + c.feed(text[18:])
    out += speech.flush_sentences(c, final=True)
    assert ''.join(out) == 'Visible prefix. '
