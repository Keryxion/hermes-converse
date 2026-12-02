# Client spec — how to be a client to hermes-converse

Connect to `GET /v1/audio/converse` to send microphone audio and receive replies.
The server handles speech detection, endpointing, transcription, and agent turns.
Each device uses a Hermes conversation titled `<assistant_name>: <device_name>`.
History survives reconnects. If deleted, the next turn reuses a compatible
conversation with that title or starts a fresh one; deleted history stays deleted.

See [server responsibilities](server.md), [audio levels](audio.md),
[animations](animations.md), [tones](tones.md), and [client tracing](client_tracing.md).

## 1. Connect and authenticate

The first frame must be `start`. Authenticate with a voice credential or the existing `API_SERVER_KEY`:

| Client | Authentication |
|---|---|
| Browser (recommended) | Offer `hermes-voice-v1` and `hermes-key.<KEY>` in `Sec-WebSocket-Protocol`. The credential is checked before acceptance and never echoed. `start.key` is then optional. |
| Non-browser | Connect without a subprotocol and include `key` in `start`. A missing or bad credential closes with `4401 unauthorized`. |

### Obtain a voice credential (OAuth device flow)

Use HTTPS and OAuth 2.0 Device Authorization Grant (RFC 8628). The public
client ID is `arya`; no client secret is required. Start onboarding on user
action:

```http
POST /v1/audio/oauth/device_authorization
Content-Type: application/x-www-form-urlencoded

client_id=arya
```

The response includes `device_code`, `user_code`, `verification_uri`,
`expires_in`, and `interval`. Show or speak the verification URL and user code;
keep `device_code` private. A typical response is:

```json
{"device_code":"<private-code>","user_code":"WDJB-MJHT","verification_uri":"https://voice.example/dashboard/link","expires_in":900,"interval":5}
```

Show the returned URL exactly. The person opens the page, signs in to the
Hermes dashboard, enters or pastes the code, then approves or denies access. A
server without a dashboard address returns HTTP 503. Poll the token endpoint at
least every `interval` seconds. On `slow_down`, add five seconds; on timeout,
double the interval. Pending returns HTTP 400 with
`{"error":"authorization_pending"}`. Stop on other errors. Codes expire after
15 minutes and can be redeemed once. A gateway restart before redemption
requires a new code. The dashboard asks for a credential label.

Successful approval returns `{"access_token":"<JWT>","token_type":"Bearer"}`.
Store the token securely. It has no fixed expiration or refresh token and is
revoked after one year without authenticated use or from the signed-in Hermes
dashboard. It permits voice connections and wake-model downloads, but no other
Hermes API access. Use `Authorization: Bearer <JWT>` for wake-model downloads.

### Connect to Hermes from Arya Web or Android

Use public client ID `arya-web` or `arya-android`. Register each exact HTTPS callback (Web can register multiple, separated by spaces) in the gateway's plugin settings (`web_redirect_uri`, `android_redirect_uri`). For the hosted Web client use `https://arya.keryxion.dev/`. An Android App Link on that domain can use a dedicated path such as `https://arya.keryxion.dev/android/callback`. Android opens the system browser and returns through a verified Android App Link. The app owns its callback domain and Digital Asset Links association. Web opens a top-level browser navigation.

Generate a random state and a fresh PKCE verifier (32 random bytes encoded as unpadded base64url works for each). Save them with the chosen Hermes URL and redirect URI for this attempt. Hash the ASCII verifier with SHA-256 and encode the digest as unpadded base64url. Navigate to the gateway (query values URL-encoded):

```http
GET /v1/audio/oauth/authorize?response_type=code&client_id=arya-web&redirect_uri=https%3A%2F%2Farya.keryxion.dev%2F&state=<random-state>&code_challenge=<digest>&code_challenge_method=S256
```

Sign in to the Hermes dashboard and approve or deny voice access. The callback receives `?code=<one-time-code>&state=<original-state>` or `?error=access_denied&state=<original-state>`. Both responses include `iss` (the HTTPS gateway origin). Verify it matches the gateway selected at the start of the attempt and reject mismatched or missing state before exchanging a code. Remove callback parameters from browser history before loading other resources. For an unknown client or mismatched callback, Hermes returns HTTP 400 locally with `error: "invalid_request"` and an `error_description` identifying the registration problem. Codes expire after five minutes and bind to the public client, callback and challenge.

```http
POST /v1/audio/oauth/token
Content-Type: application/x-www-form-urlencoded

grant_type=authorization_code&client_id=arya-web&redirect_uri=https%3A%2F%2Farya.keryxion.dev%2F&code=<one-time-code>&code_verifier=<original-verifier>
```

Use a credential-free fetch (`credentials: "omit"`). Register the Web origin or the Capacitor WebView origin (`https://localhost`) in the API server's CORS settings for token exchange and WebSocket access. The Android exchange may also run natively. Success returns `{"access_token":"<voice-JWT>","token_type":"Bearer"}`. Use it as the voice key below. Each approval creates a separately revocable credential. There is no fixed expiration or refresh token. After revocation or a year of inactivity, sign in again. Authorization errors after callback validation return `error`, `iss` and the supplied state to that callback. Failed or repeated redemption returns an OAuth JSON error. Restart authorization with a new verifier and state.

## 2. The start frame (send first)

```json
{"type":"start","key":"<API_SERVER_KEY>","input_rate":16000,
 "output_rate":24000,"quiet_interval":1,"assistant_name":"Arya","device_name":"Den Echo"}
```

