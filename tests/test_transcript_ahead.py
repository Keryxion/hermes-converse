"""Prepared readable text must not wait behind synthesis or paced PCM."""
import asyncio
import pytest
from hermes_converse import loop as cl, speech
from tests.test_loop import _FakeConverseSession, _Ids

PREFIX = "First **prepared** paragraph with [details](https://example.org).\n\n"
SUFFIX = "- Second prepared item remains readable after an interruption."

async def until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0.001)

class Session(_FakeConverseSession):
    def begin_turn(self, turn_id=None, *, tts_stop=None, on_interrupt=None):
        super().begin_turn(turn_id)
        self.stop, self.interrupt = tts_stop, on_interrupt

class Synth:
    sample_rate = 24000
    def synth(self, text):
        yield bytes(960)

def assistant(frames, *, live=True):
    return [f for f in frames if f.get("role") == "assistant" and (not live or not f.get("replay"))]

@pytest.mark.parametrize("blocked", ["synthesis", "pacing"])
async def test_prepared_text_arrives_while_audio_is_gated_and_survives_interrupt(monkeypatch, blocked):
    frames, audio, driver = [], [], []
    gate, entered, add_suffix, generated = (asyncio.Event() for _ in range(4))
    session = Session(["question"])
    real_call, real_sleep = asyncio.to_thread, asyncio.sleep
    async def to_thread(fn, *args, **kwargs):
        if blocked == "synthesis" and fn is next and not entered.is_set():
            entered.set()
            await gate.wait()
        return await real_call(fn, *args, **kwargs)
    async def sleep(seconds):
        if blocked == "pacing" and driver and asyncio.current_task() is driver[0] and seconds > 0:
            entered.set()
            await gate.wait()
        await real_sleep(seconds)
    monkeypatch.setattr(cl.asyncio, "to_thread", to_thread)
    monkeypatch.setattr(cl.asyncio, "sleep", sleep)
    monkeypatch.setattr(cl, "MAX_AUDIO_LEAD_SECONDS", 0.1)
    class LongSynth(Synth):
        def synth(self, text):
            yield bytes(96000) if blocked == "pacing" else bytes(960)
    async def run(text, on_delta, **kwargs):
        on_delta(PREFIX)
        await add_suffix.wait()
        on_delta(SUFFIX)
        generated.set()
        return PREFIX + SUFFIX, None
    async def send(frame):
        frames.append(frame)
    async def send_audio(data):
        audio.append(data)
    task = asyncio.create_task(cl.drive_converse_turns(
        session=session, synth=LongSynth(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=send, send_bytes=send_audio, run_turn=run, history=[],
        transcripts=True, message_ids=_Ids(), tail_fallback=0))
    driver.append(task)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        add_suffix.set()
        await asyncio.wait_for(generated.wait(), 2)
        await until(lambda: "".join(f["text"] for f in assistant(frames)) == PREFIX + SUFFIX)
        assert not gate.is_set()
        assert frames.index(next(f for f in frames if f.get("role") == "user")) < frames.index(assistant(frames)[0])
        session.stop.set()
        session.interrupt(True)
        gate.set()
        await asyncio.wait_for(task, 2)
        cut = next(i for i, f in enumerate(frames) if f["type"] == "interrupted")
        assert [f["type"] for f in frames[cut:]] == ["interrupted", "turn_done"]
        assert "".join(f["text"] for f in assistant(frames)) == PREFIX + SUFFIX
        assert not any(f.get("message_id") for f in assistant(frames))
    finally:
        gate.set(); add_suffix.set(); task.cancel()
        await asyncio.gather(task, return_exceptions=True)

async def test_replay_during_slow_synthesis_has_no_duplicate_text_or_old_audio(monkeypatch):
    frames, audio, spoken = [], [], []
    gate, entered, finish = (asyncio.Event() for _ in range(3))
    control = {}
    real_call = asyncio.to_thread
    async def to_thread(fn, *args, **kwargs):
        if fn is next and not entered.is_set():
            entered.set()
            await gate.wait()
        return await real_call(fn, *args, **kwargs)
    monkeypatch.setattr(cl.asyncio, "to_thread", to_thread)
    class MarkedSynth(Synth):
        def synth(self, text):
            spoken.append(text)
            yield (b"y" if "Fresh" in text else b"x") * 960
    async def run(text, on_delta, **kwargs):
        on_delta(PREFIX)
        on_delta(cl.Aside("Private approval question?"))
        on_delta(SUFFIX)
        await finish.wait()
        on_delta("\n\nFresh text after reconnect.")
        return PREFIX + SUFFIX + "\n\nFresh text after reconnect.", None
    async def send(frame): frames.append(frame)
    async def send_audio(data): audio.append(data)
    task = asyncio.create_task(cl.drive_converse_turns(
        session=Session(["question"]), synth=MarkedSynth(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=send, send_bytes=send_audio, run_turn=run, history=[],
        transcripts=True, message_ids=_Ids(), tail_fallback=0, control=control))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await until(lambda: "".join(f["text"] for f in assistant(frames)) == PREFIX + SUFFIX)
        await control["resume"](True)
        snapshot = next(f for f in frames if f.get("replay"))
        assert snapshot["text"] == PREFIX + SUFFIX
        assert "message_id" not in snapshot
        replay_at = frames.index(snapshot)
        gate.set(); finish.set()
        await asyncio.wait_for(task, 3)
        live = assistant(frames[replay_at + 1:])
        assert "".join(f["text"] for f in live) == "\n\nFresh text after reconnect."
        assert live[-1]["text"] == "" and live[-1]["message_id"] == "m-2"
        assert audio == [b"y" * 960]
        assert all("Private" not in f.get("text", "") for f in frames)
    finally:
        gate.set(); finish.set(); task.cancel()
        await asyncio.gather(task, return_exceptions=True)

@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("transient", [False, True])
async def test_private_content_silence_and_opt_out(monkeypatch, enabled, transient):
    from tests.test_loop import _run_driver
    parts = ["<thi", "nking>secret reasoning.\n\n", "</thinking>", PREFIX,
             cl.Aside("Private approval question?"), cl.Tone("confirm"), SUFFIX]
    if transient:
        item, replies = cl.ConversationOutput(PREFIX + SUFFIX, "say", transient=True), []
    else:
        item, replies = "question", [parts]
    # _run_driver is synchronous; run its event loop outside this test's loop.
    frames = await asyncio.to_thread(_run_driver, Session([item]), [], replies,
                                    transcripts=enabled, message_ids=_Ids(), synth=Synth())
    records = [f for f in frames if isinstance(f, dict) and f.get("role") == "assistant"]
    assert "".join(f["text"] for f in records) == (PREFIX + SUFFIX if enabled and not transient else "")
    assert all("secret" not in f.get("text", "") and "Private" not in f.get("text", "") for f in frames if isinstance(f, dict))
    silent = await asyncio.to_thread(_run_driver, Session(["silent"]), [], [["[SI", "LENT]"]],
                                    transcripts=enabled, message_ids=_Ids(), synth=Synth())
    assert not [f for f in silent if isinstance(f, dict) and f.get("role") == "assistant"]

async def test_concurrent_audio_and_preparation_wait_for_user_id(monkeypatch):
    frames, release = [], asyncio.Event()
    class Ids(_Ids):
        async def user_message(self, *args):
            await release.wait()
            return "m-user", "question"
    async def run(text, on_delta, **kwargs):
        on_delta(PREFIX + SUFFIX)
        return PREFIX + SUFFIX, None
    async def send(frame): frames.append(frame)
    task = asyncio.create_task(cl.drive_converse_turns(
        session=Session(["question"]), synth=Synth(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=send, send_bytes=lambda data: asyncio.sleep(0), run_turn=run, history=[],
        transcripts=True, message_ids=Ids(), tail_fallback=0))
    try:
        await until(lambda: any(f["type"] == "thinking" for f in frames))
        await asyncio.sleep(0.03)
        assert not assistant(frames)
        release.set()
        await asyncio.wait_for(task, 2)
        transcript = [f for f in frames if f["type"] == "transcript"]
        assert transcript[0]["role"] == "user" and transcript[0]["message_id"] == "m-user"
        assert "".join(f["text"] for f in transcript[1:]) == PREFIX + SUFFIX
    finally:
        release.set(); task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_synthesis_failure_joins_preparation_before_terminal_frames():
    frames = []
    class Broken(Synth):
        def synth(self, text):
            raise RuntimeError("private provider failure")
            yield b""
    async def run(text, on_delta, **kwargs):
        on_delta(PREFIX + SUFFIX)
        return PREFIX + SUFFIX, None
    async def send(frame): frames.append(frame)
    await asyncio.wait_for(cl.drive_converse_turns(
        session=Session(["question"]), synth=Broken(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=send, send_bytes=lambda data: asyncio.sleep(0), run_turn=run, history=[],
        transcripts=True, message_ids=_Ids(), tail_fallback=0), 2)
    end = next(i for i, f in enumerate(frames) if f["type"] == "error")
    assert [f["type"] for f in frames[end:]] == ["error", "turn_done"]
    assert not any(f.get("message_id") for f in assistant(frames))
    assert all("private provider failure" not in f.get("text", "") for f in frames)
    assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and
                getattr(t.get_coro(), "__name__", "") in ("_prepare_reply", "_produce_speech")]


def test_completed_replay_hides_internal_blocks_and_retains_formatting():
    from hermes_converse.catchup import replay_frames
    from tests.test_catchup import row
    frames = replay_frames([row(1, "user", "question", platform_message_id="turn"),
                           row(2, "assistant", "<thinking>secret</thinking>" + PREFIX + SUFFIX)], None)
    assert frames[-1]["text"] == PREFIX + SUFFIX
    assert frames[-1]["replay"] and frames[-1]["message_id"] == "2"


async def test_first_piece_and_replay_preserve_leading_indentation():
    frames, control, release = [], {}, asyncio.Event()
    reply = "  **Indented** prepared reply.\n\n  - Keep these spaces."
    async def run(text, on_delta, **kwargs):
        on_delta(reply)
        await release.wait()
        return reply, None
    async def send(frame): frames.append(frame)
    task = asyncio.create_task(cl.drive_converse_turns(
        session=Session(["question"]), synth=Synth(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=send, send_bytes=lambda data: asyncio.sleep(0), run_turn=run, history=[],
        transcripts=True, message_ids=_Ids(), tail_fallback=0, control=control))
    try:
        await until(lambda: "".join(f["text"] for f in assistant(frames)) == reply)
        await control["resume"](True)
        assert next(f for f in frames if f.get("replay"))["text"] == reply
        release.set()
        await asyncio.wait_for(task, 2)
    finally:
        release.set(); task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_reconnect_serializes_snapshot_with_a_suspended_live_append():
    frames, control = [], {}
    entered, release_send, finish = (asyncio.Event() for _ in range(3))
    reply = PREFIX + SUFFIX
    async def run(text, on_delta, **kwargs):
        on_delta(reply)
        await finish.wait()
        return reply, None
    async def send(frame):
        if frame.get('role') == 'assistant' and not frame.get('replay') and frame.get('text') and not entered.is_set():
            entered.set()
            await release_send.wait()
        frames.append(frame)
    task = asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']), synth=Synth(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=send, send_bytes=lambda data: asyncio.sleep(0), run_turn=run, history=[],
        transcripts=True, message_ids=_Ids(), tail_fallback=0, control=control))
    resume = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        resume = asyncio.create_task(control['resume'](True))
        await asyncio.sleep(0)
        assert not resume.done()
        release_send.set()
        await asyncio.wait_for(resume, 2)
        snapshot = next(f for f in frames if f.get('replay'))
        assert snapshot['text'] == reply
        cut = frames.index(snapshot)
        finish.set()
        await asyncio.wait_for(task, 2)
        assert [f['text'] for f in assistant(frames[cut + 1:])] == ['']
    finally:
        release_send.set(); finish.set(); task.cancel()
        if resume is not None: resume.cancel()
        await asyncio.gather(task, *([resume] if resume is not None else []), return_exceptions=True)


async def test_abandoning_driver_cleans_up_text_preparation_during_slow_tts(monkeypatch):
    entered, gate = asyncio.Event(), asyncio.Event()
    real_call = asyncio.to_thread
    async def to_thread(fn, *args, **kwargs):
        if fn is next:
            entered.set()
            await gate.wait()
        return await real_call(fn, *args, **kwargs)
    monkeypatch.setattr(cl.asyncio, 'to_thread', to_thread)
    async def run(text, on_delta, **kwargs):
        on_delta(PREFIX + SUFFIX)
        return PREFIX + SUFFIX, None
    task = asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']), synth=Synth(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=lambda frame: asyncio.sleep(0), send_bytes=lambda data: asyncio.sleep(0), run_turn=run,
        history=[], transcripts=True, message_ids=_Ids(), tail_fallback=0))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and
                    getattr(t.get_coro(), '__name__', '') in ('_prepare_reply', '_produce_speech')]
    finally:
        gate.set(); task.cancel()
        await asyncio.gather(task, return_exceptions=True)



