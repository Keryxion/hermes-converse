# Server tracing

Optional server tracing records whole elections and turns without client export.
[Client tracing](https://github.com/Keryxion/arya-specs/blob/main/client_tracing.md) adds device-side decisions/playback. Voice
works identically with tracing off or a failing collector.

## Where it goes

Use the host's OpenTelemetry setup; add no setting of the plugin's own.

| Host configuration | Destination |
|---|---|
| A global tracer provider is configured | That provider. |
| Otherwise, Hermes monitoring has OTLP export enabled with an endpoint | A provider of the plugin's own for that endpoint, with `service.name` `hermes-gateway` and `telemetry.scope` `voice`. The global provider is never replaced. |
| Neither | Nothing is exported. |

## Connections

Record one `voice.connection` span for each socket, from accepting it to
closing it:

| Attribute | Value |
|---|---|
| `device_name` | The device, once `start` has named it. |
| `session.id` | The `session_id` sent in `ready`. |
| `close.code` | The WebSocket close code, such as `4401` or `4409`. |
| `close.by` | Who ended it: `client`, `server`, or `lost` when it dropped with no close. |

A socket refused before `ready`, for a bad key or a bad `start`, is still
recorded, with its close code. A replacement shows as
two spans for one device: the old one closing `4409` as the new one opens.

## Voice turns

Record one `voice.turn` span for each turn, opened when capture starts, with a
child span for each phase:

| Span | Covers |
|---|---|
| `voice.capture` | From speech onset to the endpoint. |
| `voice.stt` | Transcription. |
| `voice.agent` | From the request reaching the agent to the reply's end. |
| `voice.tts` | From the first sentence submitted for speech to the last PCM sent. |
| `voice.drain` | From the last PCM sent until the device has finished playing it. |

Phases keep the times they were measured at, even when the span is written
later. While a trace is active, the turn's `traceparent` goes out on its frames
(client spec, section 4), so a client can attach its own records to the turn.

`voice.drain` records finished/discarded client playback, not proof of hearing.
It carries:

| Attribute | Value |
|---|---|
| `drain.end` | How it ended: `reported` (the device's `state` left `speaking`), `timeout` (no report within `playback_tail_timeout_seconds`), `interrupted`, or `disconnected`. |
| `drain.wait_ms` | How long the device took to report, from the last PCM sent. |

A `timeout` means the device never said it finished.

Every `voice.turn` carries:

| Attribute | Value |
|---|---|
| `device_name`, `session.id`, `turn_id` | Which device, connection, and turn. |
| `claim_id` | The wake that started the exchange, if one did. An exchange runs from a granted or timed-out wake until the device next returns to standby, and every turn in it carries the claim. |
| `turn.source` | How the turn started: `wake` (a granted claim), `speech` (the device was already listening: a follow-up, Talk, or a client that always listens), or `server` (no speech: a reminder or another message submitted to the conversation). |
| `outcome` | How it ended: `ok`, `interrupted`, `timeout`, or `error`. |
| `turn.attached` | Whether a device was attached when the reply was ready. `false` means the reply went nowhere. |
| `message.user_id`, `message.assistant_id` | The `message_id`s of what was heard and what was said, when there are any. |

The message IDs are the link to the words. Traces never carry text; to see what
was heard or said, look those messages up in Hermes's history.

Beyond those, spans carry measurements and decisions only: rates, endpoint mode
and decision, pause lengths, counts of characters and PCM chunks, time to first
token and first PCM, and `next_action`.

## Wake elections

Record one `voice.wake.election` span for each election, from first claim to decision.
Include the policy, window, and a `wake.claim` event for each claim:

| For each claim | Value |
|---|---|
| `device_name` | The claiming device. |
| `session.id` | Its socket's session. |
| `claim_id` | As received. |
| `wake_word` | As received. |
| `wake.model.sha256` | The claim’s `model_sha256`, when it is a valid lowercase SHA-256. |
| Ranking inputs | Confidence, volume, and `heard_at`, when the client sent them. |
| Arrival order | Its position among the claims received. |
| Outcome | `granted`, `denied`, `withdrawn`, or `error`. |
| Decision sent | Whether the `wake_grant` or `wake_deny` was sent. |

On the span, say which input decided the winner: confidence, volume, detection
time, or arrival order. When arbitration is off, record the immediate grant as
an election of one claim, marked immediate.

Recording never changes an election. Do not rank claims again for the trace;
record the inputs and the result the election used.

Whose audio followed is read from the turns: the winner's `voice.turn` carries
its `claim_id`. The server does not refuse audio from a device it denied, so a
`voice.turn` can therefore carry a denied or withdrawn `claim_id`; this alone
does not establish a client violation, since its decision may have arrived late.

The server knows what it decided and what it received. It does not know whether
a device received a grant in time; that is the client's to record.

## Barge-in

Two questions must always have an answer: why did it stop talking, and why
didn't it stop.

### Why it stopped

Record an event on the `voice.turn` that was interrupted, timed at the
interruption:

| Attribute | Value |
|---|---|
| `interrupt.cause` | `speech` when the server heard the person, `cancel` when the client sent `cancel`. |
| `interrupt.phase` | Where the reply was: `thinking`, `speaking`, or `drain` (sent, still playing on the device). |
| `interrupt.result` | What the speech turned out to be: `request` (a new turn) or `empty` (nothing was transcribed). |
| `interrupt.next_turn_id` | The turn the speech became, for `request`. |

For `speech`, also record what the detector saw when it accepted the onset:

| Attribute | Value |
|---|---|
| `vad.model` | The detector in effect, `silero` or `energy`. |
| `vad.probability` | The speech probability at the onset, when the detector gives one. |
| `vad.level` | The input level at the onset, as received. |
| `vad.threshold` | The level it had to exceed, with the barge-in multiplier applied, in the same units. |
| `input.gain_db` | The session's input gain ([audio.md](audio.md)); also on each capture. |

An `empty` result is a false trigger: something was loud and speech-like enough
to stop the reply, and it was not speech.

### Why it didn't stop

A sound that does not interrupt leaves no event, so record a summary on every
`voice.turn` that sent reply audio, covering the time from the first PCM sent to
the device leaving `speaking`:

| Attribute | Value |
|---|---|
| `barge.mic_ms` | How much microphone audio arrived in that time. Zero means the device was not sending audio, so nothing could have interrupted. |
| `barge.rejected_quiet_ms` | Speech by the model, but below the level threshold: the person was too quiet, or it was the reply's own echo. |
| `barge.peak_probability` | The highest speech probability seen. |
| `barge.peak_level` | The highest input level seen. |
| `barge.threshold` | The level threshold in force. |

These are totals and peaks for the turn, never one record for each block of
audio.

## Limits

- Export is asynchronous and bounded. When a queue is full, drop telemetry.
- Tracing never delays audio, moves an election window, or changes a decision.
- Never export audio, transcripts, reply text, exception messages, credentials,
  or hardware identifiers. Only named attributes are exported; anything else is
  dropped.