| Field | Meaning |
|---|---|
| `type` | `"start"`. |
| `key` | Required unless authenticated by subprotocol. |
| `assistant_name` | Required assistant name, normally `Arya`, without “Hey”; used in the voice prompt. |
| `device_name` | Required device label, such as `Den Echo`; identifies its conversation. |
| `audio_format` | `"pcm16"` (default) or `"opus"`, fixed for both directions until reconnect. |
| `input_rate` | Microphone Hz; PCM16 integer 8000–48000, default 16000. |
| `output_rate` | Reply Hz; PCM16 integer 8000–48000, default 24000. |
| `quiet_interval` | Seconds between `quiet` frames, at most 3600; default 0 disables them. Wake clients send 1. |
| `models` | Only Boolean `true` requests the model catalog (section 11); default false. |
| `wake_word_format` | `micro_wake_word` or `open_wake_word`; requests wake models (section 8). |
| `transcripts` | Only Boolean `true` requests transcripts; default false. |
| `after` | Last displayed transcript's `message_id`, with `transcripts: true`, for catch-up (section 4). |

### What `start` accepts

Names are strings of at most 98 characters as sent, without control characters.
The server trims them, collapses internal whitespace, and applies Unicode NFC.
Normalized spellings identify the same device; `ready` returns the names in use.
The listener determines the Hermes profile.

| Input | Result |
|---|---|
| No first frame within 5 s; binary; invalid/non-object JSON; `type` other than `start` | `4400 bad_start`. |
| Missing, non-string, blank, overlong, or control-containing name; combined title over 100 characters | `4400 bad_start`. |
| Any `profile`, `name`, `conversation`, or `conversation_id` field | `4400 bad_start`. No profile-prefixed route exists. |
| PCM16 rate outside 8000–48000 | Clamp to nearest limit. |
| PCM16 rate that is not an integer | Use default. |
| Non-numeric or non-positive `quiet_interval` | Disable `quiet`. |
| `quiet_interval` above 3600 | Use 3600. |
| `transcripts` or `models` other than `true` | Use false. |
| Non-string `after` | Treat as absent. |
| `after` outside this conversation | `new_session: true`; see “Catching up”. |
| Other fields | Ignore. |

Every close before `ready` is preceded by an error naming it:

```json
{"type":"error","error":"bad_start"}
```

The server replies with `ready`:

```json
{"type":"ready","session_id":"socket-9","recipient_id":"device-7",
 "assistant_name":"Arya","device_name":"Den Echo","transcripts":false,
 "input":{"sample_rate":16000,"format":"pcm16","block_ms":30},
 "output":{"sample_rate":24000,"format":"pcm16"},
 "server_recv_unix_ms":1794142800100,"server_send_unix_ms":1794142800140}
```

Use the returned rates and format. PCM16 is mono, little-endian; 30 ms blocks
are ideal (480 samples at 16 kHz). The timestamps support clock-skew estimation.
`session_id` identifies the socket; `recipient_id` identifies the device. Both
are opaque. Wake clients follow section 8 before streaming; other clients may
stream after `ready`.

### Opt in to Opus

Set `"audio_format":"opus"` in `start`. The corresponding audio fields are:

```json
{"input":{"sample_rate":16000,"format":"opus","block_ms":20},
 "output":{"sample_rate":24000,"format":"opus","block_ms":20}}
```

Opus accepts 8000, 12000, 16000, 24000, or 48000 Hz in either direction, with
the PCM16 defaults. Unknown format or invalid Opus rate closes `4400 bad_start`;
unavailable codec closes `4503 audio_unavailable`, without silent fallback.

Each binary WebSocket message is one raw 20 ms mono Opus packet, without Ogg,
RTP, or an extra header. Use `OPUS_APPLICATION_VOIP`, target 24000 bit/s, DTX
off, and complexity 5. Packet size varies. Encode at captured level and send
every captured packet, including silence, while streaming: decoded samples
advance endpointing and `quiet`. Flush wake pre-roll before live packets.

Keep microphone codec state across turns and activation gaps on the socket.
Reset reply codec state at the first `speaking` for each `turn_id`; subsequent
speech in that turn keeps it. Reconnect resets both directions, even for a
running turn. Zero-pad final partial frames and flush encoder delay before
`turn_done`. Malformed, non-mono, or non-20-ms input closes `4400 bad_audio`.
References to PCM below mean samples before encoding or after decoding.

Reconnect with the same key and names. Never resend an utterance with an
unknown outcome: its actions may already have happened.

| Close or error | Client action |
|---|---|
| `4409 attachment_replaced` | Another socket with the same names replaced this one; stop sending. |
| `4404 conversation_unavailable` | Show conversation-open failure; do not claim restored context. |
| `4503 audio_unavailable` | Reconnect with PCM16, which every server provides. |
| `4410 conversation_changed` | Reconnect immediately; `ready` reports cursor validity. |
| `conversation_busy` before `ready` | Retry later while earlier work settles. |

## 3. Client control frames (send anytime)

Controls are JSON text objects with a `type`:

| Example frame | Meaning |
|---|---|
| `{"type":"cancel","turn_id":"..."}` | Stop the matching turn's agent and TTS; keep socket and history. |
| `{"type":"wake","claim_id":"...","wake_word":"Hey Arya"}` | Request a wake decision (section 8). |
| `{"type":"heard","wake_word":"Hey Arya"}` | Report a wake detected during a turn (section 4). |
| `{"type":"wake_word_set","phrase":"Hey Arya","status":"ok"}` | Report a model switch (section 8). |
| `{"type":"endpointing","on":false,"commit":true}` | Set automatic endpointing; commit received audio now. Both fields are optional. |
| `{"type":"state","turn_id":"...","state":"listening"}` | Report displayed state (section 4). |
| `{"type":"countdown","countdown_id":"...","ringing":true}` | Report ringing or, with `ended`, completion (section 10). |
| `{"type":"commands"}` | Request the command catalog. |
| `{"type":"command","name":"new"}` | Run a gateway command. |
| `{"type":"typed","text":"What is on my calendar?"}` | Submit a typed user message (below). |
| `{"type":"say","text":"Help is available."}` | Speak fixed text: `thinking`, `speaking` + audio, `turn_done` with `standby`; no agent, history, or transcript. |
| `{"type":"controls","muted":false,"volume":0.4}` | Report microphone mute and playback volume (section 12). |
| `{"type":"approval_response","approval_id":"...","choice":"once"}` | Answer a screen approval (section 4). |