def test_display_filter_preserves_ordinary_code_and_markdown_verbatim():
    text = ('  **Heading**\n\n```python\nvalue = "<tag>"\nprint(value)\n```\n\n'
            '- [Details](https://example.org)  \n  indented continuation\n')
    assert speech.display_text(text) == text
    from tests.test_loop import _run_driver
    frames = _run_driver(Session(['code']), [], [text], transcripts=True, message_ids=_Ids(), synth=Synth())
    assert ''.join(f['text'] for f in frames if isinstance(f, dict) and f.get('role') == 'assistant') == text


async def test_whitespace_before_first_reply_does_not_discard_aside_or_tone():
    from tests.test_loop import _run_driver, _EchoSynth, _spoken_bytes
    parts = ['\n\n', cl.Tone('confirm'), cl.Aside('Private approval question?'),
             '  **Visible reply.**']
    frames = await asyncio.to_thread(_run_driver, Session(['question']), [], [parts],
                                    transcripts=True, message_ids=_Ids(), synth=_EchoSynth())
    records = [f for f in frames if isinstance(f, dict) and f.get('role') == 'assistant']
    assert ''.join(f['text'] for f in records) == '\n\n  **Visible reply.**'
    assert _spoken_bytes(frames).startswith(cl.tone_pcm('confirm', 24000) + b'Private approval question?')
    assert _spoken_bytes(frames).endswith(b'Visible reply.')
    assert 'Private' not in ''.join(f['text'] for f in records)


