# Recognition sessions (prototype)

`recognition_backend: buffered` preserves Hermes STT configuration, including Groq,
model overrides and utterance WAV conditioning. `whisperlive` opts into self-hosted
[Collabora WhisperLive](https://github.com/collabora/WhisperLive), not WhisperLiveKit.
Configure `whisperlive_url` (default `ws://127.0.0.1:9090`), `whisperlive_model`
(default `small`) and `whisperlive_language` (default `en`) in plugin settings.
The separately managed server uses `faster_whisper`; input must be 16 kHz mono.
Use loopback or a trusted TLS endpoint: captured speech leaves Converse for that server.
No paid API, service installation or automatic fallback to Groq is involved.

One recognition session owns one capture: `push_audio`, `finish(wav_path)` and
idempotent `close`. Buffered recognition uses the WAV at finish; WhisperLive receives
capture-gained PCM while capture runs, including pre-roll, as normalized float32.
Socket readiness/send backpressure can delay capture processing by the bounded wait;
there is no independent audio send queue in this prototype. Streaming cannot apply
the future utterance's whole-file gain and high-pass conditioning. Raw recording, input gain and VAD remain unchanged.

The wire contract is verified against upstream commit
`71cc34efacdd691918e41bd1518b71624b220748`: `whisper_live/server.py`
(`handle_new_connection`, `get_audio_from_websocket`, `recv_audio`) and
`whisper_live/backend/base.py` (`finish_stream`, `prepare_segments`).
Send JSON uid/language/task/model/use_vad/audio_format; await `SERVER_READY`;
send binary little-endian float32 audio, then binary `END_OF_AUDIO`.
Request `send_last_n_segments: 500`, matching the pinned server's retained transcript
limit for a bounded (normally at most 60-second) capture. Its default window of ten
can omit earlier segments when one inference or final flush commits a larger batch;
this also matters when a cap split replays audio faster than real time.
Read uid-scoped segments through normal server socket closure after final flushing.
Only `completed: true` segments contribute to final text. Rolling-window repeats
and revisions replace segments by start timestamp; identical words at different
starts remain distinct. Optional partial callbacks are replaceable hypotheses,
not transcripts, gateway turns, approvals or executable requests.

Keep existing wake, VAD, Smart Turn, push-to-talk commit and silence endpoints.
A cap split restarts recognition and replays only the retained prefix, since sent
suffix audio cannot be retracted. Cancellation/abandonment discards recognition;
transport, readiness, flush timeout and server refusal failures return no request.
Do not promote residual partial text when the server closes. Readiness, send and
flush waits are bounded to 15 seconds; there is no reconnect/retry of a request.

This boundary does not implement continuous steering, silence-free intent,
explicit pending-answer state or speculative execution. Those need separate design.
Transport tests use a loopback mock server, not a running ASR model; recognition
accuracy, acoustic behavior and end-to-end latency are not verified here.