Close the socket to end the connection. A running turn finishes in the
conversation; send `cancel` first to stop it too. Neither detected wake phrase
nor detected `cancel` sends a `cancel` frame; use `heard` during a turn.

### What a control frame accepts

Unusable controls never close the socket; invalid Opus audio does.

| Input | Result |
|---|---|
| Invalid JSON, non-object JSON, unknown `type` | Ignore. |
| Stale targeted `cancel` | Ignore. Missing or null `turn_id` is untargeted. |
| Non-Boolean `endpointing.on` | Ignore `on`; a true `commit` still applies. |
| `endpointing.commit` other than `true` | No commit; a Boolean `on` still applies. |
| Missing/non-string/unknown `countdown_id`, or neither `ringing: true` nor `ended: true` | Ignore. |
| Non-string or trimmed-empty `say.text` | Ignore; otherwise trim and speak at most 400 characters. |
| Missing, non-string, or trimmed-empty `typed.text` | Ignore. |
| Stale, duplicate, or unoffered `approval_response` | Ignore. |
| `heard`, whatever its contents | Record; no answering frame. See the interruption exception below. |
| Unsolicited or late `client_diagnostics` | Ignore. |
| `wake` without nonempty string `claim_id` and `wake_word` | `{"type":"error","error":"bad_wake"}`. |
| Invalid command name or arguments | A `command` error, below. |
| Malformed, non-mono, or non-20-ms Opus | Close `4400 bad_audio`. |

### Typed messages

After `ready`, send `{"type":"typed","text":"What is on my calendar?"}`.
The server trims surrounding whitespace and ignores missing, non-string, or
empty text. A typed message queues behind any active turn and its playback tail,
then takes the ordinary agent-turn path:
a user `transcript` when enabled, followed by the usual `thinking`, reply, and
`turn_done` frames. It enters the same device conversation as speech.

Sending a typed message does not open the microphone or switch the client to
listening; reply audio plays as normal. The client controls its listening state
independently of this exchange.

### Push to talk

While Talk is held, send microphone audio with automatic endpointing off:

```json
{"type":"endpointing","on":false}
```

On release, finish sending captured audio, then:

```json
{"type":"endpointing","on":true,"commit":true}
```

`commit` submits the utterance already received. An accompanying `on` applies
after that audio, so it cannot endpoint the held utterance early. Each socket
starts with endpointing on; the last Boolean setting persists until changed.
While off, only commit ends the utterance, subject to the utterance memory cap.
Commit without an utterance is ignored. Quick taps and wakes use normal endpointing.
Released Talk sends no audio during the reply unless its ending opens an activation.

### Commands

Use a gateway command name without a slash and an optional string-array `args`
(default `[]`). Replies contain display text, never speech:

```jsonl
{"type":"command","name":"title","args":["Kitchen timers"]}
{"type":"command","name":"title","reply":"Title updated."}
```

Only `new` and its aliases, including `reset`, interrupt before dispatch.
Other commands preserve capture and playback; `stop` during a run returns busy.
Model/reasoning writes wait for the run (section 11). After a successful new
conversation, the server replies then closes `4410 conversation_changed`.
Reconnect and apply catch-up rules; the old history remains. Countdowns persist.

Request the catalog after each `ready`, rather than caching it:

```json
{"type":"commands"}
```

```json
{"type":"commands","commands":[
  {"name":"new","description":"Start a new session (fresh session ID + history)","aliases":["reset"],"args_hint":"[name]","subcommands":[]}]}
```

Entries are in Hermes's order: `name`, display `description`, `aliases`,
`args_hint`, and completion `subcommands`. In hints, `<x>` is required, `[x]`
optional, and `a|b` a choice; empty means no arguments. Terminal-only commands
are omitted. Access-restricted commands remain listed; Hermes validates access
and arguments when run, returning refusals as `reply`.

```json
{"type":"command","name":"/new","error":"bad_command"}
```

| Error | Meaning |
|---|---|
| `bad_command` | Missing name, name outside lowercase letters/digits/`-`/`_` or over 40 characters, or arguments not an array of strings. |
| `unknown_command` | No non-terminal command or alias of that name. |
| `failed` | Server did not accept the command or it did not finish. |

## 4. Server frames

Ignore unknown frame types.

| Frame | Meaning |
|---|---|
| `ready` | Connection and audio setup (section 2). |
| `wake_grant`, `wake_deny` | Matching wake recommendation (section 8). |
| `state` | Display `thinking`, `speaking`, or `listening` during a turn. |
| `transcript` | Opt-in user/assistant text, below. |
| `thinking` | Turn start and 5-second liveness/counter updates, below. |
| `approval_request`, `approval_resolved` | Permission request and resolution, below. |
| `speaking` + binary | Reply audio in `ready.output.format` and rate. |
| `interrupted` | Discard this turn's queued reply audio. |
| `turn_done` | Sending finished; optional `next_action` controls the microphone after drain. |
| `quiet` | Received listening silence (section 5). |
| `error` | Turn failure, with spoken-safe message text. |
| `client_diagnostics` | Fresh installed-client snapshot request, below. |
| `countdown`, `countdown_cancel` | Countdown update/cancellation (section 10). |
| `controls` | Apply and report mute/volume (section 12). |
| `set_wake_word` | Load and report a wake-model switch (section 8). |
| `current_model` | Confirmed model/reasoning selection (section 11). |