@pytest.mark.parametrize("partial", [False, True])
async def test_reasoning_split_before_reconnect_is_absent_from_snapshot_and_live_text(partial):
    frames, control = [], {}
    entered, release = asyncio.Event(), asyncio.Event()
    async def run(text, on_delta, **kwargs):
        on_delta('<thi')
        if not partial:
            on_delta('nking>secret that must not be replayed')
        entered.set()
        await release.wait()
        if partial:
            on_delta('nking>secret that must not be replayed')
        on_delta('</thinking>')
        on_delta(PREFIX + SUFFIX)
        return PREFIX + SUFFIX, None
    async def send(frame): frames.append(frame)
    task = asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']), synth=Synth(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=send, send_bytes=lambda data: asyncio.sleep(0), run_turn=run, history=[],
        transcripts=True, message_ids=_Ids(), tail_fallback=0, control=control))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await control['resume'](True)
        assert not assistant(frames, live=False)
        release.set()
        await asyncio.wait_for(task, 2)
        assert ''.join(f['text'] for f in assistant(frames)) == PREFIX + SUFFIX
        assert all('secret' not in f.get('text', '') and 'thinking>' not in f.get('text', '') for f in frames)
    finally:
        release.set(); task.cancel()
        await asyncio.gather(task, return_exceptions=True)



