# Client spec — how to be a client to hermes-converse

`hermes-converse` exposes one WebSocket route:

```
GET /v1/audio/converse
```

Each Arya has a name and uses an existing Hermes conversation, titled
`<assistant_name>: <device_name>` by default. A WebSocket carries microphone audio to the server,
which handles voice activity detection, endpointing, speech-to-text, and the
agent turn, then streams reply audio back. Conversation history persists across
turns and reconnects; closing the socket does not end the Hermes conversation.
If the conversation is deleted in Hermes, the next turn reuses a compatible
conversation with the same title or starts a fresh one, on the open socket or
after reconnecting. The device name and routing identity stay the same;
deleted history is not restored.

Wake selection is cooperative: it recommends an answering device without
restricting audio processing. Section 8 defines the cooperative wake contract.
Sections 9–10 define conversation output and countdowns. Section 11 defines
changing the chat model. Section 12 defines mute and volume.

Server lifecycle and integration details are in [the server spec](server.md).
What a client records for tracing is in [client tracing](client_tracing.md).

## 1. Connect and authenticate

Open the WebSocket. Your first frame must be a `start` frame.

There are two ways to present your `API_SERVER_KEY`:

**A) Browser clients — WebSocket subprotocol (recommended)**

Offer `hermes-voice-v1` plus `hermes-key.<API_SERVER_KEY>` in
`Sec-WebSocket-Protocol`. The key is verified before the socket is accepted
and never echoed back. Once accepted, `start.key` is optional.

**B) Non-browser devices (ESP32, etc.) — `start.key`**

Accept the socket with no subprotocol, then send your first frame as a
`start` that includes `"key": "<API_SERVER_KEY>"`. A bad or missing key
closes with `4401 unauthorized`; a non-`start` first frame closes with
`4400 bad_start`.

## 2. The start frame (send first)

```json
{"type": "start", "key": "<API_SERVER_KEY>", "input_rate": 16000,
 "output_rate": 24000, "quiet_interval": 1, "assistant_name": "Arya", "device_name": "Den Echo"}
```

| field | what it does |
|---|---|
| `type` | always `"start"` |
| `key` | API key (required unless you used the subprotocol) |
| `audio_format` | `"pcm16"` (default) or `"opus"`, for both directions for this socket. |
| `input_rate` | microphone sample rate, an integer (8000–48000 for PCM16, default 16000) |
| `output_rate` | reply sample rate, an integer (8000–48000 for PCM16, default 24000) |
| `quiet_interval` | session mode: seconds of silence between `quiet` frames, a number up to 3600 (0 = none, the default); send 1 |
| `device_name` | The configured device label, such as `Den Echo` or `Kitchen`. Each device keeps its own conversation, titled `<assistant_name>: <device_name>`. |
| `models` | Boolean; only `true` includes the model catalog in `ready`. Defaults to `false`. See section 11. |
| `wake_word_format` | The wake-word model format this device runs: `micro_wake_word` or `open_wake_word`. Only a device that sends it is given a wake word; see section 8. |
| `transcripts` | Boolean; request user and assistant transcript frames when `true`. Defaults to `false`. See section 4. |
| `after` | The `message_id` of the last transcript this client has shown, to catch up on what it missed. Only with `transcripts: true`. See "Catching up" in section 4. |
| `assistant_name` | What you call the assistant, normally `Arya`, without “Hey”. Used in the voice system prompt; separate from the device label, such as `Den Echo`. |

`assistant_name` and `device_name` are both required. `start` has no `profile`,
`name`, `conversation`, or `conversation_id` field. A `start` missing either name,
or carrying one of those fields, closes with `4400 bad_start`. The connection
uses the Hermes profile that owns the server listener; `start` does not select
a profile, and there is no profile-prefixed route.

### What `start` accepts

A name is a string of at most 98 characters as sent, with no control characters.
The server trims it, collapses each run of whitespace inside it to one space, and
applies Unicode NFC; `ready` carries the names in use, and two spellings that
come out the same are the same device.

| In `start` | Result |
|---|---|
| No first frame within 5 seconds; a binary frame; text that is not a JSON object; `type` other than `"start"` | `4400 bad_start` |
| A name that is missing, not a string, empty or only whitespace, over 98 characters, or contains a control character; a title `<assistant_name>: <device_name>` over 100 characters | `4400 bad_start` |
| PCM16 with a rate below 8000 or above 48000 | The nearest limit is used. |
| PCM16 with a rate that is not an integer | The default is used. |
| `quiet_interval` that is not a number, or is zero or negative | No `quiet` frames. |
| `quiet_interval` above 3600 | 3600. |
| `transcripts` or `models` other than `true` | `false`. |
| `after` that is not a string | As if absent. |
| `after` that is not a message of the device's conversation | `new_session: true` ("Catching up", section 4). |
| Any other field | Ignored. |

Every close before `ready` is preceded by an error frame naming it, such as
`{"type":"error","error":"bad_start"}`.

For a wake-word client, detect the wake word locally, buffer microphone
PCM while awaiting arbitration for up to **1000 ms**, and start streaming
on a matching grant or when that deadline expires without a matching decision.
Send the buffered audio first, in capture order,
then live mono audio at `input_rate` without a gap or duplication.
For PCM16, send little-endian samples; 30 ms blocks are ideal (e.g. 480 samples
at 16 kHz). For Opus, use the 20 ms packets defined below. Keep streaming throughout
the activation, including thinking and playback (sections 4 and 8).
A client that does not use wake detection may start streaming after `ready`.

The server replies with `ready`:

```json
{"type": "ready", "session_id": "socket-9", "recipient_id": "device-7",
 "assistant_name": "Arya", "device_name": "Den Echo", "transcripts": false,
 "input": {"sample_rate": 16000, "format": "pcm16", "block_ms": 30},
 "output": {"sample_rate": 24000, "format": "pcm16"},
 "server_recv_unix_ms": 1794142800100, "server_send_unix_ms": 1794142800140}
```

`input.sample_rate` and `output.sample_rate` are the rates in use; play reply
audio at `output.sample_rate`, decoding Opus first when selected. The two
timestamps are for clock-skew estimation.
`session_id` identifies the socket for diagnostics and `recipient_id` identifies
the device. Treat both as opaque.

### Opt in to Opus

Send `"audio_format": "opus"` in `start` to use Opus in both directions:

```json
{"type": "start", "key": "<API_SERVER_KEY>", "assistant_name": "Arya",
 "device_name": "Den Echo", "audio_format": "opus", "input_rate": 16000,
 "output_rate": 24000}
```

The corresponding `ready` has these `input` and `output` objects; its other
fields are unchanged:

```json
{"input": {"sample_rate": 16000, "format": "opus", "block_ms": 20},
 "output": {"sample_rate": 24000, "format": "opus", "block_ms": 20}}
```

Omitting `audio_format` keeps PCM16. Opus accepts rates 8000, 12000, 16000,
24000 and 48000 in either direction, with the same defaults as PCM16. An unknown
format or invalid Opus rate closes with `4400 bad_start`, and a server that
cannot set Opus up closes with `4503 audio_unavailable`; there is no silent
fallback. The format stays fixed until reconnect.

Each binary WebSocket message is exactly one raw Opus packet containing 20 ms
of mono audio: 320 samples at 16 kHz, or 480 at 24 kHz. No Ogg, RTP, or additional
header. Configure each encoder with libopus `OPUS_APPLICATION_VOIP`, a target
bitrate of 24000 bit/s, DTX off, and complexity 5. Packet sizes vary; bitrate
is a target, not a packet length.

Feed captured samples to the encoder without changing their level. Keep encoding
and sending every 20 ms of captured audio during an activation, silence
included. Do not omit packets: each advances the received audio timeline by
20 ms, so endpointing and `quiet` keep working. This is why DTX stays off: some
encoders, such as Chromium's WebCodecs, drop DTX frames instead of sending
them. Flush wake pre-roll in capture order as Opus packets before live audio.

Keep microphone codec state across turns and activation gaps on the socket.
For replies, start fresh encoder/decoder state at the first `speaking` for each
`turn_id`; further speech in the same turn keeps its state. Reconnect creates
fresh state in both directions, including for a turn already running. Final
partial frames are zero-padded; flush encoder delay so the last speech samples
arrive before `turn_done`. A malformed, non-mono, or non-20-ms input packet
closes with `4400 bad_audio`. Playback, barge-in, mute, and standby
follow the same rules for both formats. References to PCM below describe the
samples before encoding or after decoding; binary messages use `ready`'s format.

Reconnect with the same API key and names to continue the device's conversation.
Do not automatically resend an utterance whose outcome is unknown: its actions
may already have happened.

| close or error | what to do |
|---|---|
| `4409 attachment_replaced` | Another connection with the same names replaced this one. Stop sending on it. |
| `4404 conversation_unavailable` | The conversation could not be opened. Show the failure rather than claiming restored context. It says nothing about audio. |
| `4503 audio_unavailable` | `start` was valid, but the server cannot set up the requested `audio_format`, for example Opus on a server without its codec. Reconnect with `pcm16`, which every server provides. |
| `4410 conversation_changed` | The device's conversation is a different one now, for example after the `new` command. Reconnect at once; `ready` then says whether the cursor still applies ("Catching up", section 4). |
| `conversation_busy` error before `ready` | Earlier work is still stopping. Retry later. |

## 3. Client control frames (send anytime)

All are JSON text frames:

| frame | meaning |
|---|---|
| `{"type": "cancel", "turn_id": "..."}` | Cancels the **current** turn — stops TTS and the agent — but keeps the socket, session, and history alive. |
| `{"type": "wake", "claim_id": "...", "wake_word": "Hey Arya"}` | request an advisory wake decision while buffering the new activation locally; see section 8. |
| `{"type": "heard", "wake_word": "Hey Arya"}` | A wake word was heard during a turn; see "A wake word heard during a turn" in section 4. |
| `{"type": "wake_word_set", "phrase": "Hey Arya", "status": "ok"}` | The result of switching to the wake word the server sent; see section 8. |
| `{"type": "endpointing", "on": false, "commit": true}` | `on` turns silence/Smart Turn endpointing off or on. `"commit": true` ends the current utterance now, with the audio already sent (runs a turn on it). Both fields are optional. See "Push to talk" below. |
| `{"type": "state", "turn_id": "...", "state": "listening"}` | The state the device now shows; see "The turn's state" in section 4. |
| `{"type": "countdown", "countdown_id": "...", "ringing": true}` | A countdown is ringing, or with `ended` has ended; see section 10. |
| `{"type": "commands"}` | Ask which commands the server runs; see "Commands" below. |
| `{"type": "command", "name": "new"}` | Run a Hermes command for this device's conversation, such as starting a fresh one; see "Commands" below. |
| `{"type": "say", "text": "..."}` | Speaks the given text (trimmed, at most 400 characters) as a reply of its own: `thinking`, `speaking` + PCM, then `turn_done` with `next_action: "standby"`. No agent turn runs, nothing is added to the conversation, and no `transcript` frame is sent for it. For fixed device prompts such as a spoken help reminder. Empty or non-string text is ignored. |
| `{"type": "controls", "muted": false, "volume": 0.4}` | The device's microphone mute and playback volume, after `ready` and whenever either changes; see section 12. |
| `{"type": "approval_response", "approval_id": "...", "choice": "once"}` | Answer a pending approval from a screen with one of its `choices`; see "Approvals" in section 4. |

Every control frame has a `type`. To end the session, close the socket: the
device's conversation and its history are kept for reconnection, and a turn
still running finishes without being spoken ("Catching up", section 4). To stop
that turn as well, send `cancel` before closing.