Keep reading the socket while playing audio. The server sends the first audio
immediately and paces subsequent audio at most about 1.5 s ahead of playback.
A buffer covering that lead plus network jitter lets control frames arrive promptly.

### Client diagnostics

Answer on the requesting socket with the same `request_id`:

```jsonl
{"type":"client_diagnostics","request_id":"diag-1"}
{"type":"client_diagnostics","request_id":"diag-1","version":"1.2.3","build":"145","platform":"macos","diagnostics":{"state":"listening","muted":false}}
```

Read nonempty string `version` and `build` from the installed app/firmware.
`diagnostics` is an object; optional `platform` is a nonempty string. Include
available connection, microphone, wake, playback, and window state, plus existing
bounded diagnostic events. Omit unavailable measurements. On collection failure:

```json
{"type":"client_diagnostics","request_id":"diag-1","error":"Microphone diagnostics unavailable."}
```

Keep the UTF-8 response at most 32 KiB. Exclude credentials, auth headers,
audio, transcripts, replies, and other message content. Read existing diagnostics
without recording, setting changes, reconnects, interruption, or telemetry export.
Do not send unsolicited snapshots or carry requests across sockets.

### Microphone streaming and barge-in

Microphone transport is independent of the displayed voice state. During an
activation, send captured mono audio including silence; wake buffering is defined
in section 8. Sending during thinking, playback, and drain for barge-in is
optional, per turn or client. Half-duplex is recommended without beamforming;
when transport is paused, no silence packets are required. Keep local wake detection
running and report detections with `heard`.