def test_idle_sentence_flush_does_not_reset_reasoning_filter_state():
    chunker = speech.sentence_chunker()
    visible = chunker.feed('Visible prefix <thinking>secret')
    visible += speech.flush_sentences(chunker)
    visible += chunker.feed('still secret</thinking> visible suffix.')
    visible += speech.flush_sentences(chunker)
    assert ''.join(visible) == 'Visible prefix  visible suffix.'



async def test_partial_silent_marker_is_hidden_during_idle_and_reconnect(monkeypatch):
    frames, control, release = [], {}, asyncio.Event()
    monkeypatch.setattr(cl, 'IDLE_POLL_SECONDS', 0.005)
    monkeypatch.setattr(cl, 'IDLE_POLLS_TO_FLUSH', 1)
    async def run(text, on_delta, **kwargs):
        on_delta('[SI')
        await release.wait()
        on_delta('LENT]')
        return '[SILENT]', None
    async def send(frame): frames.append(frame)
    task = asyncio.create_task(cl.drive_converse_turns(
        session=Session(['question']), synth=Synth(), cap=4000, loop=asyncio.get_running_loop(),
        send_json=send, send_bytes=lambda data: asyncio.sleep(0), run_turn=run, history=[],
        transcripts=True, message_ids=_Ids(), tail_fallback=0, control=control))
    try:
        await until(lambda: any(f['type'] == 'thinking' for f in frames))
        await asyncio.sleep(0.03)  # enough idle polls to flush ordinary text
        await control['resume'](True)
        assert not assistant(frames, live=False)
        release.set()
        await asyncio.wait_for(task, 2)
        assert not assistant(frames, live=False)
    finally:
        release.set(); task.cancel()
        await asyncio.gather(task, return_exceptions=True)