`cancel` only kills the current turn; the socket and conversation carry on. Use
it when the user hits the action button. Nothing heard is a `cancel`: neither the
assistant's wake word nor the `cancel` wake word cancels a turn. A wake word
heard during a turn is reported with `heard` (section 4, "A wake word heard
during a turn").

### What a control frame accepts

A frame the server cannot use never closes the connection, with one exception:
a bad Opus packet.

| Sent | Result |
|---|---|
| Text that is not JSON, JSON that is not an object, or an unknown `type` | Ignored. |
| `cancel` whose `turn_id` is not the current turn's | Ignored. A `cancel` with no `turn_id`, or `null`, is untargeted. |
| `endpointing` whose `on` is not a boolean | `on` is ignored; `"commit": true` still commits. |
| `endpointing` whose `commit` is not `true` | No commit; a boolean `on` still applies. |
| `countdown` with no string `countdown_id`, with one the server does not have, or with neither `"ringing": true` nor `"ended": true` | Ignored. |
| `say` whose `text` is not a string or is empty after trimming | Ignored. |
| `say` whose `text` is over 400 characters | The first 400 are spoken. |
| `approval_response` for another request, a second one, or a `choice` not offered | Ignored. |
| `heard`, whatever it carries | Recorded. No frame answers it. |
| `client_diagnostics` the server did not ask for, or sent after its deadline | Ignored. |
| `wake` without a nonempty string `claim_id` and `wake_word` | `{"type":"error","error":"bad_wake"}` (section 8). |
| `command` with a bad `name` or `args` | `command` with `error` ("Commands" below). |
| A malformed, non-mono, or non-20-ms Opus packet | `4400 bad_audio` |

### Push to talk

When a talk button is held, turn endpointing off:

```json
{"type":"endpointing","on":false}
```

Binary PCM while the control is held, then on release:

```json
{"type":"endpointing","on":true,"commit":true}
```

While endpointing is off the server does not endpoint on silence or Smart Turn;
a pause mid-sentence remains part of the same request, and only `commit` ends
it. `commit` submits the audio already sent; an `on` in the same frame takes
effect after that audio, so it cannot cut the held utterance short. `on` stays
as last set until the device changes it, and each connection starts with
endpointing on. The utterance cap still applies as a memory backstop.

Quick taps and wake-word turns use normal endpointing. Send no PCM while the
control is released, including while the reply plays, unless the turn's ending
opens an activation ("Handling `turn_done.next_action`", section 4). Barge-in, `cancel`, and
every other frame keep their usual meaning, and `commit` with no utterance in progress is ignored.

### Commands

A chat user types commands such as `/new`. An app gives the person the same
reach with a control, such as a "New conversation" button, that names one:

```json
{"type":"command","name":"new"}
```

`name` is the command without a leading slash. `args` is an array of strings,
one per argument. Omit it for no arguments, the same as `[]`:

```json
{"type":"command","name":"title","args":["Kitchen timers"]}
```

```json
{"type":"command","name":"compress","args":["here","3"]}
```

Only `new` and its aliases (including `reset`) interrupt the active turn before dispatch.
Other commands preserve capture and playback. A `stop` command during a run returns `busy`.
Model and reasoning changes wait for the current gateway run to finish and apply before
the next voice submission (section 11). The reply uses the same frame plus the command's own text:

```json
{"type":"command","name":"new","reply":"Started a new conversation."}
```

`reply` is text to show, not to speak. Any command the server's Hermes runs
for a chat user can be named.

To learn which those are, for a command menu, send `{"type":"commands"}`. The
server answers with every command a chat can run, in Hermes's own order:

```json
{"type":"commands","commands":[
  {"name":"new","description":"Start a new session (fresh session ID + history)","aliases":["reset"],"args_hint":"[name]","subcommands":[]},
  {"name":"title","description":"Set a title for the current session","aliases":[],"args_hint":"[name]","subcommands":[]}
]}
```

| field | Meaning |
|---|---|
| `name` | What to put in a `command` frame's `name`. |
| `description` | One line to show beside it. |
| `aliases` | Other names for the same command. |
| `args_hint` | How the command reads `args`, for display: `<x>` is required, `[x]` optional, `a\|b` a choice. Empty when it takes none. |
| `subcommands` | Values the first argument may take, for completion. Often empty. |

Hermes has no stricter description of arguments than `args_hint`; each command
validates its arguments and returns its own explanation when they are wrong.
Commands that only run in a terminal are not listed. The list is the same for every device, like
Hermes's Telegram command menu: when the server's slash-command access settings
keep a command from a device, it is still listed, and running it brings Hermes's
refusal back in `reply`. The list can change when the server's
Hermes is updated; ask again after each `ready` rather than storing it.

A command that starts a new conversation, `new` or its alias `reset`, needs nothing special from the
app. After the command changes the conversation and the server answers, it closes the connection with
`4410 conversation_changed`. The app reconnects as it would after any drop, and
`ready` comes back with `new_session: true`, which is where it clears its view
("Catching up", section 4). The earlier conversation is not deleted; it stays
in Hermes's history. Other commands, such as `title`, leave the connection
open.

A command that did not run is answered with `error` in place of `reply`, and
nothing changes:

```json
{"type":"command","name":"/new","error":"bad_command"}
```

| `error` | Meaning |
|---|---|
| `bad_command` | `name` is missing or is not lowercase letters, digits, `-` and `_` (at most 40), or a supplied `args` is not an array of strings. |
| `unknown_command` | Hermes has no command by that name that runs outside a terminal. |
| `failed` | The server did not accept the command, or it did not finish. |

A command Hermes refuses after it runs, such as one the access settings keep
from this device or one given bad `args`, is not an error here: its refusal
comes back in `reply`.

Countdowns are unaffected by a command.

## 4. Server frames

| frame | meaning |
|---|---|
| `ready` | `input` and `output` rates, `session_id`, clock-skew timestamps; see section 2 |
| `wake_grant` | recommends this client handle the wake activation; echoes its `claim_id` and `wake_word`, and may carry a display `message`. |
| `wake_deny` | recommends this client stand down for the activation; echoes its `claim_id` and `wake_word`, and may carry a display `message`, normally the name of the device that is answering. |
| `state` | the state to show during a turn: `thinking`, `speaking`, or `listening`; see "The turn's state" below |
| `transcript` | user input or assistant reply text, identified by `role` and `turn_id`; see below |
| `thinking` | starts a turn, then repeats every 5 seconds with `tool_calls` and `reasoning_tokens`; refresh inactivity without resetting speaking/playback |
| `approval_request`, `approval_resolved` | the assistant needs permission before it acts, and when that is settled; see "Approvals" below |
| `speaking` + binary frames | mono reply audio in `ready.output.format` at `output_rate` |
| `interrupted` | the turn was cancelled (you barged in or sent `cancel`); stop playing |
| `turn_done` | the reply is fully sent; `next_action` is usually absent; `standby` ends the exchange and `listen` switches the client into listening, after drain; `mute` mutes it at once |
| `quiet` | session mode: `quiet_seconds` of silence since listening began; sent every `quiet_interval` seconds |
| `error` | the turn failed (spoken-safe text) |
| `client_diagnostics` | Request a fresh version, build, and diagnostic snapshot; answer on this socket with the same `request_id`, as below. |
| `countdown`, `countdown_cancel` | Start, extend, or cancel a countdown that ends with a tone (section 10). |
| `controls` | Set the device's microphone mute, its playback volume, or both, then report them (section 12). |
| `set_wake_word` | Switch to this wake phrase and its models, then answer with `wake_word_set` (section 8). |

The `current_model` frame reports the session selection (section 11). Turn liveness is the repeated `thinking` frame; there is no
separate keep-alive frame. Ignore a frame type you do not recognize.

Reply PCM arrives at about playback speed: the first audio is sent immediately,
then the server stays at most about 1.5 s ahead of real-time playback. Keep
reading the socket while you play. A buffer of 1.5 s plus network jitter never
has to stop reading, so `interrupted`, `turn_done`, and pings reach you without
waiting behind queued audio.

### Client diagnostics

The assistant can request diagnostics from this connected client. On receiving:

```json
{"type":"client_diagnostics","request_id":"diag-1"}
```

Return a fresh snapshot with the same `request_id`:

```json
{"type":"client_diagnostics","request_id":"diag-1","version":"1.2.3","build":"145","platform":"macos","diagnostics":{"state":"listening","muted":false,"conversation_window":"hidden"}}
```

Always include the running app's `version` and `build` as nonempty strings, read
from its installed package or firmware, not a release lookup. `diagnostics` is
an object; `platform` is an optional nonempty string. Include the client's connection,
microphone, wake detection, playback and window state where applicable, plus
recent bounded diagnostic events already collected by the app. Omit unavailable
measurements rather than inventing values. Report collection failure with the
same `request_id` and a nonempty `error` string instead of a snapshot:

```json
{"type":"client_diagnostics","request_id":"diag-1","error":"Microphone diagnostics unavailable."}
```

The response is at most 32 KiB of UTF-8 JSON. Exclude credentials, authentication
headers, audio, transcript text, assistant reply text and other message content.
This request reads existing diagnostics; it does not enable recording, change
settings, reconnect, or interrupt the exchange. It works without telemetry export
being configured. Answer on the socket that received the request; do not send
unsolicited snapshots or carry a pending response to a replacement connection.

### Microphone streaming and barge-in

Sending microphone audio for barge-in during thinking, playback, and speaker
drain is optional throughout this spec. The client chooses per turn (push to
talk) or for the whole client (half duplex, recommended without beamforming).
No silence packets are needed when it sends no audio. Keep local wake detection
running and report detections with `heard`.

Wake-word detection is **client-side**. Before a wake activation, keep the
microphone local; an open socket and `ready` do not start upstream audio.
On detection, send `wake` and buffer all microphone audio while waiting up
to **1000 ms** for the matching decision. Retain the detector's available
pre-roll and every sample during the wait so the start of the utterance is
not lost. On a grant or timeout, send that buffer once, in capture order, then stream
live PCM continuously for the rest of the activation. Include silence.

| client state or event | microphone transport and server use |
|---|---|
| Idle / waiting for a local wake word | Local wake detection only; no upstream PCM. |
| Awaiting matching wake decision (up to 1000 ms) | Buffer locally; no upstream PCM for this activation yet. |
| Matching `wake_grant` before the deadline, or timeout without a matching decision | Flush buffered PCM once in order, then continue with live PCM. Server VAD/endpointer captures the request for transcription. |
| Matching `wake_deny` before the deadline | Discard the activation buffer and resume local wake detection; do not stream this activation or play a listening tone. |
| `transcript` / `thinking` after request endpoint | Keep sending live PCM. Accepted speech interrupts the old reply and becomes a continuation in the same conversation. |
| `speaking` and queued speaker playback | Keep sending live PCM. The server rejects speaker echo and captures accepted user interruptions as continuations. |
| Turn ended and playback drained, activation still open | Keep streaming; server may capture the next user utterance normally. |
| Activation ends / returns to wake detection | Stop upstream PCM and resume local wake detection; keep the socket available for outbound conversation events. |
| Explicit user mute or closed session | Stop sending PCM; server-side barge-in is unavailable. |

Microphone input remains available after request endpointing. When the server
accepts further user speech during thinking, speaking, or playback drain, it
interrupts the old reply, preserves the new utterance, and transcribes it as a
continuation in the same conversation. The original request remains context.
Do not require another wake word or make the user repeat the interruption.
Playback echo rejection remains the server's responsibility; clients should
provide clean microphone audio without suppressing user speech. Send it at the
level it was captured: no automatic gain control and no fixed digital gain on
the upstream path. Echo cancellation, lossless format conversion and analog
preamp settings are allowed; a wake word engine that needs another level changes
only its own copy. The server handles level ([audio.md](audio.md)).

### Barge-in and cancellation

Barge-in yields the floor to the user. For example, after “turn on the light”,
the user may add “and make it warm white” while the reply is thinking. Expect
`interrupted` and `turn_done` without `next_action` for the old turn,
then a new reply turn for the additional instruction (and a `transcript` if enabled). The
new turn uses the same conversation and includes the original request as context.

If the old reply had finished but none of it had played, it is not lost: it
arrives first as a server-started reply turn (it carries `event_id`, and
`next_action` is absent), then the reply to the additional instruction.

The words that follow the assistant's wake word during an activation, such as
"Hey Arya, actually make it the kitchen" while the reply plays, are barge-in
like any other speech: the device is already streaming, and the server hears
them, interrupts the reply, and answers what follows. Do not send `cancel` and
do not send another `wake`. A wake word that cancelled the turn would throw that
request away and make the person say the wake word twice. The same goes for
"cancel", "stop", or "never mind" said during a turn: they are speech to the
server, and the assistant stops.

Explicit `cancel` stops the matching turn. Whether its request is already a
message of the conversation depends on when it lands ("User and assistant
transcripts" below):

```json
{"type":"cancel","turn_id":"turn-1"}
```

A stale targeted cancel cannot stop a newer turn. An untargeted
`{"type":"cancel"}` also abandons a capture in progress: the audio is dropped,
and when no turn is running no frame answers it. The connection and
conversation remain usable.

### Frame order when a turn is cut

Binary audio carries no `turn_id`, so the order is the contract:

- Every binary frame belongs to the turn of the latest `speaking` frame.
- After `interrupted` for a turn, the server sends no more audio and no more
  frames for it except its `turn_done`. `thinking`, transcript pieces, and audio
  sent before `interrupted` may still arrive ahead of it; they belong to the old
  turn.
- A continuation's first frame comes after the old turn's `turn_done`, and its
  audio only after its own `speaking`.

Speech during thinking (turn A is cut, B answers the continuation):

```
← {"type":"state","turn_id":"A","state":"thinking"}
← {"type":"thinking","turn_id":"A","tool_calls":0,"reasoning_tokens":null}
← {"type":"transcript","role":"user","turn_id":"A","message_id":"m-10","text":"Turn on the light"}
     (the person speaks)
← {"type":"interrupted","turn_id":"A"}
← {"type":"turn_done","turn_id":"A"}
     (the person stops; the server endpoints and transcribes)
← {"type":"state","turn_id":"B","state":"thinking"}
← {"type":"thinking","turn_id":"B","tool_calls":0,"reasoning_tokens":null}
← {"type":"transcript","role":"user","turn_id":"B","message_id":"m-11","text":"and make it warm white"}
← {"type":"state","turn_id":"B","state":"speaking"}
← {"type":"speaking","turn_id":"B"}
← binary audio for B
← {"type":"turn_done","turn_id":"B"}
```

Speech during the reply's audio:

```
← {"type":"speaking","turn_id":"A"}
← binary audio for A
     (the person speaks)
← {"type":"interrupted","turn_id":"A"}      discard A's queued audio
← {"type":"turn_done","turn_id":"A"}
→ {"type":"state","turn_id":"A","state":"listening"}
← {"type":"state","turn_id":"B","state":"thinking"}   and B continues as above
```

Speech after `turn_done`, while the reply is still playing:

```
← binary audio for A
← {"type":"turn_done","turn_id":"A","next_action":"standby"}
     (the device is still playing; the person speaks)
← {"type":"interrupted","turn_id":"A"}      discard A's queued audio
← {"type":"turn_done","turn_id":"A"}        replaces the earlier one: no standby
→ {"type":"state","turn_id":"A","state":"listening"}
← {"type":"state","turn_id":"B","state":"thinking"}   and B continues as above
```

`cancel` gives the same frames for A in each of the three cases, and no turn B:

```
→ {"type":"cancel","turn_id":"A"}
← {"type":"interrupted","turn_id":"A"}
← {"type":"turn_done","turn_id":"A"}
```

Local echo cancellation may clean the signal, but must preserve user speech.
Unmuting lands in standby ("Handling `turn_done.next_action`"); never replay
audio accumulated while muted.

Muting while listening commits what was already said: stop microphone capture,
send all audio already captured in order, then send
`{"type":"endpointing","commit":true}` before
stopping upstream audio. This ends the utterance without waiting for more
silence. With Opus, finish the partial packet and flush encoder delay before
`commit`. The server ignores a commit with nothing said. Backgrounding and
muting in standby or during a reply do not send `commit`.

On `interrupted`, stop and discard queued reply audio for that turn, then report
the state you move to. `turn_done` means the server finished sending, not that
playback drained. Leaving `speaking` says playback finished or was discarded,
not that a person heard the reply.
Keep streaming until the reply's audio has drained, so the person can still
interrupt it. Report the state for the old turn's playback only; it must not
discard a continuation. A bounded playback-tail timeout handles a missing
report.

### A wake word heard during a turn

A device that detects wake words keeps detecting them during a turn and while
an activation is open. When it hears the assistant's wake word or the `cancel`
wake word (section 10) then, it sends:

```json
{"type":"heard","wake_word":"Hey Arya"}
```

`wake_word` is the exact phrase detected, as in `wake` (section 8); for the
`cancel` wake word it is `"cancel"`. The device reports whatever it heard: it
does not wake, claim or cancel for it. `heard` is neither `cancel` nor barge-in:
the server records it, and the turn carries on unchanged. No frame answers it.
The server may hold a turn against interruption by microphone audio; in such a
turn `heard` is how the person's voice interrupts, and `interrupted` follows it.
It is mostly for half-duplex devices, where the server cannot hear the person
while a reply plays.

### The turn's state

The `state` frame goes both ways. During a turn the server says which state to
show, each time it changes:

```json
{"type":"state","turn_id":"turn-42","state":"listening"}
```

| `state` | Sent when |
|---|---|
| `thinking` | The turn starts, and again when the assistant goes back to work after waiting on the person, such as after an approval is answered. |
| `speaking` | Speech is about to play: the reply, or a spoken approval question. |
| `listening` | The turn is waiting on the person and the server is listening for them, such as for an approval answer once its question has played. |

Show the latest `state` of the active turn. A state that arrives while reply
audio is still playing takes effect when that audio has drained. A `state` for a
new `turn_id` starts that turn, as `thinking` or `speaking` would; ignore one for
a completed, cancelled, or stale turn.

Nothing else changes the state during a turn: `thinking` frames carry liveness
and counters, approval frames open and close the on-screen box, and `speaking`
marks where the audio begins. What follows `turn_done` is in the table
under "Handling `turn_done.next_action`". States the device
knows by itself, such as
connecting, arbitrating, or muted, are the device's own (`animations.md`).

The device sends `state` back each time the state it shows changes, with the
same shape:

```json
{"type":"state","turn_id":"turn-42","state":"listening"}
```

`state` is one of the states in `animations.md` that the device has entered.
Give the `turn_id` of the turn the change belongs to, and omit it for a change
outside a turn, such as returning to standby after a quiet period. Leaving
`speaking` is how the server knows the turn's audio has played or been
discarded: until then it keeps rejecting the reply's echo, and it holds the
next server-started reply.

### Handling `thinking`

The server sends `thinking` at turn start, then approximately every **5 seconds**
until the turn ends, including agent/TTS waits and speech:

```json
{"type": "thinking", "turn_id": "turn-42", "tool_calls": 3, "reasoning_tokens": 2400}
```

Both counters are measured for this turn and reset for each turn:

- `tool_calls` is the cumulative number of tool calls started in this turn. The
  count includes calls that
  later fail; it is not a count of completed or currently running calls, or a
  percentage complete.
- `reasoning_tokens` is the cumulative reasoning-token count the model provider
  reported for this turn, or `null` when none has been reported. `null` means
  unavailable; `0` is a measured zero. The count is updated when a model call
  finishes, so it can lag during a long call and can increase while speaking.

The initial frame has `tool_calls: 0` and `reasoning_tokens: null`. Replies
prepared without an agent run report `tool_calls: 0` and `reasoning_tokens: null`.
No tool names, arguments, results, or reasoning text are included. When tracing
is active, frames also carry the turn's `traceparent`.

The first `thinking` starts the turn even without a preceding user `transcript`.
Mark the turn active. Repeated frames with the same active
`turn_id` update the count and refresh the inactivity timer; preserve any existing
speaking/playback state. Do not treat them as new turns or restart playback.
Ignore late frames for completed/cancelled turns and stale IDs. An unfamiliar ID
may start a server-originated turn as described in section 9.

During an active activation, keep sending microphone PCM so the server can
accept a continuation. UI state and microphone transport are independent.

Arm an inactivity timer on the initial `thinking` if `transcript` has not already
armed it. Refresh it on repeated frames for the active turn. Allow more than five
seconds plus network/scheduling delays (for example, 15 seconds). Record frames in
the turn trace when tracing is enabled. A short turn may send only the initial frame.
An unchanged count still indicates turn liveness, not proof that model/tool work
has advanced.

The server ends a turn that makes no progress for `turn_timeout_seconds`
(default 120 seconds) with an `error` and `turn_done`. Progress is a tool call
starting or finishing, a model call, reply text, reply audio, or waiting on a
pending approval; a turn that keeps working is not cut off. Repeated `thinking` frames are liveness, not
progress: they never extend this limit, and any absolute client turn limit
stays independent of them.
The server stops these updates before terminal `interrupted`, `error`, or
`turn_done` frames and on disconnect. Network delays can still deliver an old
frame after local cancellation, so check its turn ID before refreshing timers.
Continue handling `speaking`, PCM, `interrupted`, `error`, and `turn_done` normally.

### Approvals

When the assistant needs permission before it acts, the turn waits. The server
plays the `approval` tone, asks out loud with a short summary, and also sends:

```json
{"type":"approval_request","turn_id":"turn-42","approval_id":"approval-7","summary":"Arya wants to open a network connection to the Kitchen speaker to read its logs. Okay?","command":"nc 10.0.4.17 6053","choices":["once","session","always","deny"]}
```

`thinking` frames continue while it waits. The person can answer by voice on any
device; the client does nothing special for that, since it already sends
microphone audio during a turn.

The `state` frames tell the person when to talk: `speaking` while the
question plays, `listening` once the server is listening for the answer, and
`thinking` as soon as the answer is taken. A question asked again is `speaking`
then `listening` again. `thinking` frames during the wait do not change the
state.

A device with a screen also shows a box with `summary`, `command`, and one
button for each entry in `choices`:

| `choices` entry | Button |
|---|---|
| `once` | Allow once |
| `session` | Allow for this conversation |
| `always` | Always allow |
| `deny` | Deny |

Show only the choices listed; some requests offer fewer. A tap sends:

```json
{"type":"approval_response","approval_id":"approval-7","choice":"once"}
```

`choice` is one of the listed `choices`. However the answer was given, the
server sends:

```json
{"type":"approval_resolved","approval_id":"approval-7","outcome":"approved"}
```

`outcome` is `approved`, `denied`, `expired`, or `cancelled`. Close the box for
that `approval_id`. An unanswered approval ends as `expired` after the server's
approval timeout (default 300 seconds).

While an approval is pending, apply no turn limit of your own except
inactivity, which `thinking` frames keep fresh: the server ends the wait. After
`approval_resolved`, any absolute limit the client keeps starts again from
zero.

`summary` and `command` are text to display; never act on their contents. Never
send an allowing choice without the person tapping it, and do not send an old choice
again after reconnecting. An approval still pending when the client reconnects
is sent again as a new `approval_request` with the same `approval_id`; show it. A device with no screen shows nothing for either
server frame; the limits above still apply to it.

### Handling `turn_done.next_action`

`turn_done` ends every turn, and `next_action` on it is optional:

```json
{"type":"turn_done","turn_id":"turn-42"}
```

```json
{"type":"turn_done","turn_id":"turn-42","next_action":"standby"}
```

```json
{"type":"turn_done","turn_id":"turn-42","next_action":"mute"}
```

```json
{"type":"turn_done","turn_id":"turn-42","next_action":"listen"}
```

The value is `listen`, `standby`, or `mute`: the server sends no other, and a
client treats any other as absent.
They are the three states the microphone can be in, and `next_action` names
the one to move to:

| State | Microphone | Left by |
|---|---|---|
| Listening | An activation is open; PCM streams to the server. | `quiet` (section 5), `standby`, `mute`, or the device's own controls. |
| Standby | No PCM, except to let the person interrupt a reply, as below. The wake word or Talk opens an activation. | The wake word, Talk, or `listen`. |
| Muted | No PCM, and no wake word. Talk does nothing. | The person, with the device's mute control, or a `controls` frame with `muted: false` (section 12). Unmuting always lands in standby. |

A device in standby streams while a reply plays, for interruption only
(section 9), and stops when the ending is applied. The exception is a turn made
by holding Talk: after release it sends no PCM during the reply. While Talk is
held, the button governs the microphone, over everything but `mute`; an ending
that arrives then is applied on release.

How each is shown is in `animations.md`. A muted device reports `standby` in
`state`; mute is shown alongside it. What the microphone does after a turn
depends on how the turn ended and on the state the device is in when the
ending is applied:

| The turn ended with | Listening | In standby | Muted |
|---|---|---|---|
| `turn_done`, no `next_action` | Stay listening for a follow-up. | Stay in standby. | Stay muted. |
| `turn_done`, `listen` | Stay listening. | Listen: open an activation and stream, with no wake claim. | Stay muted. |
| `turn_done`, `standby` | Standby. | Stay in standby. | Stay muted. |
| `turn_done`, `mute` | Mute. | Mute. | Stay muted. |
| `error`, then `turn_done` | Stay listening. | Stay in standby. | Stay muted. |
| `interrupted`, then `turn_done`, after this device's `cancel` or new-session command | Stay listening. | Stay in standby. | Stay muted. |
| `interrupted`, then `turn_done`, with neither from this device: the person spoke | Stay listening; the continuation follows. | Listen; the continuation follows. | Stay muted. |

Apply `mute` on receipt: the reply keeps playing with the microphone already
off. Apply every other row once the turn's audio has drained or been discarded.
Then report the state you are in.

Muting is the same whoever asks: the device's own control, `mute` on a
`turn_done`, or a `controls` frame (section 12). It ends the exchange. Nothing a
turn sends unmutes; only a `controls` frame with `muted: false` does. `cancel` alone leaves the
microphone as it is, including a `cancel` the device sends for a timeout of its
own. A Stop control the person presses is `cancel` and then standby; only a
control the person uses may add that. A control that only stops listening, like
ending dictation, is not a Stop control: it sends
`{"type":"endpointing","commit":true}` if the person was speaking, then goes to
standby, and a reply in progress plays on.
Label it so it cannot be read as stopping the reply, such as "Stop listening".

An activation that `listen` opens ends as any other does, `quiet` included; it
has no time limit of its own.

The `turn_done` of a failed or interrupted turn never carries `next_action`.
When `interrupted` or `error`, and a second `turn_done`, arrive for a turn
whose `turn_done` already came and whose ending has not been applied, the
second one replaces the first: a pending `standby` or `listen` is dropped, and
the `interrupted` or `error` row applies. A `mute` already applied stays. Once
an ending has been applied, ignore later frames for that turn. Ignore
`next_action` on a `turn_done` for a turn the device never saw start, and do
not apply a completion from an abandoned turn to a newer activation.

The server sends `standby` when the person has said they are done, `mute` when
they have asked the device to stop listening, and `listen` only when it wants
the person's answer from a device that would not otherwise be listening.
Clients must not inspect reply text or interpret whether the agent expects a
follow-up. Countdown tones restore the prior state after drain (section 10).

### User and assistant transcripts

The server uses `transcript` for recognized user speech and assistant reply
text. User frames carry `role: "user"`; assistant frames carry
`role: "assistant"`.

A client requests server-sent user and assistant text with
`start.transcripts: true`; omitted or false means no `transcript` frames from
the server. The server confirms support with `ready.transcripts: true` when
enabled, or `false` otherwise. A client still receives lifecycle frames and
audio when transcripts are off.

When enabled, the assistant's text arrives ahead of its audio, a sentence at a
time, so the words are on screen as they are spoken:

```json
{"type":"transcript","role":"assistant","turn_id":"turn-42","text":"Two things tomorrow. "}
```

```json
{"type":"transcript","role":"assistant","turn_id":"turn-42","text":"The dentist at nine and lunch with Sam."}
```

```json
{"type":"transcript","message_id":"m-124","role":"assistant","turn_id":"turn-42","text":""}
```

Each frame with text is the next piece of the reply, sent before the PCM that
speaks it. Append the pieces for a `turn_id` in the order they arrive. They
carry no `message_id`.

When the reply is complete, one closing frame follows with empty `text` and the
reply's `message_id`. It adds nothing to show: it says the reply is whole and
gives the ID to keep as the catch-up cursor. Every reply that is a message of
the conversation ends this way, so a one-sentence reply is two frames. That
covers ordinary replies and server-started replies (section 9). A reply that is
interrupted or fails has no closing frame, and a silent turn has no assistant
frame at all.

Speech that is not a message of the conversation has no `transcript` frames,
neither pieces nor a closing frame, and is never replayed: `say`, an
announcement (section 9), and the spoken question of an approval. So every `message_id` a client receives names a
message of the conversation and works as `after`.

When a reply is interrupted and the request is run again, the new reply arrives
under a new `turn_id`, with no user `transcript` between the two. Replace the
interrupted reply with the new one; do not show both. An interrupted reply with
a new user `transcript` after it stays, marked as interrupted.

A user `transcript` is one frame and always carries `message_id`. It is sent
when the request has become a message of the conversation, so it follows that
turn's first `thinking` frame and comes before its `interrupted`, `error`, or
`turn_done`. Its `text` is that message. A `message_id` is unique in the
conversation; treat it as opaque.

A request that never became a message has no user `transcript`, live or
replayed. Where a `cancel` or an interruption lands decides which:

| The turn is cut | Live | Replayed later |
|---|---|---|
| Before the request reaches the conversation: during capture, transcription, or before the agent starts | No user `transcript`. | Nothing. Words cut by the person's further speech are not lost: they become part of the continuation's message. |
| While it is being handed over | The server waits to learn which it was. A user `transcript` with its `message_id` comes before `interrupted` if the message was stored; otherwise none. | The same as live. |
| After the message is stored | The user `transcript`, with its `message_id`. | The user `transcript`, with no assistant transcript after it when no reply was stored: show it as not answered. |

Live and replay always agree: a client that saw no user `transcript` for a
turn will not be sent one on catching up, and one it saw will be there.

Assistant text is what the reply says aloud: the reply text with Markdown
removed, or the text given to the assistant's speech tool. Live pieces stop
where the reply was cut, so an interrupted or failed turn shows only the text
already sent for speech; keep the interruption or error visible. It is what was
prepared for speech, not what the person heard. Reasoning, tool payloads,
credentials, and internal errors are never sent.

### Catching up

A client that was away, for example an app returning to the foreground or
relaunched, is caught up when it connects. Send the `message_id` of the last transcript
it has shown as `after` in `start`:

```json
{"type":"start","key":"<API_SERVER_KEY>","input_rate":16000,"output_rate":24000,
 "assistant_name":"Arya","device_name":"Darrell's iPhone","transcripts":true,"after":"m-122"}
```

Right after `ready`, and before anything live, the server sends the transcripts
since then as ordinary `transcript` frames marked `replay`:

```json
{"type":"transcript","message_id":"m-123","role":"user","turn_id":"turn-41","text":"What's on my calendar tomorrow?","replay":true}
```

```json
{"type":"transcript","message_id":"m-124","role":"assistant","turn_id":"turn-41","text":"Two things: the dentist at nine and lunch with Sam.","replay":true}
```

Omit `after` the first time; the server then sends the most recent 20. Keep the
last `message_id` shown and send it on every connect, so nothing is shown twice.

When `start` carries `after`, `ready` carries `new_session`:

```json
{"type":"ready","session_id":"socket-10","recipient_id":"device-7","transcripts":true,"new_session":true}
```

| `new_session` | Meaning | What to do |
|---|---|---|
| `false` | The cursor is a message of the device's conversation. | Append the replayed transcripts. |
| `true` | The conversation is a different one now: a new one was started, from this app or anywhere else, or the old one is gone. | Clear the conversation view and forget the cursor, then show what is replayed. A brand-new conversation replays nothing. |

This is the one place a client learns the conversation was cleared, however it
happened.

A replayed assistant transcript is the whole reply in one frame: everything
the reply says aloud, however much of it was played. A reply that finished
while no device was connected was never spoken, and is replayed with the text
it would have said. A reply that says nothing is not replayed. If the client
already shows pieces for that `turn_id`, replace them with the replayed frame.

A `replay` transcript is only for display. It does not start a turn: do not arm
a timer, show thinking, play audio, resend the request, or open the microphone
because of one. A user transcript with no assistant transcript after it, and no
turn running, was not answered: show it that way.

A turn does not end because the connection dropped. If the person asked
something and the app went away, the assistant still finishes, and the answer is
there to catch up on. It is not spoken later. `cancel` still ends a turn.

### Reconnecting during a turn

When the connection drops, discard any reply audio still queued. A turn still
running when the client reconnects continues on the new connection. After
`ready`, in this order:

1. The replayed transcripts, as above. The running turn's user `transcript` is
   among them once it is a message.
2. With `transcripts: true`, when the running turn has reply text: one
   assistant `transcript` with that `turn_id`, `replay: true`, and no
   `message_id`, holding the reply's text so far, including text prepared
   while the client was away. Replace any pieces shown for that `turn_id` with
   it. It is not a cursor.
3. `state` for the turn with its current state, then `thinking` with the turn's
   counters. The counters carry on from where they were; they do not restart at
   zero. `thinking` then repeats every 5 seconds as before.
4. `approval_request` again, if the turn is waiting on one.
5. The rest of the turn, live: further assistant pieces to append after the
   frame from step 2, `speaking` and audio, the closing `transcript` with the
   reply's `message_id`, and `turn_done`.

```
→ {"type":"start", ..., "transcripts":true,"after":"m-122"}
← {"type":"ready", ..., "new_session":false}
← {"type":"transcript","message_id":"m-123","role":"user","turn_id":"turn-41","text":"What's on my calendar tomorrow?","replay":true}
← {"type":"transcript","role":"assistant","turn_id":"turn-41","text":"Two things tomorrow.","replay":true}
← {"type":"state","turn_id":"turn-41","state":"thinking"}
← {"type":"thinking","turn_id":"turn-41","tool_calls":3,"reasoning_tokens":2400}
← {"type":"transcript","role":"assistant","turn_id":"turn-41","text":" The dentist at nine and lunch with Sam."}
← {"type":"state","turn_id":"turn-41","state":"speaking"}
← {"type":"speaking","turn_id":"turn-41"}
← binary audio
← {"type":"transcript","message_id":"m-124","role":"assistant","turn_id":"turn-41","text":""}
← {"type":"turn_done","turn_id":"turn-41"}
```

No audio is sent twice, and none is sent for text prepared while the client was
away: audio starts with the first text prepared after the reconnect, behind a
new `speaking` and with fresh codec state. A turn that finished while the client
was away sends nothing live; it is all in the replay.

## 5. Session mode (`quiet_interval > 0`)

For wake-word devices. Send `"quiet_interval": 1` in `start`. While you are
listening and nobody is speaking, the server sends `quiet` after each further
second of silence, with the total so far:

```json
{"type": "quiet", "quiet_seconds": 1.0}
{"type": "quiet", "quiet_seconds": 2.0}
{"type": "quiet", "quiet_seconds": 3.0}
```

Return to standby when `quiet_seconds` reaches your threshold, 5 seconds by
default. The threshold is the device's: it is not sent to the server, and the
server never ends an exchange for silence. `quiet_interval` is only how often the frames come.

The server counts silence in **received** audio (never wall-clock, so a
held-open socket never accrues phantom quiet). Each listening phase counts from
zero: speech, a turn, and resuming upstream audio after stopping it all restart
the count. Audio sent while a request is captured, transcribed or answered is
not counted.

Silence sent before you stopped streaming does not carry over.

Manual Talk is the special case. When the person opens listening with the Talk
control or the device's action button, wait four times the threshold, 20
seconds by default, for their first request (a new turn starts): they pressed
it to speak, and get extra time to compose their thoughts. After that request,
`quiet` returns to standby at the usual threshold. A wake word gets no extra
time. A `turn_done` with `next_action: "standby"` also returns to standby
("Handling `turn_done.next_action`", section 4).

## 6. Typical flow

1. Open `ws://<host>:<port>/v1/audio/converse`, send `start`, and receive `ready`.
2. Detect the wake word locally; send `wake` and buffer PCM while awaiting
   a matching decision for up to 1000 ms. On a timely matching denial, discard the buffer and stay silent.
3. On grant or timeout, flush the buffered PCM once and continue with live PCM. Server VAD
   endpoints the user request, then emits `thinking` (followed by the user `transcript` if enabled).
   The user may pause after the wake word, or mid-request, for up to
   `endpoint_max_silence_ms` (default 3 s) without the request being split.
4. Keep sending live PCM during thinking, `speaking` + reply PCM, and queued
   playback. The server captures accepted interruptions as continuations.
5. Receive `turn_done`; when the speaker has drained or the audio was discarded, report the new `state`.
6. If the activation remains open, keep streaming for a follow-up request.
   Otherwise stop upstream audio and return to local wake detection.

This is the typical sequence, not a prerequisite for handling `thinking`:
the client must enter the active-turn state even without a preceding
`transcript` frame.

## 7. turn_id

Every turn gets a `turn_id`. It appears on `transcript`, `thinking`,
`speaking`, `interrupted`, `error`, and `turn_done` frames of that turn, so
you can match frames to a turn. `cancel` and the client's `state` accept an
optional `turn_id` to target a specific turn.


## 8. Cooperative wake selection

### The wake word

Every wake-word device ships with a working `Hey Arya` model and starts
with that phrase on first setup. Name the model format the device runs in
`start`:

| `wake_word_format` | File | Used by |
|---|---|---|
| `micro_wake_word` | An ESPHome microWakeWord manifest. Its `model` names the `.tflite` file beside it. | ESP32, and Echo running microWakeWord |
| `open_wake_word` | An openWakeWord head `.onnx`. The melspectrogram and embedding models stay bundled with the client. | macOS, iOS |

The server sends the configured phrase in `ready`, with a model only in that
format:

```json
{"type":"ready","wake_word":{"phrase":"Hey Sakura","models":{
  "micro_wake_word":{"url":"/v1/audio/wake/hey_sakura/manifest.json","sha256":"9f2c…"}}}}
```

Without `wake_word_format`, `ready` has no `wake_word` and the server never
sends `set_wake_word`.

Fetch a model with `GET` on the server's host and port, with
`Authorization: Bearer <API_SERVER_KEY>`. `sha256` is the hash of the file at
`url`. For microWakeWord, also fetch the manifest's model file, resolving it
relative to the manifest URL and using the same key. Cache downloads by
`sha256`; reuse a cached model when its hash matches. If no download is
offered for a phrase already supplied by a bundled model, use that model.

The server can change the wake word on an open socket with `set_wake_word`.
It carries the same `phrase` and `models` as `ready.wake_word`:

```json
{"type":"set_wake_word","phrase":"Hey Sakura","models":{
  "micro_wake_word":{"url":"/v1/audio/wake/hey_sakura/manifest.json","sha256":"9f2c…"}}}
```

For either message, keep detecting with the current model while downloading,
verifying the advertised hash, and loading the new model. Once loading succeeds,
switch the model and phrase together. Send exactly the active `phrase` in wake
claims. Report the result on the same socket:

```json
{"type":"wake_word_set","phrase":"Hey Sakura","status":"ok"}
{"type":"wake_word_set","phrase":"Hey Sakura","status":"error","error":"download_failed"}
```

`phrase` identifies the requested phrase. Errors are `model_unavailable`,
`download_failed`, `hash_mismatch`, or `load_failed`. On failure, keep the
previous phrase and model and show that the requested one is unavailable.
Answer a `set_wake_word` within 30 seconds; the server takes a later answer,
or none, as no switch.
Remember a successful switch across restarts. A `ready` without `wake_word`
keeps the active phrase; before any switch, that is `Hey Arya`. The `cancel`
wake word (section 10) stays the device's own.

Clients with a standby wake header show the complete caption in uppercase, for
example **LISTENING FOR HEY ARYA**, using the active phrase. Uppercasing is
presentation only: preserve the exact phrase for storage, detection, and wake
claims. A pending or failed switch leaves the active phrase in the header.
Muted, listening-disabled, microphone-reconnecting, and no-phrase states keep
their own status instead of showing a misleading wake header.

### Participation and lifetime

Wake selection helps cooperating devices decide which one should respond when
several hear a wake phrase. It is advisory, not an exclusive server reservation.
Only clients that send `wake` participate. A client that never sends `wake`
streams and receives answers normally; the server does not arbitrate it using
its transcript.

A recommendation covers one **wake activation**: the detected wake phrase and
its ensuing conversation, including follow-up turns. The selected client does
not request another election for each utterance or `turn_done`. When that
exchange ends (for example, `next_action = "standby"` or the client
returning to wake detection), a fresh wake detection starts a new activation.
Other devices may start independent activations while that conversation runs.

A denial neither closes the socket nor cancels a turn. A device may still stream
audio after a denial; the server accepts and processes it normally, including
STT, agent execution, and TTS. Duplicate answers remain possible when clients
do not follow the recommendation. Use `cancel`, or close the socket,
when cancellation or session termination is actually wanted.

### Wake request and decision frames

After `start` / `ready`, a cooperating client sends this JSON text frame as
soon as its local wake detector fires and buffers microphone PCM while
waiting for the matching decision. Do not stream this activation yet:

```json
{"type":"wake","claim_id":"activation-42","wake_word":"Hey Arya","confidence":0.93,"volume":0.098,"heard_at":1794142800123}
```

| request field | meaning |
|---|---|
| `type` | Required; `"wake"`. |
| `claim_id` | Required nonempty string generated by the client; unique for each detection on this socket, including after timeout. The server echoes it unchanged. |
| `wake_word` | Required nonempty string containing the exact detected phrase. `"Arya"` and `"Hey Arya"` elect independently; do not replace both with a canonical assistant name. Clients must use identical spelling and case to compete in the same group. |
| `confidence` | Optional numeric detector confidence, on a 0–1 scale; higher wins. |
| `volume` | Optional numeric RMS amplitude of the detected wake audio normalized to 0–1, where 1 is full-scale amplitude (PCM16 RMS divided by 32768), not dB; higher wins. Omit it when unavailable. |
| `heard_at` | Optional numeric Unix timestamp in milliseconds at wake detection, not send time or a monotonic clock; earlier wins. Devices need comparable clocks for this tie-break to be useful. |

A wake request without nonempty string `claim_id` and `wake_word` receives
`{"type":"error","error":"bad_wake"}` without closing the socket. Invalid
optional numeric signals (non-numeric, non-finite, negative, or outside 0–1 for
confidence/volume) are treated as missing; omit unavailable signals.

The server responds on the requesting socket with one of:

```json
{"type":"wake_grant","claim_id":"activation-42","wake_word":"Hey Arya"}
```

```json
{"type":"wake_deny","claim_id":"activation-42","wake_word":"Hey Arya","winner_device_id":"device_a1b2c3d4","message":"Family"}
```

Both decisions echo the request's `claim_id` and `wake_word`. A denial may also
include `winner_device_id`, an opaque server device identifier for diagnostics;
clients do not need it to act on the decision.

Either decision may include `message`, a short display string of at most 32
characters that the server composes. It is optional; the server omits it when
it has nothing to say and never sends `null` or an empty string. On a denial it
is normally the name of the device that is answering, such as `Family`. The
server may say other things in it, such as the election's numbers while it is
being debugged ([server.md](server.md), "Wake decision message").

- A client with a text display shows `message` exactly as sent, with the
  indication for that decision ([animations.md](animations.md)): with
  `wake_denied` for a denial, and for the first 1.5 s of `listening` for a
  grant.
- The client does not interpret, translate, parse, or act on it. It may wrap
  or truncate it to fit its display, but does not rewrite it.
- A client without text ignores it.
- When a denial has no `message`, a client with text shows `Elsewhere`. It
  never shows a word of blame such as "Denied": the person did nothing wrong,
  another device is answering. A grant without `message` shows no extra text.

`claim_id` identifies a wake
detection, not a `turn_id`; wake decisions do not create a conversational turn.
The server sends one decision for each valid wake request.

### Election and configuration

With cooperative selection enabled, the first claim for an exact wake phrase
opens a collection window, configured by `arbitrate_wake_window_seconds`
(default **0.75 seconds**). Claims for that phrase received within the window
compete together. A claim after the window closes opens a new election;
different phrases elect independently. This groups reports by server arrival
time, not by transcript or client timestamp.

Choose one claimant by these tie-breaks in order:

1. Highest `confidence`.
2. Highest `volume`.
3. Earliest `heard_at`.
4. Earliest server arrival order.

An omitted optional signal ranks behind a reported signal at that tier. If all
clients omit the signals, arrival order decides. Wake-time ranking uses the
signals in the request; it does not wait for streamed audio or STT.

These are server/plugin settings, not fields of `start`. The existing names
are `arbitrate_enabled` (default `false`), `arbitrate_policy`, and
`arbitrate_wake_window_seconds`. The default policy is `wake_signal`, which
performs this ranked selection.
When arbitration is disabled, immediately send `wake_grant`, still echoing the
client's `claim_id` and `wake_word`.

`start.device_id`, `start.area`, and `start.person` are not supported selection
inputs. The existing `arbitrate_device_id` is an optional server-configured label prefix;
the server appends a unique socket identifier to keep candidates distinct. The assistant's `start.assistant_name`
remains separate from the exact detected `wake_word` phrase.

### Cooperating client flows

Start a **1000 ms** local monotonic deadline when sending `wake`. Buffer
microphone PCM throughout this wait, including speech after the wake word.
This is a maximum decision wait, not a mandatory extra second after a grant:
act as soon as the matching decision arrives. The server's collection window
(default 750 ms) is distinct from the client's one-second timeout. This leaves
only a nominal 250 ms for request/response transit and scheduling for the earliest
claimant; measure actual deployment latency. A larger collection window reduces
detector skew failures but claims arriving after it still open independent
elections. Keep the client deadline at 1000 ms and proceed on timeout.
Explicit saved server values such as `0.25` require a configuration update to
`0.75`; the new default does not replace them.

| outcome | client action |
|---|---|
| Matching `wake_grant` before the deadline | Flush buffered audio once, oldest first, then live PCM without dropping, duplicating, or reordering samples. Stream continuously through the activation, including thinking and playback. |
| Matching `wake_deny` before the deadline | Discard the activation buffer and resume local wake detection; do not stream it or play a listening tone. |
| No matching decision within 1000 ms | Proceed with the buffered activation exactly as on a grant: flush once, oldest first, then live PCM. Enter listening and play its local tone once. Do not send another `wake`, `cancel`, or `stop` for the timeout. |
| Late decision or decision for another `claim_id` or `wake_word` | Ignore it; never flush again, interrupt a timeout-opened activation, release an abandoned buffer, or reactivate a completed claim. |

A decision matches only the pending claim's `claim_id` and exact `wake_word`
on the socket that sent it. Compare the monotonic clock when handling the
decision with the deadline. At or after the deadline it is late, even if the
timer callback has not run yet: resolve the
timeout once and ignore the decision. Grant and timeout use the same one-time
buffer-to-live handoff; neither creates a second wake claim or cancel.

Timeout is not permission to override user intent or a failed connection.
Disconnect, mute, manual Stop listening, session close, `bad_wake`, or buffer
failure abandons a pending activation and discards its buffer. Cancel its
deadline; neither a queued timeout callback nor a later decision may reopen
the microphone. Never carry a pending claim or its audio to a replacement
socket. If any of these safety conditions holds at the deadline, do not stream.
These safety rules also apply during the buffer-to-live handoff: queued audio
and listening cues belong to the still-active activation on its original
socket, and cannot run after it has been stopped, muted, or disconnected.

Allocate enough buffer for the full one-second wait plus detector pre-roll,
including on ESP32. At 16 kHz PCM16 mono, the wait alone is 32,000 bytes.
If buffering fails, abandon the activation rather than silently dropping its
beginning. A later detection always gets a new `claim_id`. A grant reserves
nothing server-side; if the activation is abandoned, no release is needed.

Cooperating clients suppress duplicate requests when matching decisions arrive
in time. Timeout deliberately favors preserving the activation over exclusive
selection: multiple devices can proceed if their decisions arrive late or not
at all. The server still accepts audio after a denial or without a wake claim;
it does not enforce that client-side gate. This does not justify streaming
from clients that received a timely matching denial or from idle wake-word clients.

Check the client with identifiable pre-roll, waiting, and live PCM samples:

- A matching grant before 1000 ms flushes once and starts live audio immediately.
- A matching denial before 1000 ms sends no activation audio or listening tone.
- No matching decision by 1000 ms flushes once, then live audio, with no missing,
  duplicated, or reordered samples and no extra wake, cancel, or stop frame.
- A matching grant or denial at or after 1000 ms, including before a delayed
  timer callback runs, leaves the timeout-opened activation unchanged.
- A wrong ID, wrong phrase, or decision from an old socket cannot resolve the
  pending claim. A subsequent detection uses a fresh ID, even for the same phrase.
- Each abandonment condition above, just before the deadline or with its callback
  already queued, discards the buffer and prevents audio, listening cues, and
  reactivation by that callback or a late decision.
- Stop, mute, or disconnect during the buffer-to-live handoff prevents any
  remaining queued activation audio or listening cue from being sent or played.


## 9. Conversation output without user input

The server can start a turn while the client is idle: a reminder, a scheduled
follow-up, or another server event. No wake word, wake grant, or user
transcript precedes it, and wake selection does not gate it. The client need
not stream audio while idle to receive it.

Use the same playback lifecycle as ordinary replies:

| output available | server-to-client sequence |
|---|---|
| Agent run starting | `thinking` → optional `speaking` + PCM → `turn_done` |
| Speech already prepared | `speaking` + PCM → `turn_done` |
| Run fails or is interrupted | `error` or `interrupted`, followed by `turn_done` |

No synthetic user `transcript` or wake event is sent. Both `thinking` and
`speaking` must establish a turn even when no earlier frame exists for it.
A client waiting for a wake word must accept and play that output. For an
idle-originated turn, the server requests `next_action: "standby"`, or
`listen` when it wants an answer; do not open a user activation merely because
the server spoke. For a targeted outbound turn while idle, temporarily enable
microphone streaming for interruption/control detection when `thinking` or
`speaking` arrives, subject to explicit user mute. This requires no local
wake or arbitration. After the turn and playback drain, stop that temporary
stream and restore local wake detection unless an activation is now open.

Serialize outbound audio on each socket: never interleave the untagged
binary PCM of two turns. Output waits behind an active turn and its playback
drain; stale output is discarded instead of played late. Ordinary barge-in,
`cancel`, and state reports apply equally to these turns. A conversation's
output goes to the one device attached to it. It is never broadcast and never
runs a wake election.

An announcement is a message the server was given for this device by name, such
as a Home Assistant notification. It arrives as speech already prepared:
`speaking` + PCM → `turn_done`. The reply audio starts with the announcement
tone (`tones.md`), which the server renders. The same announcement can play on
several devices at once; each plays
its own copy and none runs a wake election.


## 10. Countdowns

A countdown is a timer that ends with a tone. It is set by asking the
assistant; the client sends no frames to create one. A countdown is always for
the device that receives it. A spoken reminder is not a countdown: it arrives
as an ordinary server-started turn (section 9).

The frame arrives when the countdown is set, not when it ends:

```json
{"type":"countdown","countdown_id":"countdown-9","deadline_unix_ms":1794143100000,"ring_seconds":900,"sound":"alarm-1","label":"tea"}
```

`deadline_unix_ms` is server time; convert it with the clock offset from `ready`
(section 2). `label` may be absent. A device with a screen shows the time
remaining and the label.

A `countdown` with a `countdown_id` the device already has and a different
deadline replaces it. This is how a countdown is extended or snoozed: if it was
ringing, stop the tone and count down to the new deadline. One with the same
deadline changes nothing: a ringing countdown keeps ringing.

A countdown can be cancelled, whether it is still counting or already ringing:

```json
{"type":"countdown_cancel","countdown_id":"countdown-9"}
```

### Ringing

At the deadline the device rings, whether or not it is connected. Every client
bundles four sounds: `alarm-1`, `alarm-2`, `alarm-3`, and `alarm-4`. Play the
one named in `sound`, repeating it.

A countdown is never rung late. A device starts ringing only within 5 seconds
of the deadline. If it could not, because it was off or suspended then, or
first learns of the countdown later, the countdown has ended without ringing.

The alarm keeps ringing until the first of:

- a local dismissal: a button or a tap on the device;
- `countdown_cancel` for it;
- a new `countdown` for it, which starts it counting again;
- `ring_seconds` of ringing.

The device tells the server about its ringing countdowns with the same
`countdown` frame type. Send it when the countdown starts ringing, and again
after each `ready` while it still rings:

```json
{"type":"countdown","countdown_id":"countdown-9","ringing":true}
```

When it ends, other than by a snooze, send it once more with `ended`:

```json
{"type":"countdown","countdown_id":"countdown-9","ended":true}
```

The frames carry no time. A countdown rings at its `deadline_unix_ms` and is
never rung late, so the server already knows when it started ringing. Ringing
does not change the device's voice state; a ringing countdown is shown
alongside it (`animations.md`).

### Reconnecting

The device keeps its countdowns and their time while disconnected; a dropped
connection changes nothing about them. It also remembers each countdown that
has ended until `ring_seconds` after its deadline.

After each `ready` the server sends every countdown it holds for the device
again, as ordinary `countdown` frames, including ones whose deadline has
passed. It cannot tell a device that kept running from one that restarted; the
device decides from what it has:

| The device receives `countdown` for | It |
|---|---|
| One it has, still counting, same deadline | Changes nothing. |
| One it has, ringing, same deadline | Keeps ringing. |
| One it does not have, deadline ahead or less than 5 seconds past | Counts down and rings as usual. This is a device that restarted before the deadline. |
| One it does not have, deadline more than 5 seconds past | Does not ring. Sends `ended`. This is a device that was off at the deadline. |
| One it remembers as ended: dismissed, or rung out, while disconnected | Does not ring. Sends `ended`. |

After each `ready` the device also sends, without waiting for those frames,
`ringing` for each countdown ringing now and `ended` for each that ended while
it was disconnected. A countdown the server does not send again is not
cancelled: keep it.

### Several at once

Two countdowns can ring at the same time, and the person cannot tell by ear.
The device rings them as one: a single sound, never two mixed, the `sound` of
the countdown that started ringing first among those still ringing. When that
one ends and another still rings, play the other's sound. A screen lists each
ringing countdown with its label and how long it has rung.

A local dismissal ends every ringing countdown, since the person cannot tell
which one they are stopping. `countdown_cancel`, a snooze, and `ring_seconds`
end one; the sound continues while another rings. Each countdown that ends gets
its own `countdown` frame with `ended`.

### The `cancel` wake word

A device that can detect wake words listens for a second one, `cancel`, next to
the assistant's. It is detected on the device and needs no election:

| Heard | The device |
|---|---|
| `cancel` during a turn or while an activation is open | Sends `heard` (section 4). The server also hears it as speech. |
| `cancel` at any other time | Does nothing. |

The `cancel` wake word never ends a countdown, ringing or not. An alarm ends
with the device's button or tap, or by asking the assistant.

### Talking during an alarm

The assistant can speak while an alarm rings. When a reply plays, or the wake
word is heard, duck the tone: keep it playing, quiet enough that speech is
clearly heard over it, and bring it back to full volume when the exchange is
over. A reply or a wake word does not end the alarm and does not restart
`ring_seconds`. "Hey Arya, snooze five minutes" and "Hey Arya, stop" are
ordinary requests; the server answers them with a new `countdown` or a
`countdown_cancel`.

After the alarm ends, return to the state
the device was in before; ringing does not open a user activation.


## 11. Changing the chat model on an attached voice connection

Model discovery and selection both use the existing authenticated voice
WebSocket. No additional client HTTP request or authentication flow is needed.
A client requests the model catalog by setting `models: true` in `start`:

```json
{"type":"start","assistant_name":"Arya","device_name":"Office Mac","models":true}
```

Only Boolean `models: true` includes `model_catalog` in `ready`. If `models` is
omitted or false, skip the lookup and omit the catalog. This does not affect
audio or model selection through a `command` frame.

With `models: true`, the response includes:


```json
{"type":"ready","model_catalog":{"model":"agent","provider":"litellm","providers":[{"slug":"litellm","name":"LiteLLM","models":["agent","beta"]}]}}
```

The example omits the other normal `ready` fields. Clients reuse this catalog
for the connection. There is no separate catalog request, request ID, or refresh message.
`model` / `provider` describe the server's default inventory selection; provider
entries expose only display names, slugs, and model IDs. No upstream credentials
or provider configuration are returned. Unconfigured providers are excluded.
The server reuses its inventory API internally. If lookup fails or exceeds eight
seconds, `model_catalog` contains `{"providers":[]}` and voice remains available.
A new connection receives a new catalog only if its `start` requests one.

Every `ready` includes `current_model`. To refresh it, send `{"type":"current_model"}`.
The response has the same object:

```json
{"type":"current_model","current_model":{"model":"beta","provider":"openrouter","reasoning_level":"high","reasoning_override":"high","reasoning_support":"supported","reasoning_levels":["low","high"],"pending":false}}
```

Change the model, effort, or both with an ordinary command:

```json
{"type":"command","name":"model","args":["beta","--provider","openrouter","--session"]}
{"type":"command","name":"reasoning","args":["high"]}
{"type":"command","name":"model","args":["beta","--provider","openrouter","--reasoning","high","--session"]}
```

Send `["reset"]` to either command to restore its default. For a model, this
restores the configured voice default if present, otherwise the gateway default.
The server replies with `type:"command"`, the name and arguments, Hermes's
reply text or an error, and the confirmed `current_model`. A refusal can arrive
as reply text. Display the returned selection, including after a reconnect.

A write waits for the current run and takes effect before the next submission.
Speech can finish playing. While it waits, reads report the confirmed values with
`pending:true`. A competing write receives `error:"change_pending"`. On connection
replacement a queued, undispatched change is dropped. A dispatched change settles
before the replacement receives its snapshot.

`reasoning_override:null` follows the default. `reasoning_level:null` means the
effective level is unknown. Offer the advertised `reasoning_levels` whenever the list is non-empty and
support is not `unsupported`. `unsupported` identifies a route that explicitly lacks reasoning
controls. `unknown` means Hermes has no confirmed levels for the model; a non-empty
list then holds the levels the gateway accepts, not confirmed for this model. Offer
them, marked "Not confirmed for this model", and allow reset. `unknown` with an
empty list means there is nothing to offer.
Model and provider can be null when their identity is unknown.

## 12. Mute and volume

The device owns its microphone mute and its playback volume. It reports both to
the server, and the server can set either, for example when Home Assistant asks
it to over an admin connection ([admin spec](admin.md)).

Report both after every `ready`, and again whenever either changes, whatever
changed it:

```json
{"type": "controls", "muted": false, "volume": 0.4}
```

| field | what it is |
|---|---|
| `muted` | Boolean: whether the device is muted (section 4). |
| `volume` | Number from 0 to 1: the volume of everything the device plays, which is replies, tones, and countdown sounds, on the scale the device's own volume controls use. 0 is silent and 1 is its loudest. |

The server sets them by sending the same frame with only the fields to change:

```json
{"type": "controls", "muted": true}
```

Apply it, then send your own frame with the values you now have, even when
nothing changed. A request the device cannot apply, such as unmuting past a
hardware switch, is answered with the unchanged value.

- `muted: true` mutes exactly as the device's own control does. `muted: false`
  unmutes into standby.
- `volume` takes effect at once, including on audio that is playing.
- Neither plays a tone or changes a turn.
- Ignore a `muted` that is not a Boolean and a `volume` that is not a number
  from 0 to 1; apply the other field.

A device with no volume of its own to set sends no `volume` and ignores the
server's.

## iOS client behavior

The following describes the iOS client, including platform-specific behavior.

### Experience

- Animated voice orb responds to real microphone and reply loudness. Every state in the [animation spec](https://github.com/Keryxion/hermes-converse/blob/main/specs/animations.md) has explicit text, the spec colour and its motion: connecting (blue breath), reconnecting (orange double pulse), standby, arbitrating (orange 1 s breath while a wake claim waits), wake denied (steady red for 1.5 s, then standby; a timeout enters listening), listening (steady green with the microphone meter), thinking (orange orbit), speaking (speaking blue, driven by the reply level) and error (fault-red pulse). The pinned header mark carries the same colour and motion, so the state stays visible when the orb has scrolled away. Mute shows a red microphone-off badge beside the state. Reduce Motion shows each state as a static colour with its label. The device reports `arbitrating` and `wake_denied` in its `state` frames, outside a turn.
- Persistent header and bottom controls keep state and microphone status visible while reading older messages. In standby with wake listening enabled and a nonempty active wake phrase, the top-left header status reads **LISTENING FOR <PHRASE>**, using the actual active phrase rather than generic wake-word text or the assistant name. The complete displayed header caption is uppercase (for example, **LISTENING FOR HEY ARYA**), matching the other header statuses and the macOS conversation header. Uppercasing is presentation-only: stored spelling and case, server-managed phrase data, cooperative claims, and detection remain unchanged. It follows successful server-managed phrase changes; a pending or failed switch keeps the active phrase. Muted, listening-disabled, microphone-reconnecting, and no-phrase states retain their existing status and never show a blank or misleading **Listening for** label.
- Automatic transcript scrolling disengages when you scroll up and re-engages when you return to the latest entry, with a Jump to latest control while you are away from it.
- Selectable text, timestamped entries, on-device session history, deletion, and system sharing.
- Native voice processing for echo cancellation, negotiated input/output sample rates, Opus in both directions (Apple's codec, 20 ms packets, 24 kb/s, DTX off), ordered microphone sends, queued playback, and server-driven barge-in.
- Mute removes the microphone tap and stops wake detection; the connection stays up and replies still play. Backgrounding stops capture; an audio interruption or a disconnected audio device reconnects in standby. Wake detection runs on-device in the foreground with the server-managed wake phrase; no background recording.
- Reduce Motion, Dynamic Type, accessible button labels, and state-change haptics.
- API key in device-only Keychain; session files protected by iOS complete file protection. No keys in URLs. HTTPS is required, including for LAN gateways.

### Connection, Talk and Mute

Arya behaves like arya-macos in wake mode. There is no session to start or end.

- **Always connected.** With a gateway and key saved, Arya connects when it opens and when it returns to the foreground, and waits in **standby**. A dropped connection is retried after 2 seconds, doubling to a 30-second ceiling. A rejected key or start settings, an unavailable conversation, and a replaced attachment are not retried; saving Settings or **Reconnect now** tries again. The screen stays awake during an active listening, thinking or speaking exchange. Standby (including wake detection, arbitration and denial), connecting, reconnecting, idle, disconnected, error and preview allow normal iOS auto-lock. **Stop listening** and **Mute** release the screen-awake lock even if a reply continues; its later state changes do not reacquire the lock for that stopped exchange. There is no keep-awake setting. Auto-lock can suspend capture and the socket; wake detection and reply delivery while locked are not guaranteed. iOS still suspends the app in the background: there is no background audio mode, so "always" means while Arya is open.
- **Standby.** Connected, not sending microphone audio. The microphone feeds the on-device detector only while listening is enabled. Replies and announcements from Hermes still play. A granted wake plays the rising listening cue; hearing the wake phrase again during an open exchange plays the same cue without another claim or a state change. During reply playback the wake phrase stays silent to avoid chiming at Arya's own voice.
- **Talk** does what a granted wake phrase does, without arbitration: it opens an exchange and streams the microphone. During a reply it interrupts first. Hold **Talk** for 0.3 seconds to use push-to-talk: pauses do not end the request, and releasing sends it. Quick taps and wake phrases keep normal endpointing. The same button reads **Stop listening** while streaming the microphone; tapping it sends a request already spoken and stops listening with the wake phrase still armed, while an active reply keeps playing. It never stops the assistant: **Interrupt reply** is the control that cancels a reply. Holding it uses PTT from either state.
- On iOS the composer stays at the bottom of the conversation and follows the top of the keyboard. Its trailing button shows Talk for an empty or whitespace-only draft and supports both tap and push-to-talk. While the microphone streams, Stop listening remains available even with a draft. During a hold, the same control stays under the finger until release. Typing or pasting only edits the draft. Once capture ends, a nonblank draft shows the send arrow and requires a separate tap to submit. Typing during reply playback leaves the reply playing, and Interrupt reply remains available. The composer uses a compact single-line height until the draft wraps. While editing, the user can hide the keyboard by tapping the transcript, tapping the keyboard-dismiss button, or scrolling toward earlier messages. Each dismisses the keyboard and preserves the draft.
- **An exchange ends** on `next_action: "standby"` after the reply drains, a stop phrase, **Stop listening**, or the silence setting. All four return to standby with the wake phrase still armed. None of them mutes. A quiet falling tone confirms the exchange has ended, including after a spoken sign-off; it stays silent while muted, on reconnect, and after an unsolicited reply that did not open an exchange.
- **Mute** turns off the microphone and wake detection and nothing else. The socket stays open and replies still play. Only Unmute leaves it, and returns to standby; Talk does nothing while muted. Mute is kept across reconnects and is never saved, so Arya always opens unmuted.
- **Return to standby after silence** (5 seconds by default; Off and 3 to 120 seconds available) is kept on the device and never sent to the server, the same meaning as "Sleep after" on macOS. It applies whenever Arya is listening, including after a wake with nothing said. Listening that Talk opened waits four times the setting, 20 seconds by default, for your first request; after that request, and after a wake phrase, the setting applies as it is. Off was the default before 5 seconds was, and saving Settings stored it, so an Off saved by an earlier build becomes 5 seconds once on the first launch of this one; Off chosen after that is kept.

The transcript on screen continues across reconnects. **More actions -> New Session** in the fixed header starts a new server session; earlier conversations remain in history.

### Voice transcripts

Arya requests `start.transcripts: true` and records the gateway’s `ready.transcripts` response. Server-sent `transcript` frames use `role: "user"` or `role: "assistant"` and a `turn_id`. Assistant text arrives ahead of its audio in pieces, appended in order so the words are on screen as they are spoken; a closing frame with empty `text` and the reply’s `message_id` completes it, and a user transcript is one frame with `message_id`. Text never flushes playback or changes the current voice phase. Turn rows are keyed by the server’s `turn_id`, so a turn that continues on a new connection keeps its row.

Arya catches up after being away. It keeps the `message_id` of the last transcript shown for each gateway, assistant and device name, across relaunches and New conversation, and sends it as `after` in `start` (omitted the first time, when the server replays the most recent 20). Replayed transcripts (`replay: true`) arrive right after `ready` and are display only: they start no turn, timer, thinking cue, audio or microphone change. A replayed reply replaces any pieces already shown for its turn. Reconnecting during a turn replays the running reply's text so far as one assistant frame with `replay: true` and no `message_id`: that snapshot replaces the pieces shown for its turn but neither completes the reply nor moves the cursor, and the rest of the turn appends to it live, ending with the closing `transcript` that carries the reply's `message_id`. A replayed frame that does carry a `message_id` is a message of the conversation and is complete. A replayed question with no reply and no turn running is marked “Not answered” until its turn shows up live. A dropped connection does not end a turn: the reply in progress is marked “Connection lost”, not failed, and is completed by the replay or by the turn continuing live after reconnecting. Nothing is spoken later and no request is resent. Silent turns produce no fabricated reply entry; audio without text is labeled as audio-only. If the gateway declines transcript delivery, voice continues and the conversation view explains that text is off.

Reply text describes speech prepared by Hermes, not necessarily everything heard before interruption. Each reply retains its interrupted/failed status beside the text and in shared copies, including after local cancellation or delayed text. Text delivery never reopens a retired audio turn. Turn IDs are scoped to each connection so reconnects cannot merge separate replies; delivery tracking retains only the latest 64 turns. This implements the merged [optional voice transcript contract](https://github.com/Keryxion/hermes-converse/pull/58); reconnect history is separate work. Transcript text stays in local history and sharing and is excluded from telemetry.

#### Local history storage

Arya stores its on-device session history in SQLite (`Application Support/History/sessions.sqlite`) instead of rewriting the entire `sessions.json` history on each update. Only the changed conversation or entries are written; past conversations are not rewritten as the current transcript grows. Storage preserves the current conversation and entry identifiers, ordering, timestamps, roles, text, turn and message IDs, reply status, audio, tool-call, unanswered and connection-lost information needed by the existing history, transcript and sharing views. Demo conversations are never saved. On iOS, the private history directory, database and SQLite companions (`-journal`, `-wal`, `-shm`) retain complete file protection. Creation uses protected Foundation writes and Apple's `SQLITE_OPEN_FILEPROTECTION_COMPLETE` flag (`0x00100000`); existing companions are reprotected before opening. Native macOS tests use ordinary atomic file creation instead of requesting iOS file protection. This does not weaken iOS protection.

The history list, sharing and deletion retain their existing behavior, including the restriction on deleting the active session. New Session and server-reported new sessions keep the earlier transcript in history and start a fresh conversation. Transcript updates, replay, reply-status changes and deletion remain durable across relaunch; a delayed write must not resurrect a deleted conversation or overwrite newer changes. Catch-up remains scoped to gateway, assistant and device as described above. A persisted catch-up cursor must not advance past transcript content that failed to persist, so a later reconnect can recover it rather than silently skip it.

There is no import or migration of `sessions.json`: existing local JSON history is not shown after the switch and its loss is accepted. The old file is not treated as a fallback history store. On the first launch using SQLite, discard the old local catch-up cursors so they do not claim that transcripts absent from the new store were saved; normal first-connect server replay still applies. An unreadable database or a failed read or write must not prevent voice startup or the ongoing session; report a local history error without exposing transcript content in diagnostics, and preserve any recoverable history rather than silently replacing it. A storage failure must not be presented as a successful save or deletion.

An explicit current-session identity commits with the conversation snapshot and scoped catch-up cursor. Launch restores that identity, not the newest history row; a database without a current marker shows its archives without guessing which is current. New Session clears the marker and cursor; an explicitly empty fresh session or deleting the current row cannot resurrect an archive. An unavailable initial read is retried on foreground/protected-data recovery without letting an empty in-memory transcript clear recoverable current history. Preview never replaces the persisted current session.

Conversation snapshots and their scoped catch-up cursors commit in one transaction. Failed saves remain in memory for retry; a successful later save includes those earlier changes before advancing a cursor. Only the changed conversation rows are written. Deletion updates the history list only after commit. The history button indicates storage errors, with a content-free explanation in History. The database closes before protected data becomes unavailable and retries pending saves when protection is lifted or the app returns to the foreground. Malformed rows are isolated while recoverable rows and the original database remain on disk.

`bash scripts/test_history.sh` runs native SQLite regressions for metadata and sharing, ordering, scoped cursors, changed-row writes, failed-write rollback and retry, New Session cursor reset, deletion after failed saves, locked storage, damaged payload isolation, and unreadable-database preservation. It also checks explicit current identity, empty-session marker retry, atomic marker rollback, deletion and corruption. CI runs this alongside the transcript checks. `bash scripts/test_relaunch.sh` creates a fresh simulator, terminates and relaunches the actual app without reseeding, and checks both current and archived transcripts; its simulator, log and result bundle are preserved. The regular UI runner invokes these isolated tests separately. The native history harness also checks directory, database and real journal/WAL/SHM protection attributes when compiled for iOS. Simulator attribute checks do not establish physical-device lock behavior; the device checks below remain required.

Acceptance checks for the implementation:

- Relaunch after live and replayed updates and verify entry order, metadata, reply status, history and shared text; updates to one conversation do not rewrite unrelated history.
- Exercise New Session, server-reported new session, deletion including the active-session guard, demo mode and a pending write racing deletion; relaunch and verify the results.
- Verify catch-up after a failed or interrupted save does not skip unsaved transcripts, and remains scoped to the correct gateway, assistant and device.
- Start with existing JSON history and verify it is not imported; exercise database read/write failure and unreadable storage without blocking voice or exposing content in diagnostics. Verify file protection applies to the database and journal files.

The connection preserves reverse-proxy path prefixes and uses `hermes-voice-v1` and `hermes-key.<key>` WebSocket subprotocols. Its first frame is `start` with `audio_format: "opus"`, `input_rate: 16000`, `output_rate: 24000`, `assistant_name`, and `device_name` directly in `start`. A `4503 audio_unavailable` close means the server cannot set that format up, for example Opus with no codec installed, so the app reconnects asking for `pcm16`, which every server provides, and keeps asking for it for the rest of the run; microphone audio is then sent as 30 ms blocks of little-endian mono samples at `input_rate` and reply audio is played as samples at `output_rate`, with no encoder or decoder in between. It omits `profile` entirely and discards the legacy saved profile. The listener selects the Hermes profile. `quiet_interval` is 1 when the return-to-standby setting is on, so the server reports silence every second, and 0 when it is set to Off. The saved threshold (3/5/10/30/60/120 seconds) stays on the device ([hermes-converse PR #183](https://github.com/Keryxion/hermes-converse/pull/183)). Reports below it do nothing; the first valid cumulative `quiet_seconds` report at or above the threshold ends the exchange and returns to standby, only in the listening phase (after Talk, only once a turn has started), and never during thinking/tools, speaking, or playback drain. No wall-clock silence is inferred from an open socket. Recording starts only after `ready`. `thinking` marks the active-turn boundary. Transcript frames are presentation metadata and do not change the audio phase. Turns are correlated by `turn_id`; cancelled and superseded turns cannot restart playback or interrupt a newer turn. During a turn Arya shows the latest `state` the server sends for it; one that arrives while reply audio is still playing applies once that audio has drained, and one for a new `turn_id` starts that turn. `thinking`, `speaking`, PCM, and approval frames do not change the state. The client reports the state it shows with a `state` frame each time it changes ([client spec section 4, "The turn's state"](https://github.com/Keryxion/hermes-converse/blob/main/specs/client.md#the-turns-state)), with the `turn_id` of the turn the change belongs to and none for a change outside a turn, such as standby after a quiet period. Leaving `speaking` is how the server learns the reply's audio has played or been discarded, so it is reported only after the local speaker has drained or the queued audio has been discarded. `turn_done.next_action` is `listen`, `standby` or `mute`, the three states of the microphone; any other value counts as absent ([hermes-converse PR #173](https://github.com/Keryxion/hermes-converse/pull/173), "Handling `turn_done.next_action`"). With none, the microphone stays as it was: listening after an open exchange, standby after released push-to-talk or a reply the server started while Arya was idle, muted if muted. `listen` opens an exchange from standby with no wake claim. It is ordinary listening with no time limit of its own: the silence setting ends it if it is on. While muted it does nothing. `standby` ends the exchange. Both apply only after drain; standby keeps the socket and keeps the wake phrase armed. A failed turn, or one this device cancelled or ended with a command, leaves the microphone as it was; one interrupted because the person spoke leaves Arya listening. Either replaces an earlier `turn_done` for the turn whose `standby` or `listen` had not been applied yet; once an ending has been applied, later frames for that turn are ignored, as is `next_action` for a turn Arya never saw start. While Talk is held the button governs the microphone, and an ending that arrives then is applied on release; `mute` alone still applies at once. Nothing a turn sends unmutes, and Unmute always lands in standby: during a reply it streams for interruption only, except after released push-to-talk, which sends nothing during its reply. A muted device reports `standby`. The listening tone (523 Hz then 784 Hz) plays on every entry to listening. `next_action: "mute"` ([hermes-converse PR #175](https://github.com/Keryxion/hermes-converse/pull/175)) is the exception: it mutes on receipt, exactly as the Mute button does but without `commit`, while the reply keeps playing; only Unmute, or a `controls` frame with `muted: false`, undoes it. It ends the exchange as standby does: after Unmute the device waits for the wake phrase or Talk. Mute does not cancel a reply or close the WebSocket; incoming replies and updates remain available. Mute while listening sends `commit`, so a request already spoken still runs instead of waiting for a pause the server will never hear; with nothing said the server ignores it. Mute is separate from conversational phase and socket state. Arya reports mute to the server with `{"type":"controls","muted":false}` after every `ready` and whenever it changes, and the server sets it with the same frame ([client spec section 12](https://github.com/Keryxion/hermes-converse/blob/main/specs/client.md#12-mute-and-volume)): `muted: true` is the Mute button and `muted: false` is Unmute, with no tone, and Arya answers every such frame with the mute it now has. iOS gives an app no playback volume of its own to set, so Arya sends no `volume` and ignores the server's. Backgrounding stops microphone work without deliberately closing the socket. iOS may suspend execution or disconnect it; foregrounding re-arms the wake phrase and reconnects if needed, in standby. There is no background-audio keepalive or promise of delivery while suspended. These controls do not add APNs or notification support. `thinking` starts a turn and repeats approximately every five seconds under the [progress contract in hermes-converse PR #74](https://github.com/Keryxion/hermes-converse/pull/74). Repeated frames update the cumulative number of tool calls started, displayed in the session, without resetting speaking/playback or microphone routing. A quiet, rounded nonverbal tone plays on entering thinking and for each repeated `thinking` frame while thinking is shown; progress during speech stays silent. Counts reset per turn; stale/completed/cancelled frames are ignored. Active turns have a 30-second inactivity allowance, refreshed by matching progress, speech, PCM, or transcript delivery, with no absolute client turn limit. Terminal turns stop the inactivity check even during local playback drain. Legacy `working` keepalives remain supported for older servers. The local cue uses a separate AVAudioPlayer, leaving the voice engine’s reply graph and state reports unchanged. Turn errors appear in the transcript and leave the connection available for another turn.

**Send now** sends `{"type":"endpointing","commit":true}` to endpoint an utterance, as do Mute and **Stop listening** while a request is being spoken. **Interrupt reply** flushes local playback and sends `cancel` for the current turn while retaining the socket and server history. A settings reconnect closes the socket, after frames already queued and within a one-second shutdown limit; there is no `stop` frame, and no `cancel` either, since nobody asked the assistant to stop: a turn still running finishes at the server without being spoken.

#### Cooperative wake integration

The protocol follows the [Hermes client spec](https://github.com/Keryxion/hermes-converse/blob/main/specs/client.md).

Connection settings separate the assistant's spoken name and the unique device label from the server-managed exact wake phrase. First setup uses Hey Arya. Server updates and restarts preserve the exact active spelling and case for cooperative claims; Stop listening disables capture.

The app bundles one wake phrase, Hey Arya, as an openWakeWord ONNX model run through onnxruntime 1.24.3; any other phrase comes from the voice server (see below). The active head runs at the 0.5 default threshold with three confirmation frames. Detection runs only while connected in the foreground; the connection is opened automatically and waits in standby. The detector consumes the existing AudioStream tap; it does not create a second audio engine or change the audio session. ONNX inference runs off the main thread with bounded input backlog, and non-16 kHz input is resampled for the model only. The upstream PCM and pre-roll remain at the negotiated rate. Two seconds of detector pre-roll plus up to one second of decision-wait PCM are retained. On detection, the client sends a unique claim and releases buffered PCM on a matching grant or at the 1000 ms monotonic deadline. A denial discards the buffer without closing the socket. A grant lasts across follow-up turns, including continuous audio during thinking and playback. Explicit mute removes capture, cancels a pending claim, clears local detector audio, and prevents queued PCM from replaying on unmute.

A repeated wake during an active exchange cancels the current turn, except while a reply is playing: the wake detector keeps hearing every frame so it stays warm, but a wake word heard during playback is ignored, since Arya says its own name and its voice reaches the microphone. Speaking over a reply still interrupts it at the server. A bundled `cancel` head (the experimental standalone model from Keryxion/wakewords, without its host utterance gate) runs beside the wake phrase; during a turn or an open activation it sends the diagnostic `{"type":"heard","wake_word":"cancel"}`, which the server only records, and at any other time it does nothing. It never cancels a turn or ends a countdown. Interrupted/cancelled/error audio is discarded, and the client then reports the state it is in for that turn: listening after the person interrupted, otherwise what it was before. A successful `next_action: standby` or stop phrase returns to standby and local wake detection, keeping the socket and server history. Talk resumes on the same connection.

Connection identity is read from top-level `ready.recipient_id`, `assistant_name`, and `device_name`. No `arya-v1` extension is sent or expected, and the UI does not claim that history was restored. Conversation ownership and persistence belong to Hermes. Local transcript history records only entries received by this device. Reconnect does not replay an uncertain utterance. Attachment replacement, invalid start settings, and unavailable-conversation close codes have explicit messages.

Ordinary conversation output in section 9 is supported without a user transcript or wake grant. Announcement scheduling and timer/alarm protocols remain proposed extensions and are not negotiated. Ordinary unsolicited thinking/speaking frames can establish a turn while idle; temporary microphone monitoring respects explicit mute and returns to standby after drain when instructed.

### New conversation

**More actions -> New Session** in the fixed header starts a new session while connected; there is no separate trash-can button. It preserves the existing command path: it sends `{"type":"command","name":"new"}` ([client spec, Commands](https://github.com/Keryxion/hermes-converse/blob/main/specs/client.md#commands)) and Hermes starts over; the earlier conversation stays in your history and in Hermes. Commands are named without their slash, with optional `args`. The server’s `reply`, or a `bad_command`/`unknown_command`/`failed` error, is shown in the conversation and never spoken. After each `ready` Arya asks for the `commands` list, for a command menu later. The server then closes with `4410 conversation_changed`, which Arya treats as “reconnect at once”, not an error. When `ready` says `new_session: true` (after `new` here, or a conversation cleared anywhere else, such as the Hermes web UI), Arya archives the transcript on screen, starts a fresh one, and forgets its catch-up cursor.

New Session retains `!store.canRunCommands || store.commandPending` as its disabled condition: it is unavailable without an active, non-connecting client, in demo mode, or while a command is pending. One tap sends one command; closing or reopening the menu does not clear pending state or resend it. The command reply/error or connection lifecycle settles pending state as before. Moving the action does not clear local history early, grant approval, auto-answer a pending approval, or bypass Hermes's access/confirmation policy. Existing approval cards and spoken answers remain available; their offered choices and resolution rules are unchanged. The app's direct command frame is distinct from the assistant's `command` tool, whose server spec requires per-call approval and defers a new session until its final reply plays.

### Approvals

When the assistant needs permission before it acts, the server asks out loud and sends `approval_request` ([client spec, Approvals](https://github.com/Keryxion/hermes-converse/blob/main/specs/client.md#approvals)). Arya pins a Review request button under the header. It opens a scrollable sheet with the full summary, command, and each offered choice: Allow once, Allow for this conversation, Always allow, Deny. A tap sends `approval_response` once; you can also answer out loud. `approval_resolved` closes the box whatever the outcome. The summary and command are only displayed, never acted on, and telemetry records the offered choices and the outcome but never their text. Boxes belong to one connection: after reconnecting the server asks again for anything still pending, so an old choice is never resent. The server's `state` frames say what to show: speaking while the question plays, listening once it is waiting for the answer (standby while muted), and thinking once the answer is taken, with the thinking tone. `approval_request` and `approval_resolved` only open and close the box.
### Countdowns

Ask the assistant for a timer and the server sends a `countdown` ([client spec section 10](https://github.com/Keryxion/hermes-converse/blob/main/specs/client.md#10-countdowns)). The deadline is converted to this phone’s clock with the offset measured from `ready`’s `server_recv_unix_ms`/`server_send_unix_ms`. The session screen shows each countdown’s label and time left. At the deadline the phone rings, connected or not, with the named sound (`alarm-1` to `alarm-4`, synthesized to match arya-macos) on repeat, and shows **Stop alarm**. When it starts ringing the app sends `{"type":"countdown","countdown_id":…,"ringing":true}`, and again after each `ready` while it still rings; no time is sent, since it rang at its deadline. It rings until Stop alarm, `countdown_cancel`, `interrupted` naming the countdown, a new `countdown` for it (a snooze or extension, which counts down again), or `ring_seconds`, and then sends the same frame with `"ended":true`. That is sent after the next `ready` if disconnected, and never for a snooze or a cancel before ringing. Several ringing at once play one sound, never two mixed: the `sound` of the countdown that started ringing first among those still ringing. Stop alarm ends every ringing countdown, with an `ended` frame for each; `countdown_cancel`, a snooze or `ring_seconds` ends one, and the sound continues while another rings. The screen lists each ringing countdown with its label and how long it has rung. A wake claim, a reply, or the microphone being open during the ring ducks the tone instead of stopping it, the whole exchange rather than only the spoken part, matching arya-macos. A ringing countdown changes nothing about the microphone: in standby only the on-device wake detector hears it, and while listening it streams as usual. The server’s resend after `ready` changes nothing. A deadline missed by more than 5 seconds, because the app was closed or suspended, is not rung late. Countdowns are not saved: the server sends them again after `ready`.

A deadline missed while the phone was locked or the app suspended is dropped without a `countdown` report. A locked or backgrounded phone does not ring: that needs notifications ([#23](https://github.com/Keryxion/arya-ios/issues/23)). The `cancel` wake word from section 10 is not implemented yet.

### Chat model

Arya requests the catalog with `start.models: true`. **More actions → Model** shows searchable models grouped by provider. Selecting a row sends the ordinary `model` command with the model ID, `--provider`, provider ID, and `--session`. **Server default** sends `model reset`. The checkmark reflects the route in the gateway’s `current_model` snapshot, including after a refusal or reconnect. Both pickers require this snapshot. A change applies to the next turn while current audio continues playing.

#### Header menu and reasoning effort

The three-dot **More actions** menu groups **Model**, **Reasoning effort**, **New Session**, and **Connection settings**. Session history remains a separate header action; model selection stays out of the bottom conversation controls, following [PR #132](https://github.com/Keryxion/arya-ios/pull/132). The menu remains usable when one action is unavailable. Pending changes and errors are visible on More actions, with an accessible status, and remain inspectable after closing and reopening the menu.

The picker uses the next-turn reasoning protocol in [Hermes Converse #202](https://github.com/Keryxion/hermes-converse/pull/202). On older gateways it shows an availability message. A gateway that supports the protocol supplies the route, levels and confirmed preference.

**Reasoning effort** opens a selection view showing the server-confirmed current preference, its effective value when known, and only the choices supported for the confirmed model/provider. The server supplies both the capability and actual accepted level identifiers; iOS does not infer support from model names, provider names, reasoning-token counts, or a bundled capability table. Unknown capability and explicitly unsupported capability are distinct unavailable states with an explanation, never a guessed list of levels. A server-default choice is offered only when the server contract defines how to clear an override and reports the resulting effective/default state. Missing support never blocks voice, Model, New Session, history, or settings.

Selecting an effort sends the ordinary `reasoning` command with a single level or `reset`. The gateway echoes the command name and arguments and supplies a fresh `current_model` snapshot. After a timeout Arya requests `current_model` and waits for any pending change to settle before enabling a retry. Reconnecting reads the new session snapshot without replaying a selection.

Effort applies at the next user-turn submission; already-submitted turns keep their snapshotted setting. Changing effort never starts a conversation, resets history, reconnects, interrupts capture or reply playback, changes wake/listening intent, or alters another device's preference or global configuration. A confirmed model change invalidates the old effort capability until the server confirms the new model's supported levels and current/effective effort. The client cannot submit effort against a model change still pending.

##### Acceptance checks

- Open More actions on a narrow display and with VoiceOver: Model, New Session and settings are reachable, history remains separate, and no standalone trash or bottom model row consumes conversation space.
- Exercise New Session connected, connecting, disconnected, in demo, and command-pending. A duplicate tap/reopened menu sends no second command. Verify reply/error display, existing approval/refusal behavior, and archive/cursor reset only on the server's `new_session` response.
- Levels are offered whenever `reasoning_levels` is non-empty and `reasoning_support` is not `unsupported`; under `unknown` they are the gateway-wide `/reasoning` levels, marked "Not confirmed for this model", and reset is allowed (see [hermes-converse #202](https://github.com/Keryxion/hermes-converse/pull/202)). With support absent or `unsupported`, or `unknown` with no levels, show the correct explanation and no fabricated levels; normal voice and all unrelated actions still work.
- With server support, verify only advertised levels, confirmed/default/effective state, pending and error visibility, rejection, timeout reconciliation, Retry, stale/out-of-order acknowledgements, reconnect, and a model switch that changes the available levels. No unconfirmed choice receives a checkmark.
- Change effort during an active reply: playback/capture/wake and conversation identity remain unchanged; the submitted turn keeps its setting and the next submitted user turn uses the confirmed new one. Verify server and client halves separately before a device acceptance claim.

### Client telemetry

Connection → Diagnostics configures an optional OTLP/HTTP **traces endpoint**. Export is off by default: the setting starts empty. Enter the collector base URL (for example `http://otel.z13.org:4318`, which exports to `/v1/traces`) or a full custom endpoint path to enable export. An optional Authorization header is stored separately in Keychain; it is never reused from the Hermes API key. Clear the endpoint for local-only diagnostics. Saving changed connection or diagnostic settings during a session reconnects it in place, keeping the conversation and an explicit mute. The supplied collector accepts HTTP/protobuf at `http://otel.z13.org:4318/v1/traces`; `https://otel.z13.org` is the Grafana UI. A domain-scoped ATS exception permits the approved HTTP collector at `otel.z13.org:4318`; other collector hosts require HTTPS.

The official OpenTelemetry Swift SDK/exporter emits service `arya-ios`, with `client.kind: ios` and the app version/build on the resource. It records what [client tracing](https://github.com/Keryxion/hermes-converse/blob/main/specs/client_tracing.md) asks for, under the client spec’s field names so each record matches the server’s:

| Span | Attributes |
|---|---|
| `voice.connection` | `device_name`, `session.id`, `connection.connect_ms` (socket open to `ready`), and how it ended: `connection.end` is `closed` with the server’s `close.code`, `lost`, or `stopped`/`failed` when the client closed it (`close.code` 1000, plus `error.code` for a failure) |
| `voice.wake` | `device_name`, `session.id`, `claim_id`, `wake_word`, and exactly one `wake.outcome`: `granted`, `denied`, `timeout`, or `abandoned` with `wake.reason` `disconnected`, `cancelled`, `buffer_overflow` or `bad_wake`. A late decision, or one for another claim, does not change it. The span runs from sending the claim to its outcome. |
| `voice.turn` | `device_name`, `session.id`, `turn_id`, and `claim_id` of the granted wake that opened the exchange, kept through follow-ups and barge-ins until the device returns to standby. A valid W3C `traceparent` from Hermes makes it a child of the server’s turn. |
| `voice.playback` | `turn_id`, `playback.first_audio_unix_ms`, `playback.last_audio_unix_ms`, `playback.drained_unix_ms` (after the last audio, when leaving `speaking` is reported, not at `turn_done`), and `playback.outcome` |

Smaller events record wake scores, turn lifecycle frames, mute, and aggregate audio-byte/queue measurements. Reply status events carry the turn ID, requested status and cause, playback activity/drain state, and the status actually retained by the transcript; they contain no reply text. There are no per-sample spans. Hermes exports its own server-side telemetry independently. The app does not add unsupported trace fields to the voice protocol.

Share diagnostic report exports the latest 256 local events, trace/span IDs, and collector status. Reports and remote spans omit audio samples, transcripts, reply text, the assistant label, hardware identifiers, gateway keys, and collector credentials. Remote spans carry the device label you set (`device_name`) so they match the server’s records; the shareable report does not. Export uses HTTPS or the explicitly configured HTTP collector at `otel.z13.org:4318`, with bounded queues; at most two HTTP batches are in flight. Failed/overflow batches are dropped rather than retained indefinitely on-device, with the failure shown locally. Export/flush is best effort on backgrounding and does not block microphone or playback work.

Capture health is monitored independently of speech volume. Audio-engine configuration changes and missing PCM trigger bounded restart attempts; repeated failures end with an explicit error. The microphone indicator and reconnecting status reflect actual PCM arrival. Raw/converted frame counters and conversion error codes appear in the diagnostic report and the device’s unified log, without storing microphone audio.


### Remote client diagnostics

Implements [hermes-converse#174](https://github.com/Keryxion/hermes-converse/pull/174): the assistant can request a fresh `client_diagnostics` snapshot over the existing authenticated voice socket. Replies include the installed bundle's version/build, iOS platform, current voice/mute/readiness, microphone health when known, wake/playback state, byte/queue counters, application/scene activity, and up to 32 allowlisted recent event names/timestamps. Collection works independently of telemetry export and does not activate capture or alter the session. Credentials, conversation content, arbitrary log fields, URLs and error descriptions are excluded.

Encoding runs off the main actor; diagnostic sends bypass the PCM queue and remain bound to the requesting socket. Closing invalidates pending replies, with no retry on reconnect. The entire UTF-8 frame is limited to 32 KiB; missing installed identity or oversized snapshots return a fixed safe error. `bash scripts/test_transcripts.sh` includes native diagnostics checks and a localhost WebSocket fixture interleaving concurrent requests with live reply audio (inert audio adapters, no microphone access).


### Thinking cue

The original nonverbal cue is a 280 ms, softly faded 330 Hz tone with a faint second harmonic, bundled as mono 24 kHz PCM and played at reduced volume. Regenerate it with `python3 scripts/generate_thinking_cue.py`. It uses no third-party recording.

### Server-managed wake phrase

Implements [hermes-converse #132](https://github.com/Keryxion/hermes-converse/pull/132), client.md sections 2 and 8 at `a6f82e103ce906e56d3834df3db42ecffaee8265`. The `start` frame sends `"wake_word_format":"open_wake_word"`, so the server offers only openWakeWord heads. First setup uses bundled **Hey Arya** ([hermes-converse #196](https://github.com/Keryxion/hermes-converse/pull/196)). `ready.wake_word` and live `set_wake_word` choose an authenticated, SHA256-verified `open_wake_word` head; mel, embedding and cancel remain bundled. The current detector continues during download/load. Only a successful load persists and activates the new exact phrase, independently of the assistant name. An absent ready field preserves the active choice. Settings displays the server-managed phrase; Stop listening still disables capture.

Downloads use the voice server's HTTPS origin and API key, reject redirects and other origins, and reuse verified hash-addressed files under Application Support/ServerWake. Failed switches show an unavailable notice and retain the previous detector. A 25-second transaction deadline prevents late loads from activating. Run `bash scripts/test_server_wake.sh` for download/cache/persistence checks and `bash scripts/test_transcripts.sh` for dispatcher, deadline and same-socket acknowledgement checks.