When microphone audio is sent during a reply, the server rejects echo and accepts
user interruptions as continuations in the same conversation, retaining the original
request. No second wake or repeated instruction is needed. Follow the
[audio rules](audio.md#what-the-device-sends) for AGC and preserving user speech.

### Barge-in and cancellation

Speech interrupts obsolete output and supplies a continuation: “turn on the light”
followed by “and make it warm white” retains both requests. Words after a wake phrase
mid-activation are ordinary speech; send neither another `wake` nor `cancel`.
Spoken “cancel”, “stop”, and “never mind” are also speech for the server.

If the prior reply finished but none had played, it arrives before the continuation's
answer as a server-started turn with `event_id` and no `next_action`.

Explicit `cancel` stops the matching turn; stale targeted cancels do nothing.
An untargeted cancel also drops any capture in progress, with no answering frame
when no turn exists. Socket and conversation remain usable. Whether a cancelled
request appears in history depends on its storage, under “User and assistant transcripts”.

### Frame order when a turn is cut

Binary audio belongs to the latest `speaking` turn. After `interrupted`, only
that turn's `turn_done` may follow; already-sent audio/text/liveness may precede it.
The continuation starts after that terminal frame, and its audio after its own `speaking`:

```text
← {"type":"speaking","turn_id":"A"}
← binary audio for A
    (the person speaks)
← {"type":"interrupted","turn_id":"A"}
← {"type":"turn_done","turn_id":"A"}
→ {"type":"state","turn_id":"A","state":"listening"}
    (speech continues as turn B)
← {"type":"state","turn_id":"B","state":"thinking"}
← {"type":"thinking","turn_id":"B","tool_calls":0,"reasoning_tokens":null}
```

| Cut occurs | Difference |
|---|---|
| During thinking | A has no audio to discard; B follows the same ordering. |
| During playback | Discard A's queued audio immediately. |
| After `turn_done`, before drain | `interrupted` and a replacement `turn_done` clear A's pending ending. |

Report the state after discarding playback. An old turn's report must not discard
a continuation. The server retains echo protection until the report or a bounded timeout.
Cancel uses the same terminal sequence without B; its microphone state follows
the turn-ending table below.

### A wake word heard during a turn

Keep detecting both the assistant phrase and `cancel` during a turn or open activation:

```json
{"type":"heard","wake_word":"Hey Arya"}
```

Report the exact detected phrase (`"cancel"` for the second detector). This neither
claims a wake nor cancels a turn. Normally the server only records it; in a turn
protected against microphone interruption by `no_barge_in`, it interrupts the reply
and lets subsequent speech become the continuation. This also supports half-duplex clients.

### The turn's state

The same frame reports state in both directions:

```json
{"type":"state","turn_id":"turn-42","state":"listening"}
```

Server `state` selects the active turn's displayed state. `thinking` starts work
or resumes after an answer; `speaking` precedes speech; `listening` waits for an
answer, such as an approval. Defer a state received during playback until drain.
A new turn ID starts a turn; ignore completed, cancelled, or stale IDs.
`thinking` updates liveness; approval frames manage the screen box; `speaking`
identifies the audio stream. These do not override the server's selected state.

```mermaid
stateDiagram-v2
    direction TB
    state "Listening" as listening
    state "Thinking" as thinking
    state "Speaking (through playback drain)" as speaking
    state "Apply turn ending" as ending
    listening --> thinking: state thinking
    thinking --> speaking: state speaking
    speaking --> listening: state listening + drain (approval answer)
    speaking --> thinking: state thinking + drain
    thinking --> ending: turn_done (also after error/interrupted)
    speaking --> ending: turn_done + drain/discard
    ending --> listening: microphone listening
    ending --> [*]: standby or muted
```

Send a client `state` whenever the displayed state changes, using the turn's ID
or omitting it outside a turn. States are named in [animations.md](animations.md).
Leaving `speaking` reports finished or discarded playback, not proof a person
heard it; it releases echo protection and the next server-started reply.
Connection/setup states and their presentation are defined separately in animations.

### Handling `thinking`

The initial frame has zero calls and unavailable reasoning; subsequent frames
repeat about every 5 s through agent/TTS waits and speech:

```json
{"type":"thinking","turn_id":"turn-42","tool_calls":3,"reasoning_tokens":2400}
```

`tool_calls` counts calls started, including failures. `reasoning_tokens` sums
provider-reported reasoning tokens, updated on model-call completion; `null`
means unavailable and `0` measured zero. Both reset per turn. Prepared replies
without an agent report `0` and `null`. No reasoning text or tool payloads are sent.
Active tracing adds `traceparent`.

The first frame establishes a turn even without a user transcript. Repeated
frames update counters and refresh inactivity without changing playback or state.
Ignore stale IDs; unfamiliar IDs may establish server-started turns (section 9).
Arm inactivity at the first transcript/thinking and allow more than 5 s plus
network/scheduling delay (for example 15 s). Trace updates when enabled.

Server no-progress timeout is `turn_timeout_seconds` (default 120 s). Tool-call
start/finish, model calls, reply text/audio, and pending approvals count as
progress; liveness frames do not. Pacing waits are excluded from timeout accounting.
An unchanged counter proves liveness, not advancement. Client absolute limits
remain independent, except while approvals wait. Updates stop before terminal
frames and on disconnect; late arrivals must not refresh a completed turn.

### Approvals

The turn waits for permission. The server plays the approval tone and spoken
summary and sends:

```json
{"type":"approval_request","turn_id":"turn-42","approval_id":"approval-7","summary":"Arya wants to read the Kitchen speaker logs. Okay?","command":"nc 10.0.4.17 6053","choices":["once","session","always","deny"]}
```

Voice answers use microphone audio. State is speaking during the question,
listening after drain, and thinking after an answer. Liveness continues without
changing state. A repeated question follows the same sequence.

Screen clients show `summary`, `command`, and only the offered choices:

| Choice | Button |
|---|---|
| `once` | Allow once |
| `session` | Allow for this conversation |
| `always` | Always allow |
| `deny` | Deny |

```jsonl
{"type":"approval_response","approval_id":"approval-7","choice":"once"}
{"type":"approval_resolved","approval_id":"approval-7","outcome":"approved"}
```

Resolution closes that approval's box. Outcomes are `approved`, `denied`,
`expired`, or `cancelled`; default approval timeout is 300 s. Suspend client
absolute turn limits while pending, including on screenless devices; keep
inactivity checking and restart any absolute limit from zero after resolution.

Display summary/command as data. Send permission only after the person chooses
it; never resend an old answer after reconnect. Pending requests are sent again
with the same ID. Screenless clients need no box but follow the same limits.

### Handling `turn_done.next_action`

```json
{"type":"turn_done","turn_id":"turn-42","next_action":"standby"}
```

`next_action` is optional: `listen`, `standby`, or `mute`; unknown values act
as absent. The microphone has three states, separate from voice/playback:

```mermaid
stateDiagram-v2
    state "Standby (local wake detection)" as standby
    state "Listening (activation open)" as listening
    state "Muted (no capture or wake detection)" as muted
    state "Buffering wake claim" as buffering
    [*] --> standby
    standby --> buffering: local wake / send claim
    buffering --> listening: matching grant before 1000 ms or timeout / flush once
    buffering --> standby: timely denial or abandon / discard buffer
    standby --> listening: manual Talk or next_action listen
    listening --> standby: quiet threshold, Stop listening, next_action standby
    listening --> muted: local mute, controls muted true, next_action mute
    standby --> muted: mute
    buffering --> muted: mute / abandon claim
    muted --> standby: local unmute or controls muted false
```

Muted Talk does nothing; unmuting always enters standby. Standby has no upstream
audio except optional temporary barge-in transport during outbound replies
(section 9). Held Talk governs capture until release, over everything except mute;
defer other turn endings until release. A muted device reports `standby` in `state`.

Apply endings against the microphone state **when applied**:

| Ending | Listening | Standby | Muted |
|---|---|---|---|
| No action, or error | Stay listening | Stay standby | Stay muted |
| `listen` | Stay listening | Open activation | Stay muted |
| `standby` | Standby | Stay standby | Stay muted |
| `mute` | Mute | Mute | Stay muted |
| Interruption after this device's cancel/new-session command | Stay listening | Stay standby | Stay muted |
| Interruption without either local action (speech) | Continue listening | Open activation | Stay muted |

Apply mute immediately; reply playback continues. Apply other endings after
drain/discard, then report state. Mute ends the exchange; no turn ending unmutes.
A Stop control sends cancel and then enters standby. Stop listening instead
commits captured speech, enters standby, and allows the reply to finish; label
it distinctly. Cancel alone, including a client timeout, preserves microphone state.

Muting while listening flushes captured audio then sends `endpointing.commit: true`.
For Opus, finish the partial packet and flush delay before commit. Muting in
standby/during a reply and backgrounding do not commit. Never replay muted audio.

Failed/interrupted endings omit `next_action`. Before an ending is applied, a
second `turn_done` after interruption/error replaces the first and drops pending
listen/standby; an applied mute stays. After application, ignore later frames.
Ignore endings for unseen turns or abandoned turns affecting a newer activation.

The server requests standby for a sign-off, mute to stop listening, and listen
when it wants an answer from a device otherwise not listening. Clients never
infer this from reply text. Listen-opened activations use ordinary quiet handling.
Countdown tones restore the prior state after drain (section 10).

### User and assistant transcripts

`start.transcripts: true` opts in; `ready.transcripts` confirms it. Lifecycle and
audio work with transcripts off. A user frame is whole; assistant pieces precede
their speech and append by turn ID:

```jsonl
{"type":"transcript","role":"user","turn_id":"turn-42","message_id":"m-123","text":"What's tomorrow?"}
{"type":"transcript","role":"assistant","turn_id":"turn-42","text":"The dentist at nine. "}
{"type":"transcript","role":"assistant","turn_id":"turn-42","text":"Lunch with Sam."}
{"type":"transcript","role":"assistant","turn_id":"turn-42","message_id":"m-124","text":""}
```

Pieces have no `message_id`. Completion adds empty text with the reply's ID,
which becomes the catch-up cursor; a one-sentence reply still has a closing frame.
Interrupted/failed replies have no closing frame; silent turns have no assistant
frame. Ordinary and server-started conversation replies follow this rule.
`say`, announcements, and spoken approval questions have no transcripts or replay.

User transcripts always carry an opaque conversation-unique `message_id` and
arrive after first thinking but before interruption/error/completion, once stored:

| Request cut | Live and replay |
|---|---|
| Before storage (capture/STT/before agent start) | No user frame. Speech superseded by further speech joins the continuation. |
| During handover | Server settles storage first; send user frame before interruption if stored, otherwise none. |
| After storage | User frame exists. Without a stored reply or running turn, show it as unanswered. |

Live and replay agree about whether a request became a message. If the same
request runs again, the new reply has a new turn ID and no intervening user
transcript: replace its interrupted reply. With a new user transcript, keep
the old reply marked interrupted instead.

Text is the spoken reply with Markdown removed, or `speak_this` text. Interrupted
live pieces stop where speech preparation stopped; retain interruption/error
status. Text describes prepared speech, not measured hearing. Never send reasoning,
tool payloads, credentials, or internal errors.

### Catching up

Send the last displayed `message_id` as `start.after`, with transcripts enabled.
After `ready`, before live frames, missing messages arrive whole and display-only:

```json
{"type":"transcript","message_id":"m-124","role":"assistant","turn_id":"turn-41","text":"The dentist at nine and lunch with Sam.","replay":true}
```

Without a cursor, receive the most recent 20. Retain the last displayed ID for
every connection. When `start` includes `after`, `ready.new_session` tells whether
it belongs to this conversation: false means append; true means clear the view
and cursor before showing replay. A brand-new conversation replays nothing.

Replayed replies contain their whole spoken text, even if interrupted or never
played because the device was away. Replace existing pieces for that turn.
Silent replies are absent. Replay never starts a turn, timer, audio, request,
or microphone activation. A turn outlives disconnect; completed-away replies
are display-only and never spoken later. Cancel still stops a turn.

### Reconnecting during a turn

Discard queued audio on disconnect. A running turn continues on the new socket.
After `ready`, receive in order:

1. Completed-message replay, including the running request once stored.
2. With transcripts enabled and reply text available, one assistant replay frame
   with the running ID and text so far, **without `message_id`**. Replace pieces;
   this is not a cursor.
3. Current `state`, then `thinking` with counters preserved, repeating as usual.
4. Any pending `approval_request`, with the same approval ID.
5. Further live text pieces, speech, closing transcript, and `turn_done`.

Audio resumes only for text prepared after reconnect, behind a new `speaking`
and with fresh codecs. Do not replay audio or synthesize text prepared while
away. A turn already finished has only completed-message replay.

## 5. Session mode (`quiet_interval > 0`)

Wake clients send `quiet_interval: 1`. While listening without speech:

```jsonl
{"type":"quiet","quiet_seconds":1.0}
{"type":"quiet","quiet_seconds":2.0}
```

The device returns to standby at its own threshold, default 5 s. This threshold
is not sent to the server; `quiet_interval` only sets report frequency.
Count received audio, including wake pre-roll, never socket wall time. Each
listening phase starts at zero: speech, a turn, or resumed upstream audio resets
it. Capture, transcription, and reply audio time do not count; earlier silence
cannot shorten a later listening phase.

Manual Talk/action-button listening waits four times the threshold (default
20 s) for the first request. After that, use the ordinary threshold. Wakes get
no extra time; explicit standby endings still apply.

## 6. Typical flow

1. Connect, authenticate, send `start`, receive `ready`.
2. Detect wake locally; follow section 8's buffer/decision gate.
3. Stream the activation. The server endpoints and sends state/thinking, then
   the user transcript if enabled. Wake/mid-request pauses may last up to
   `endpoint_max_silence_ms` (default 3 s) without splitting the request.
4. Play replies while reading controls; optionally stream for barge-in.
5. Apply the ending after drain, report state, and keep streaming only if an
   activation remains open. Keep the socket for outbound output.

## 7. turn_id

Each turn has a `turn_id` on its state, transcript, thinking, speaking,
interrupted, error, and completion frames. Match frames by this ID.
Client cancel/state frames accept an optional ID to target a turn.

## 8. Cooperative wake selection

### The wake word

Ship a working `Hey Arya` model and use it at first setup. Name the supported
format in `start.wake_word_format`:

| Format | Model | Clients |
|---|---|---|
| `micro_wake_word` | ESPHome manifest with relative `.tflite` model file | ESP32, compatible Echo |
| `open_wake_word` | Head `.onnx`; bundle melspectrogram/embedding models | macOS, iOS |

`ready.wake_word` supplies the configured phrase and only the requested format:

```json
{"type":"ready","wake_word":{"phrase":"Hey Sakura","models":{
 "micro_wake_word":{"url":"/v1/audio/wake/hey_sakura/manifest.json","sha256":"9f2c…"}}}}
```

Fetch on the server's host/port with `Authorization: Bearer <API_SERVER_KEY>`.
Verify the advertised file hash and cache by hash; for microWakeWord also fetch
the manifest's relative model file with the same key. A bundled phrase needs
no download when none is offered.

An open socket can receive the same phrase/models in a switch request:

```json
{"type":"set_wake_word","phrase":"Hey Sakura","models":{
 "micro_wake_word":{"url":"/v1/audio/wake/hey_sakura/manifest.json","sha256":"9f2c…"}}}
```

For ready or switch, keep the current detector during download/hash verification/
loading; switch model and phrase together on success. Use the active phrase
exactly in claims. Report on the same socket:

```jsonl
{"type":"wake_word_set","phrase":"Hey Sakura","status":"ok"}
{"type":"wake_word_set","phrase":"Hey Sakura","status":"error","error":"download_failed"}
```

Errors: `model_unavailable`, `download_failed`, `hash_mismatch`, `load_failed`.
Failure retains the old phrase/model and shows unavailability. Answer switch
requests within 30 s; later/missing answers do not confirm a switch. Persist
successful switches across restarts. Ready without a wake word retains the
active phrase; before any switch it is Hey Arya. Without `wake_word_format`,
ready omits the wake word and no switch is sent. The cancel detector stays local.

### Participation and lifetime

A wake recommendation covers the detected phrase and ensuing follow-up exchange
until standby. Do not elect per utterance or completion; a new detection after
the exchange starts a new activation. Other devices can open independent activations.
Selection is advisory: even denied/nonparticipating devices' audio is processed.
Cooperating clients must follow the gate below; denial does not close or cancel.

### Wake request and decision frames

After ready, send immediately on local detection and buffer microphone audio:

```json
{"type":"wake","claim_id":"activation-42","wake_word":"Hey Arya","confidence":0.93,"volume":0.098,"heard_at":1794142800123}
```

| Field | Meaning |
|---|---|
| `claim_id` | Required nonempty string, unique per detection on this socket, including after timeout. |
| `wake_word` | Required exact nonempty detected phrase. Spelling/case must match to compete; Arya and Hey Arya elect separately. |
| `confidence` | Optional numeric 0–1 detector confidence; higher wins. |
| `volume` | Optional numeric 0–1 wake RMS (PCM16 RMS / 32768), not dB; higher wins. |
| `heard_at` | Optional numeric Unix ms at detection; earlier wins. Requires comparable clocks. |

Missing/invalid required fields get `bad_wake` without closure. Non-numeric,
non-finite, negative, or out-of-range optional signals count as missing.

```jsonl
{"type":"wake_grant","claim_id":"activation-42","wake_word":"Hey Arya"}
{"type":"wake_deny","claim_id":"activation-42","wake_word":"Hey Arya","winner_device_id":"device_a1b2c3d4","message":"Family"}
```

Each valid request gets one decision echoing ID and phrase. Optional denial
`winner_device_id` is opaque diagnostics. Optional `message` is at most 32
characters, never empty/null. Text clients display it as sent, allowing fit/wrap/
truncation but no rewriting, translation, parsing, or action. No-text clients ignore it.
[Animations](animations.md#wake-decision-text) defines display lifetime and the
`Elsewhere` fallback. Claim IDs identify detections, not turns.

### Election and configuration

Claims for the exact phrase within the server collection window compete; later
claims start another election. Ranking: highest confidence, highest volume,
earliest detection time, then server arrival. Missing signals rank behind present
ones at that tier; no signals means arrival order. Audio/STT is not used to rank.
Server settings/defaults are in [server.md](server.md#wake-selection).
Disabled arbitration grants immediately, still echoing ID and phrase.

### Cooperating client flows

Start a monotonic 1000 ms deadline when sending wake. Buffer detector pre-roll
and every sample during the wait; send no activation audio before resolution.

| Outcome | Action |
|---|---|
| Matching grant before deadline | Enter listening, play its tone once, flush oldest-first once, then live audio. |
| Matching denial before deadline | Discard buffer, return to local wake detection; no listening tone or upstream audio. |
| No matching decision by deadline | Proceed exactly as grant; no extra wake, cancel, or stop. |
| Late decision or wrong ID/phrase/socket | Ignore; never flush twice or reopen a completed/abandoned activation. |

Match both ID and exact phrase on the originating socket. At or after the
deadline a decision is late even before the timer callback runs; resolve timeout
once. Act immediately on a timely decision rather than waiting the full second.

Disconnect, mute, Stop listening, session close, bad wake, or buffer failure
abandons the pending activation: discard buffer and cancel its timer. These
guards also apply during handoff; queued audio/cues cannot run after abandonment.
Never transfer a claim or audio to a replacement socket. A later detection gets
a fresh ID. No server release is needed.

Provision the full wait plus pre-roll (the wait is 32,000 bytes at 16 kHz PCM16).
On allocation/overflow failure abandon rather than truncate the beginning.
Timeout favors preserving speech over exclusivity, so multiple devices may
answer. Timely denial still forbids that activation's streaming.

## 9. Conversation output without user input

An idle device accepts server-started turns without wake, user transcript, or
ambient upstream audio. Both thinking and speaking can establish the turn:

| Output | Sequence |
|---|---|
| Agent run | thinking → optional speaking + audio → turn_done |
| Prepared speech | speaking + audio → turn_done |
| Failure/interruption | error/interrupted → turn_done |

Idle-originated turns request standby, or listen when an answer is wanted.
Do not open a user activation merely because output arrived. Optional temporary
microphone transport for interruption may start at thinking/speaking, except when
muted or after released held-Talk. Stop it after drain unless an activation is open.

Serialize output behind the active turn and playback drain; untagged binary audio
never interleaves turns. Stale output is discarded. Normal cancellation, barge-in,
and state reports apply. Conversation output targets its attached device, without
broadcast or election.

Announcements use prepared speech with a server-rendered announcement tone,
without agent work or conversation transcripts. A multi-device announcement
sends each device its own copy, without a wake election.

## 10. Countdowns

A countdown ends with a local tone on its receiving device. Ask the assistant
to set one; clients do not create them. Spoken reminders use ordinary output.

```json
{"type":"countdown","countdown_id":"countdown-9","deadline_unix_ms":1794143100000,"ring_seconds":900,"sound":"alarm-1","label":"tea"}
```

The frame arrives when set. Convert server deadline using ready's clock offset;
screens show remaining time and optional label. Same ID/new deadline replaces
it, stopping ringing for a snooze/extension. Same deadline changes nothing.

```json
{"type":"countdown_cancel","countdown_id":"countdown-9"}
```

Cancellation ends a pending or ringing countdown.

### Ringing

At the deadline, connected or not, repeat the named bundled sound (`alarm-1`
through `alarm-4`). Start only within 5 s of deadline; otherwise end without
ringing. Stop on local dismissal, cancellation, replacement deadline, or
`ring_seconds` of ringing.

Report ringing at onset and after every ready; report ended once on ending
except snooze. Times are implicit in the deadline:

```jsonl
{"type":"countdown","countdown_id":"countdown-9","ringing":true}
{"type":"countdown","countdown_id":"countdown-9","ended":true}
```

Ringing is shown alongside voice state; it does not open an activation.

### Reconnecting

Keep countdowns/time while disconnected and remember ended IDs until deadline
plus ring duration. After ready, the server resends all held countdowns, including
past deadlines. Independently report all currently ringing and offline-ended IDs.
A countdown absent from the resend is not cancelled.

| Received countdown | Action |
|---|---|
| Known/counting, same deadline | Keep counting. |
| Known/ringing, same deadline | Keep ringing. |
| Unknown, future or within 5 s past deadline | Count/ring normally. |
| Unknown, over 5 s past deadline | Do not ring; report ended. |
| Remembered as ended | Do not ring; report ended. |

### Several at once

Mix no alarm sounds: use the earliest still-ringing countdown's sound, switching
when it ends. Screens list each label and elapsed ringing time. Local dismissal
ends every ringing countdown; cancellation, snooze, and timeout affect only that
ID. Report each ended ID; sound continues while another rings.

### The `cancel` wake word

Wake-capable devices detect `cancel` alongside the assistant phrase. During a
turn/open activation send heard with `wake_word: "cancel"`; otherwise ignore it.
It never dismisses a countdown. Dismiss by button/tap or ask the assistant.

### Talking during an alarm

Duck the alarm under a reply or wake-started exchange so speech remains clear;
restore full level after the exchange. Neither speech nor wake restarts its ring
time or dismisses it. “Hey Arya, snooze five minutes” and “Hey Arya, stop” are
ordinary requests answered by countdown updates/cancellation. Ending an alarm
restores the prior state.

## 11. Changing the chat model on an attached voice connection

Use the authenticated socket. `start.models: true` includes the catalog in ready;
omitting it skips lookup and does not affect command-based selection:

```json
{"type":"ready","model_catalog":{"model":"agent","provider":"litellm","providers":[{"slug":"litellm","name":"LiteLLM","models":["agent","beta"]}]}}
```

`model`/`provider` describe default inventory selection. Entries contain display
names, slugs, and IDs only; unconfigured providers/credentials are excluded.
Reuse the catalog for the connection; no refresh request exists. Failed lookup
or an 8 s timeout yields `{"providers":[]}` without breaking voice.

Every ready includes current selection. Request it again with
`{"type":"current_model"}`:

```json
{"type":"current_model","current_model":{"model":"beta","provider":"openrouter","reasoning_level":"high","reasoning_override":"high","reasoning_support":"supported","reasoning_levels":["low","high"],"pending":false}}
```

```jsonl
{"type":"command","name":"model","args":["beta","--provider","openrouter","--session"]}
{"type":"command","name":"reasoning","args":["high"]}
{"type":"command","name":"model","args":["beta","--provider","openrouter","--reasoning","high","--session"]}
```

Either command accepts `["reset"]`. Model reset restores voice default, else
gateway default. The command reply includes name, arguments, reply/error, and
confirmed `current_model`; refusals may be reply text. Display returned values,
including after reconnect.

Writes wait for the current run and precede the next submission; playback can
finish. Reads while waiting show confirmed values with `pending:true`; competing
writes return `change_pending`. Replacement drops undispatched writes; dispatched
writes settle before the replacement snapshot.

Null `reasoning_override` follows default; null effective level/model/provider
means unknown. Offer nonempty advertised levels unless support is `unsupported`.
With `unknown` support, mark offered levels “Not confirmed for this model” and
allow reset. Unknown with an empty list offers none.

## 12. Mute and volume

The device owns microphone mute and playback volume. Report after every ready
and every change, including server-requested changes:

```json
{"type":"controls","muted":false,"volume":0.4}
```

`muted` is Boolean. `volume` is 0–1 on the device's volume scale, covering
replies, tones, and countdowns; 0 is silent, 1 loudest. Devices without a volume
control omit it and ignore incoming volume.

The server sends the same frame with only requested fields:

```json
{"type":"controls","muted":true}
```

Apply and report actual values even if unchanged, including when hardware blocks
unmuting. Ignore invalid fields independently: mute must be Boolean; volume a
number in range. Volume applies immediately to playing audio. Mute follows
section 4, and unmute enters standby. Neither request plays a tone or changes a turn.
