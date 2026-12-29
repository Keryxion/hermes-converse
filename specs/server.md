# Server spec

Server responsibilities behind the [client contract](https://github.com/Keryxion/arya-specs/blob/main/client.md).
What the server records is defined in [server tracing](server_tracing.md).

## OAuth voice credentials

Serve the [client flows](https://github.com/Keryxion/arya-specs/blob/main/client.md#sign-in-with-oauth) with Authlib on
aiohttp: `POST /v1/audio/oauth/device_authorization`, `POST /v1/audio/oauth/token` and
`GET /v1/audio/oauth/authorize`, with form requests, JSON token and error responses, and
no-store headers. Clients are public (authentication `none`, no scopes); `arya` has the
device-code grant only. All tokens have voice access, including existing commands and tools,
under any device name. Profile-API-key authentication keeps its loopback capabilities probe.

| Limit | Value |
|---|---|
| Device code lifetime; first poll interval | 900 s; 5 s, with RFC 8628 backoff |
| Pending device grants (memory only) | 256 |
| Expired grants kept to report `expired_token` | at most 900 s more, reclaimed on new requests |
| Consent requests; authorization codes (memory only) | 10 min; 5 min; 256 outstanding together |
| Device authorization requests per peer | 10 per minute |
| Token requests per peer | 120 per minute, plus each grant's poll interval |
| Rate-limit buckets; refusal | 1024; HTTP 429 with `Retry-After: 60` |
| Code checks and decisions per profile | 10 per minute together |

A restart discards everything pending. Each decision and approved code is consumed once.

For device codes, `verification_uri` is the dashboard public URL (`resolve_public_url`) plus
`/dashboard-plugins/hermes-converse/dist/device.html`. The dashboard and Hermes Webapp
serve this page. After sign-in the person enters the code, checks it against the device,
then denies access or approves a labeled credential. The code stays out of URLs.
The routes (`POST check`, `POST decide`, `GET credentials`, `DELETE credentials/{id}`
under `/api/plugins/hermes-converse/`) use the dashboard's own sign-in. It calls the profile
gateway's `devices.manage` plugin RPC for decisions, listing and revocation, with the profile
API key supplied only by the backend. An unavailable gateway returns 503.

Register the [official native callbacks](https://github.com/Keryxion/arya-specs/blob/0b24e5b/client.md#sign-in-with-oauth)
by default. A nonempty `android_redirect_uri` overrides the Android registration.
Configure Web callbacks in `web_redirect_uri` (space-separated). Callbacks have a host and path, with no userinfo, wildcard, query or fragment. Authlib
checks the S256 verifier, client and redirect URI; codes are bound to all three. An unknown client
or callback gets a local HTTP 400 `invalid_request` naming the problem; later errors go to the
callback with `state` and `iss`, the HTTPS gateway origin.

For browser sign-in, open the plugin's `dist/login.html` under the configured dashboard
mount. Both the dashboard and Hermes Webapp serve it. After Hermes sign-in, `POST login/request`
identifies the client, callback and unique `credential_id`. Only an explicit approval or denial
calls `POST login/decision`. Revoking the ID cancels an approved code or removes the issued
credential, so a lost token response can be cleaned up without guessing from shared labels.

OAuth endpoints require TLS, including through a loopback TLS proxy that overwrites
`X-Forwarded-Proto`; never trust that header from remote peers, and keep the backend behind a
proxy unreachable directly. Reject foreign `Origin` headers, except on code exchange from the
registered Web origin or Android WebView; Hermes's API-server CORS allowlist also applies.

Store a random 256-bit HS256 signing secret, a unique issuer and credential records in
profile-local `plugin-data/hermes-converse/credentials.db` (0600): credential IDs and JSON
attributes (label, creation and last use), preserving unknown ones, never raw JWTs. JWTs
require issuer, voice audience, subject (credential ID), issue time and unique token ID, and
fixed HS256 validation, plus an active record. Last use is written at most once a minute;
active sockets count and are touched every minute. A record unused for 365 days is revoked,
and listing removes it. Manual revocation deletes the record and closes its sockets with 4401,
keeping conversations and history. Losing the database means repeating onboarding.

Voice JWTs work only on the voice WebSocket and wake-model downloads; administrative routes
still probe the profile API key. JWT clients get model catalogs from Hermes's
`load_picker_context` and `build_model_options_payload`, without unconfigured providers or
refresh, through the existing public filter. Never log tokens, codes, secrets or API keys.

## Voice session instructions

Before sending `ready`, read `CONVERSE.md` from the active Hermes profile. When missing, create
it from the plugin's bundled Markdown. When its SHA-256 is in `defaults/CONVERSE.md.sha256`, the
list of every bundled default released, and it differs from the bundled Markdown, replace it with
the bundled Markdown: it was never edited. An empty file supplies no prose. On a read, creation, or
UTF-8 decoding error, log a warning and use the bundled guidance for this connection.

For each new spoken turn, the Converse channel prompt is the assistant-name preamble, the
connection's copy of the prose, the device identity and its routing guidance, and that turn's
gateway command catalog, in that order. The prose never replaces the generated parts. A reattached turn keeps the prompt it started with.

## Audio transport

Implement the [client audio contract](https://github.com/Keryxion/arya-specs/blob/main/client.md#opt-in-to-opus). Decode input
before level adjustment, VAD, endpointing, and STT; encode after TTS resampling.
Install system libopus with the plugin (`libopus0` on Debian/Ubuntu). Log codec
setup failures and send `4503 audio_unavailable`; do not silently change format.

Count decoded samples for timing and pacing. Decode unexpected DTX-only packets
as digital silence so comfort noise cannot teach input gain. Flush speech and
encoder delay before completion; cancellation discards unsent audio. Replacement
sockets use fresh codecs in their selected format, including for a running turn.

## Voice lifecycle

The server receives microphone PCM continuously throughout a granted activation,
including capture, transcription, thinking, speech output, and speaker drain,
when the client chooses to send it for barge-in (client spec, section 4).
An open socket alone is not an activation. Keep incoming audio processing
independent of agent generation and outgoing TTS.

Separate three decisions: VAD detects sustained user speech; endpointing decides
when an utterance is complete; turn control cancels obsolete output and admits
completed user utterances. How the input's level reaches each of them is in
[audio.md](audio.md). A wake word opens an activation, not an utterance
boundary. A pause after the wake word must not require another wake word.

### Input and reply ownership

Input capture and reply output have independent lifetimes. At most one agent run
owns the conversation at a time. Each admitted request owns a turn ID, cancellation
signal, TTS pipeline, and terminal result. Short transitions between the input
worker and turn driver are serialized; capture, STT, agent calls, and synthesis do
not hold the shared state lock.

| Reply phase | Accepted microphone speech |
|---|---|
| No reply | Preserve pre-roll, capture through endpoint, transcribe, admit a request. |
| Request queued or being transcribed | Preserve further speech; supersede an unstarted reply without losing the original request. |
| Thinking | Stop the reply's output and leave its agent run going; capture and transcribe the continuation. |
| Speaking | Apply playback echo rejection before accepting onset; stop old output and capture genuine user speech. |
| Sent, awaiting speaker drain | Keep playback echo rejection; interrupt queued playback and capture genuine user speech. |

### Barge-in means continuation

Capture onset pre-roll and the utterance once. Stop obsolete reply output, then
submit the continuation to the same Hermes conversation with `handle_message`
while its run continues. Hermes's `busy_input_mode` determines handling: default
`interrupt` redirects the run to answer both instructions; `queue` answers in
order. Carry text from requests not yet handed to Hermes into the next request.
Speak an old completed reply before the continuation if none had played; do not
repeat a reply partly played. With no continuation to answer, speak the unplayed
reply once capture settles.

Use Silero probability and sustained active-turn energy, plus the echo baseline
during playback/tail. Count speech in a short window across word gaps; exclude
the user's speech from the echo baseline. Clicks, room noise, and soft incidental
speech must not repeatedly cut replies. Model failure falls back to energy
without closing the socket. Restart Silero's recurrent state at each new
listening phase (received audio resuming after a gap, a capture ending, a reply
draining, an approval question played), never during a capture. Onset acceptance and capture ownership are separate.

Once capture owns input, old completion/cancel/state/tail callbacks cannot clear
its audio, pre-roll, or pending transcript, or force standby over it. Fence
superseded output against further PCM or agent runs. Hermes serializes runs.

### Cancellation controls

Cancellation is distinct from conversational continuation. Accept an explicit
`cancel` for the matching turn immediately; ignore a stale targeted cancellation.
An untargeted cancel also abandons a capture in progress. Stop the agent and TTS,
discard that cancelled capture, and send `interrupted` then `turn_done` for the
turn that was cut; a capture abandoned with no turn running sends nothing.
Leave the socket and conversation usable. After a turn's `interrupted`, send
nothing more for it but its `turn_done`, and start no other turn's frames
before that. Until 2026-12-20, also accept the bare `{"stop": true}` frame that
older clients send: stop the turn as for an untargeted `cancel`, then close the
socket. The client spec no longer has it; a client closes the socket instead.

`heard` says the device detected a wake word during a turn. It is neither
cancellation nor barge-in: log it with the session, the turn, and the wake
word, and change nothing else, except in a turn that called `no_barge_in`
(Voice tools), where it interrupts the reply.

### Approvals

Hermes owns command approvals, allowed choices, expiry (`approvals.timeout`,
default 300 s), and execution. The plugin presents and answers those requests.

| `approval_choice` | Action |
|---|---|
| `deny` (default) | Answer deny immediately. |
| `once` | Answer once immediately. |
| `ask` | Ask by voice and screen; first valid answer wins. |

With ask, render the approval tone, speak the summary, and send the
[client approval frames](https://github.com/Keryxion/arya-specs/blob/main/client.md#approvals) with Hermes's redacted command and
allowed choices. Pending approval counts as progress; turn timeout does not
expire it. Deny-only prompts are denied without asking or sending resolution.

#### The summary

Build `<assistant_name> wants to <action>. Okay?`. A separate model call receives
Hermes's command/description and writes only the action in at most twenty words.
It creates no turn or history. On failure substitute Hermes's description.

#### The answer

A second separate model call classifies speech using the summary and offered
choices; it returns an allowed choice or unclear:

| Reply | Choice / outcome |
|---|---|
| Plain yes | `once` / approved. |
| Yes for this conversation | `session`, falling back to `once` if unavailable / approved. |
| Always allow | `always`, falling back to `once` if unavailable / approved. |
| No | `deny` / denied. |
| Unclear or classification failure | Ask once more; a second unclear answer denies. |
| Matching screen response | Offered choice / approved or denied. |
| Hermes expiry | No answer; Hermes expires it / expired. |
| Turn cancellation | Deny / cancelled. |

Never widen plain yes. Ignore mismatched, repeated, unoffered, or other-device
responses. Send `approval_resolved` when settled. Without an attached device,
hold until Hermes expires it; on reattachment send the same pending request and
speak its summary again.

While pending, speech answers the approval instead of starting a new request.
Do not classify the summary's echo as an answer. After question drain, listen
without the playback echo gate or interruption threshold, so a quiet one-word yes
works; send state listening. On answer send state thinking. Repeated questions
return through speaking/listening. Speak no secrets; refusals say the action did
not run. Neither model call adds conversation history.

### Endpointing, completion, and recovery

`endpoint_silence_ms` (default 700) is a candidate pause. Without Smart Turn it
ends capture. Smart Turn is enabled by default; `smart_turn_enabled: false`
disables it. When enabled, a complete-sounding utterance ends; otherwise recheck
each further window until `endpoint_max_silence_ms` (default 3000) of continuous
silence. Speech resets the pause. Recheck audio received during inference before
committing; speech there keeps capture open.

In the first capture after granted wake, until 1 s of speech follows onset,
only the maximum-silence limit ends a pause, with or without Smart Turn. This
preserves “Hey Arya … set a timer”.

Implement [endpointing controls](https://github.com/Keryxion/arya-specs/blob/main/client.md#push-to-talk). Commit bypasses Smart
Turn and wake pause; an accompanying on setting applies at the commit marker.
Until 2026-12-20, also accept legacy bare `{"commit":true}` with the same meaning.
Onset/barge-in detection stays active when automatic endpointing is off.

The 60 s utterance cap is a memory backstop. At the cap, split at the last pause
of at least 300 ms, carrying everything after it into the next capture; with
no pause split at the cap. Record `max_utterance` without losing words. Empty or
failed STT starts no run, releases capture, and leaves an open activation
listening. Later speech still works as continuation after a premature endpoint.

Follow [client lifecycle ordering](https://github.com/Keryxion/arya-specs/blob/main/client.md#the-turns-state), including explicit
state changes, terminal frames, optional next_action, and transcript timing.
Send mute immediately through controls. Send listen when requesting an
answer. Never infer these actions from reply text.

Pace PCM against the implied playback clock: send first audio immediately; wait
before further chunks when the queue end is over 1.5 s ahead of now. If TTS falls
behind, restart from now. Interrupt pacing waits immediately and exclude them
from turn timeout. Client state leaving speaking ends playback, subject to a
bounded tail timeout. Keep echo protection until then; ignore other-turn reports.
Tail interruption replaces pending completion as specified in the client contract.

Count tool starts and provider-reported reasoning tokens, not estimates or
reasoning previews. Emit thinking every 5 s until terminal output/disconnect.
Send transcript pieces on speech submission without delaying PCM. Generated
text, transmitted PCM, and client drain are distinct; never describe them to the
agent as proof the person heard the reply.

Quiet counts received idle silence only. Reset on speech onset, turn start/end,
playback drain, and received audio after a gap of at least 1 s. Capture, STT, and
reply processing do not accrue quiet; restart at the first eligible audio.

Disconnect stops capture and drops audio not yet handed to the agent. A running
turn continues in Hermes and may reattach; completed-away replies remain in
history without queued speech. Preserve Hermes receipts/history/compaction and
never resend an unacknowledged request.

### Diagnostics and acceptance

Use [server tracing](server_tracing.md) for capture, endpoint, STT, generation,
TTS, and ownership measurements. Log accepted onsets with effective detector,
input/reply phase, session, and turn ID; an energy candidate alone does not prove
Silero acceptance. Endpoint traces include mode, windows, wake flag, reason,
final pause, and longest pause spoken through. Automated regressions use
deterministic PCM/public speech; private diagnostic recordings stay uncommitted.

## Named Aryas

Keep each profile-local device's routing identity, optional room/aliases, and
Hermes session reference in `plugin-data/hermes-converse/devices.db`. Device
labels are unique within that profile. Authenticate with the API-server key
before conversation access; names are routing labels, not credentials, and
key-sharing clients share the access boundary.

A same-name replacement closes the old socket `4409 attachment_replaced` and
takes over the running turn. Fence old attachment callbacks; closing a socket
alone does not prove its speaker is silent. Supply trusted source-device context
to tools; transcript text cannot choose that identity.

Hermes owns conversation history, deletion recovery, compression, and retention.
Use its existing APIs rather than a second conversation store or compactor.
There is no inactivity expiry. Configure compression with `compression.threshold`
and `compression.threshold_tokens`; the latter caps the trigger, not retained
context. Preserve routing identity through compaction and recover local standby
bookkeeping when needed.

Prompt both names, routing identity, proactive output, and the requirement for
successful tool receipts before confirming countdowns/reminders. Prompt guidance
cannot override a scheduling tool's refusal.

### What `start` accepts

Names are strings of at most 98 characters as sent, without control characters.
Trim them, collapse internal whitespace, and apply Unicode NFC. Normalized
spellings identify the same device; `ready` returns the names in use.
The listener determines the Hermes profile.

| Input | Result |
|---|---|
| No first frame within 5 s; binary; invalid/non-object JSON; `type` other than `start` | `4400 bad_start`. |
| Missing, non-string, blank, overlong, or control-containing name; combined title over 100 characters | `4400 bad_start`. |
| Any `profile`, `name`, `conversation`, or `conversation_id` field | `4400 bad_start`. No profile-prefixed route exists. |
| Unknown `audio_format`, or an Opus rate the client spec does not list | `4400 bad_start`. |
| PCM16 rate outside 8000–48000 | Clamp to nearest limit. |
| PCM16 rate that is not an integer | Use default. |
| Non-numeric or non-positive `quiet_interval` | Disable `quiet`. |
| `quiet_interval` above 3600 | Use 3600. |
| `transcripts` or `models` other than `true` | Use false. |
| Non-string `after` | Treat as absent. |
| `after` outside this conversation | `new_session: true`. |
| Other fields | Ignore. |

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
| Missing, non-string, or trimmed-empty `typed.text` | Ignore; otherwise trim. |
| Stale, duplicate, or unoffered `approval_response` | Ignore. |
| `heard`, whatever its contents | Record; no answering frame, except under `no_barge_in`. |
| Unsolicited or late `client_diagnostics` | Ignore. |
| `wake` without nonempty string `claim_id` and `wake_word` | `{"type":"error","error":"bad_wake"}`. |
| Invalid command name or arguments | A `command` error. |
| Malformed, non-mono, or non-20-ms Opus | Close `4400 bad_audio`. |

## Wake words

The server sets each device's wake phrase and serves the models that detect it,
so devices using the same phrase send identical wake claims. Every wake-word
device starts with a bundled `Hey Arya` model on first setup.

| Setting | Default | Meaning |
|---|---|---|
| `wake_word` | `Hey Arya` | The default phrase for every named device. |
| `device_wake_words` | none | A phrase for particular devices by `device_name`, such as `{"Den Echo": "Hey Sakura"}`. |
| `device_wake_cutoffs` | none | A microWakeWord `probability_cutoff` for particular devices by `device_name`, from `0.5` up to `1`, such as `{"Den Echo": 0.5}`. Lower wakes more easily and by mistake more often. |
| `wake_word_repositories` | `[{"repository":"Keryxion/wakewords","ref":"main"}]` | Ordered list of public GitHub dictionaries, each with its own branch, tag, or full commit hash. Omitted `ref` means `main`; `[]` uses only bundled and cached models. |

For example, load the shared dictionary and a household dictionary:

```json
{"wake_word_repositories":[
  {"repository":"Keryxion/wakewords","ref":"main"},
  {"repository":"your-org/household-wakewords","ref":"v1"}
]}
```

A dictionary's format is defined in `Keryxion/wakewords`. The server reads its
root `index.json` (`version: 1`), whose `entries` give each `phrase`, its
`description`, entry `version`, and `manifest` path, and each phrase manifest,
whose `models` map gives a pinned `url` and `sha256` for `micro_wake_word` and
`open_wake_word` (microWakeWord also lists its `.tflite` in `files`). Reject
other index versions. Only entries with trained models are offered.

Combine the entries of all configured dictionaries. Phrases that differ only by
case or spacing are one phrase; for a phrase listed more than once, the last
repository in the list supplies its whole entry. A phrase is selected exactly as
the combined listing spells it. Reordering sources affects the next selection;
it does not replace a device's installed model.

Refresh the dictionaries when the `set_wake_word` tool lists or selects a
phrase, and when a configured phrase has no cached models. Resolve each
repository's `ref` to its own commit from the repository's Git refs, and read
its index and manifests from that commit at `raw.githubusercontent.com`; an
unchanged commit is not read again. Keep each dictionary's last good index in
memory when its refresh fails, report that source's failure, and continue
loading the others.

Download a selected phrase's files from its pinned URLs, verify every hash, and
cache them before sending the switch command. Record the source repository,
commit, entry version and artifact hashes in `source.json` beside the cached
model. Refreshing dictionaries does not install new models: a cached phrase
changes only when that phrase is selected again. A cached phrase still works
when GitHub is unavailable. A failed download leaves the cached model and the
active phrase alone.

Cached models live in the profile's `plugin-data/hermes-converse/wake/<slug>/`,
where `<slug>` is the phrase in lowercase with spaces as `_` (`hey_arya`). A
folder holds a microWakeWord `manifest.json` with its `.tflite`, an openWakeWord
`<slug>.onnx`, or both. `ready` and `set_wake_word` offer only the format the
device named in `start`'s `wake_word_format` (client spec, section 8), with its
URL and the file's `sha256`. A phrase with nothing cached is still sent, with
empty `models`. A device that sends no `wake_word_format` has no wake word from
the server: no `ready.wake_word`, no `set_wake_word`, and the tool reports
`model_unavailable`. In the served microWakeWord manifest, name
the `.tflite` by its content hash and rewrite the model reference to that local
filename, so a changed model also changes the manifest hash advertised to
clients.

Serve the files at `GET /v1/audio/wake/<slug>/<file>` on the API server, with
the same API key as the voice route in `Authorization: Bearer`. Serve only
files in that folder; answer anything else with 404, and a missing or wrong key
with 401.

“Hey Arya, change your wake word to Hey Sakura” calls the `set_wake_word` voice
tool with `phrase: "Hey Sakura"`. Without `phrase`, the tool lists the combined
dictionary's phrases, their available model formats and descriptions, and the
device's configured phrase. With a phrase, download and verify its models
before sending the command; a phrase with no model in the device's format fails
with `model_unavailable`, and `Hey Arya` needs no download, since devices
bundle it. The tool acts on the device attached to the calling conversation; it
has no device argument. Send `set_wake_word` with its models on the open socket
(client spec, section 8), and save the phrase in `device_wake_words` when the
device reports that it switched. A device override takes precedence over
`wake_word`.

A device with a cutoff is offered a copy of the cached manifest that differs only
in `probability_cutoff`. The phrase is unchanged, so its claims still compete
with other rooms'. It has no effect on a phrase with no cached model.

When a connected device's configured phrase or cutoff changes in the settings, select
that phrase and send `set_wake_word` the same way, within a few seconds and
without a reconnect. An offline device receives its phrase in `ready` on
reconnect. `ready` never waits for GitHub: it carries the models already
cached, and a configured phrase with none cached is selected and sent in
`set_wake_word` once the device is connected.

Allow one switch at a time per device. Confirm that the device changed only
after its `wake_word_set` reports `ok` for that phrase, within 30 seconds. An
error, disconnect, or missing result does not confirm a switch. Report a failed
switch as failed; the device keeps its previous model and phrase, and
`device_wake_words` is left unchanged, so the device hears its previous phrase
in `ready` when it reconnects. `assistant_name` remains the client's choice,
independent of the wake phrase.

| Tool result | Meaning |
|---|---|
| `{"wake_word":"Hey Arya","phrases":[{"phrase":"Hey Sakura","formats":["micro_wake_word","open_wake_word"],"description":"..."}]}` | No `phrase` was given: the device's configured phrase and the phrases on offer. `unavailable_dictionaries` lists repositories that could not be refreshed. |
| `{"result":"ok","phrase":"Hey Sakura"}` | The device reported that it switched. |
| `{"result":"failed","error":"..."}` | No switch was confirmed. `unknown_phrase`, `model_unavailable`, `download_failed` and `hash_mismatch` come from the server before anything was sent; `model_unavailable`, `download_failed`, `hash_mismatch` and `load_failed` come from the device; `timeout` and `disconnected` mean it did not answer; `setting_not_saved` means the device switched but its setting could not be written. |
| `{"result":"not_attached"}` | No device is connected to this conversation. |
| `{"result":"not_a_device"}` | The call was made from a chat that is not a voice device. |

### Wake selection

| Setting | Default | Meaning |
|---|---|---|
| `arbitrate_enabled` | false | Disabled selection grants each valid claim immediately. |
| `arbitrate_policy` | `wake_signal` | Rank confidence, volume, detection time, then arrival order; a missing signal ranks behind a present one. |
| `arbitrate_wake_window_seconds` | 0.75 | Collect same-phrase claims by server arrival time. |
| `arbitrate_device_id` | none | Optional label prefix; append a unique socket ID for distinct candidates. |

These are server settings, not start fields. Selection does not use start.device_id,
area, person, transcripts, or streamed audio. Keep the client deadline at 1000 ms;
a larger server window leaves less transit/scheduling time. Existing saved window
values are retained until changed.

### Wake decision message

A `wake_grant` or `wake_deny` may carry `message`, a string the device shows
exactly as sent (client spec, "Wake request and decision frames"). Compose it
on the server, keep it to at most 32 characters by truncating, and omit it
when there is nothing to say: never send `null` or an empty string.

| Mode | `wake_deny` | `wake_grant` |
|---|---|---|
| Normal | The winning device's `device_name`, such as `Family`; omitted when the winner has no name. | No `message`. |
| `HERMES_VOICE_DEBUG=1` | The winner's name, then the input that decided between the winner and this device, the winner's value first: `Family c.97 v.12 > c.93 v.10`. | This device's inputs and the number of claims ranked: `c.93 v.10 1of2`. |

In the debug form `c` is `confidence` and `v` is `volume`, to two decimals
without the leading zero, or `-` when the device did not report it. Both are
shown when either decided. When detection time decided, the numbers are
`t-35ms`, how much earlier the winner's `heard_at` was, or `t > t-` when this
device sent no `heard_at`. When arrival order decided, they are `first`. The
numbers are plain ASCII and are kept whole; the name is shortened to make room
for them. A device name is sent as the device gave it on `start`.

A decision made without an election has no `message` in either mode: with
arbitration disabled, or for a device that is not registered.

A message only says things about the election its own claim was in. The name
and numbers of a winner reach only the devices that competed with it, which are
devices connected to this server and profile with its API key. Election numbers
are sent only while `HERMES_VOICE_DEBUG=1`.

## Gateway conversation

Every voice conversation is a gateway session on the `converse` platform, the
same kind of session a Telegram or Slack chat has. The plugin registers the platform;
it needs no credentials and is enabled with the plugin. The WebSocket route, its URL,
and API-key authentication stay on the API server.

| Voice event | Gateway interface |
|---|---|
| Endpointed utterance | `handle_message` with a text `MessageEvent`; the voice prompt is its `channel_prompt`. `reply_expected` is false, so the model may stay silent at speech not meant for it; a `typed` message leaves it unset |
| Reply text as it is generated | `on_stream_delta` plugin hook |
| Final reply | `send` marked `notify`; speaks only what the stream did not carry |
| Turn settled | `on_processing_complete` |
| Barge-in | the continuation goes to `handle_message` while the run is going; the run is not interrupted |
| `cancel` | `interrupt_session_activity`, then wait for the turn to settle |
| Tool and reasoning progress | `pre_tool_call` and `post_api_request` plugin hooks |
| `command` from the client | the gateway command named in `name`, with `args`, stopping a turn in flight only for canonical `new`; its reply is not spoken and goes back to the client in a `command` frame |
| Model selection | the authorized gateway `/model` command; read the resulting session route and reasoning level into `current_model` |

The chat is the device's conversation: chat name
`<assistant_name>: <device_name>`, user `recipient_id`, user name `device_name`.
Hermes owns the session, its history,
compaction, and its place in the web UI. Every event comes from a socket that
presented the API key, so the platform is registered as trusted inbound and needs no
user allowlist or pairing.

A message another producer submits to the session, such as a Cadence wake or a
background process completion, runs as an ordinary turn. Its final reply reaches
`send` and is spoken on the attached device without a wake word. Outcomes:

| Situation | Outcome |
|---|---|
| Device attached and idle | Spoken once. |
| Device capturing or replying | Spoken after the current exchange. |
| No device attached | `send` succeeds; this is not delivery, and nothing is queued for a later connection. |
| Reply expired after 60 s | `send` reports failure; nothing is queued for a later connection. |
| `speak_this` with `""`, or an empty, `[SILENT]` or `NO_REPLY` reply | No speech. |
| Voice turn interrupted | Its late reply is discarded. |
| Stream delta arriving after the final | Discarded, so nothing is spoken twice. |

Status text meant for a screen (busy acknowledgements, tool progress, error notices)
is never spoken; the platform's display defaults turn it off. Approval prompts are
answered as described under Approvals, and clarify prompts are cancelled.

The gateway serializes the session. A stopped turn can outlive its stop, for
example inside a long tool call; the next request is admitted behind it, and the
stopped turn's late reply is discarded. A device is never refused because an
earlier turn has not settled.

At startup a socket waits up to 30 s for the platform to connect. When the
platform is not hosted, the connection is refused with `conversation_unavailable`.

## Admin connections

Implement [admin frames and authentication](admin.md). Send device changes to
every admin connection. Handle each request in its own task so a pending set
cannot block later frames.

Store `last_attached` and `address` in the device row's JSON settings at attach/
detach. Address is the first X-Forwarded-For value, otherwise the socket peer;
keep it while detached. At startup and hourly, delete unattached devices older
than 30 days and their conversation-routing rows; retain Hermes sessions. Seed
missing last_attached with now. Reconnecting after removal creates a new device
and conversation. Broadcast device_removed for each deletion.

## Announcements

Accept [admin announce requests](admin.md#announce) or the agent announce tool.
The tool is in the `converse_global` toolset, on for every platform; the other
voice tools are in `converse_voice`, on by default for voice conversations only.
Normalize targets as device_name and match exactly; use whichever conversation
is attached. Render the announcement tone before prepared speech. Wait behind
capture/reply/drain, expiring after 60 s; never queue for later attachment.
Answer after acceptance/skipping, without waiting for playback.

The agent tool accepts message and reaches every attached device except its
caller; a non-device conversation reaches all. Return `{"result":"ok","devices":2}`
with the accepted count (possibly zero). Announcements create no agent run,
conversation message, transcript, or replay; a later answer has no announcement
context.

## Mute and volume

Keep device controls reports in memory while attached, exposing last muted/volume
values to admin connections; absent/detached values are null. Admin set sends one
controls frame and waits for a report or 2 s, then returns the actual device entry.
The controls tool uses the same path, acting immediately. Client application
and hardware restrictions are defined in [client controls](https://github.com/Keryxion/arya-specs/blob/main/client.md#12-mute-and-volume).

## Commands from a device

A `command` frame names any gateway command in `name`, without a leading slash.
`args` is an array of strings, defaulting to `[]` when omitted. Reject other
argument types with `bad_command` before stopping a turn or sending a command.
Join the arguments with spaces after `/<name>` and let the gateway's own
command parser interpret the resulting text for the device's conversation,
as it would a chat user's command. Return its
reply in a `command` frame without speaking it. There is no list of allowed
commands: a device holding the API key can run what a chat user can, including
commands that change approvals.

For model and reasoning commands with arguments, serialize the change behind submitted
voice work and ahead of its next submission. Dispatch Hermes's session-scoped
`/reasoning` through normal command authorization. Read back the session override
before confirming a picker write. Advertise exact supported efforts from Hermes's
OpenRouter or Nous catalog, intersected with its command parser, or the gateway's
model-specific Codex wire levels. Missing metadata
or an unknown route yields unknown support with the levels Hermes's `/reasoning`
command parser accepts, which are unconfirmed for the model; an explicit negative
yields unsupported with no levels. Supply the same levels to the voice agent on each
turn. When unknown support carries no levels, the agent says there is no confirmed list.

Answer a `commands` frame with Hermes's command registry as its Telegram
command menu lists it: each command that runs outside a terminal, with its
description, aliases, `args_hint`, and subcommands, then plugin commands. Do not
filter by the slash-access policy; the gateway applies it when a command runs. Answer
a `command` frame whose `name` is not one of Hermes's commands or aliases with
`unknown_command` instead of sending it.

After a command that starts a new conversation (`new`, or any alias of it), send the answer and
then close the socket with `4410 conversation_changed`. Do not move the live
socket to the new conversation: the device reconnects and attaches to it in the
ordinary way. The conversation keeps the title
`<assistant_name>: <device_name>`.

## Catching up

Use Hermes's stored messages, not another history store, for
[transcripts and reconnect](https://github.com/Keryxion/arya-specs/blob/main/client.md#user-and-assistant-transcripts).
User frames and closing assistant frames carry Hermes's opaque message ID.
Find each request by its own turn_id/platform message ID, never the active run.
Around cancellation/handover, settle storage first: send a stored user message
before interruption, otherwise none. If history cannot be read, send none.

For mid-run messages, Hermes stores origin JSON with the ID before the words,
without a platform message ID; redirected copies have a steer wrapper. Read the
origin ID and strip metadata/wrappers from live and replayed text. With
privacy.redact_pii, hashed origin IDs prevent this lookup and yield no transcript.

Replay only user/assistant messages, including compacted messages still retained.
Take assistant text, Markdown and links included, from stored reply/speak_this
content, not synthesized audio; silent replies are absent. Replay after ready and
before live output: the most recent 100 messages after a valid cursor, otherwise
the latest 20, in chronological order. Report cursor validity in
ready.new_session when after was supplied.

### A turn running at reconnect

Replay only the running turn's stored user message in completed-message replay.
Then send its assistant text so far without a message ID, current state/counters,
and pending approval, as ordered in the client spec. Resume pieces after that
snapshot; synthesize only text generated after reattachment with fresh codecs.

### Nobody attached

Do not synthesize or queue speech. Replies remain in history for display-only
catch-up. speak_this, play_tone, standby, controls, set_wake_word, and countdown
return not_attached. Pending approvals remain held until Hermes expiry or
reattachment.

## Client diagnostics

The no-argument client_diagnostics tool asks only this conversation's attached
client, using [client diagnostic frames](https://github.com/Keryxion/arya-specs/blob/main/client.md#client-diagnostics). Return
version, build, diagnostics, and optional platform, excluding type/request_id and
other top-level fields. Failures return `{"error":"..."}`; non-device calls
return not_a_device. Never substitute cached snapshots, release versions, or logs.

Generate a fresh request ID; accept only a matching response on that socket.
Wait asynchronously at most 5 s. Return not_attached, disconnected, timeout,
or the client's collection error as appropriate. Replacement never inherits a
pending request; ignore late, unsolicited, or mismatched replies. Oversized
(32 KiB), malformed, or non-finite snapshots return invalid_response. Treat
strings as untrusted data; exclude secrets and conversation content.

## Voice tools

The agent has tools for controlling or inspecting the device it is talking through and
its conversation. They act only on the device whose conversation calls them,
except `announce`.

Tools act on their calling turn, whether started by speech or server output.

| Tool | Arguments | Effect |
|---|---|---|
| `set_wake_word` | `phrase` (optional) | Lists available phrases and model formats, or requests a switch on this device and reports its result (Wake words). |
| `controls` | `muted` (optional boolean), `volume` (optional number from 0 to 1) | Reads the last reports or immediately sends the supplied fields in a `controls` frame. Waits for a report or 2 seconds; `reported` is true only if each requested field was reported since sending. Values are last reports, not proof that the request caused them. |
| `announce` | `message` | Announces `message` on every other attached device (Announcements). |
| `speak_this` | `text` | The device says exactly `text`, and nothing else the turn produces is spoken. |
| `play_tone` | `tone`: `confirm` or `error` | [Play the tone](#play_tone) in the reply audio. |
| `standby` | None | The device goes to standby when this turn's playback has drained: `turn_done` carries `next_action: "standby"`. It stops sending audio and waits for the wake word or Talk. |
| `no_barge_in` | None | From the call until this turn's playback has ended, microphone audio does not interrupt the turn. |
| `report_false_wake` | `reason` (optional) | Records a false wake in the diagnostic recording (`report_false_wake`). |
| `request_review` | `reason` (optional) | On “please review this”, appends a review marker. Without an inline reason, asks “What should I look at?” once and stores the answer or an empty reason after 20 seconds (queued prompts count from playback completion). Does not request standby. Results: ok, recording_off, no_capture, busy (question not queued), not_a_device, not_attached. |
| `command` | `name`: a gateway command without a leading slash; `args`: an array of strings, default `[]` | Runs the command in this conversation and returns its reply to the agent. |
| `client_diagnostics` | None | Returns a fresh diagnostic snapshot from the attached client, as described above. |

### `speak_this`

By default speak reply text. The first speak_this call suppresses subsequent
ordinary reply text for that turn; earlier reply text still plays. Speak each
tool text in order, exactly; empty text adds no speech. Called first with empty
text, it makes the turn silent. Reset to ordinary reply speech next turn.
This applies equally to server-started turns. play_tone alone does not suppress
reply text; combine with empty speak_this for a tone-only confirmation.

### `play_tone`

Render the [specified notes](https://github.com/Keryxion/arya-specs/blob/main/tones.md)
in the reply audio after all speech produced before the tool call and before
any speech produced after it. The agent can request `confirm` or `error`.
The server plays `approval` just before it speaks an approval question.
When the device has no active turn, queue the tone as a separate transient
output after any pending audio.

Send a tone joined to the first audio of the speech after it, not ahead of it:
sent alone, it plays out while that speech is still being synthesized and the
device's buffer runs dry. A tone with no speech after it goes out when the
reply's text ends.

### `standby`

Call when the person signs off, not merely when a task finishes. After drain,
next_action standby ends the exchange. Otherwise preserve interaction mode:
hands-free listens until quiet; released Talk stays standby. Do not detect
sign-off from reply text. Failed/cancelled/interrupted/timed-out turns omit
next_action; server-requested listen is defined by the client contract.

Results are ok, not_a_device, or not_attached. The latter two have no effect
and queue nothing.

### `report_false_wake`

Marks a recent wake capture for export as described in [recordings.md](recordings.md).
On ok, silences the turn as an empty `speak_this` does and acts as `standby`.
Results: ok, recording_off, no_wake, already_reported, not_a_device, not_attached; only ok has effects, after marker acknowledgement.

### `controls`

Use `muted: true` when asked to mute or stop listening, and send it at once.
The device mutes immediately while the reply continues. A muted device cannot
hear a voice request to unmute; `muted: false` can be requested from a running
turn. A missing report, a false `reported`, or a different reported value does
not confirm the request.

### `no_barge_in`

The agent calls `no_barge_in` for a reply that should not be cut off by sound
at the microphone: the person said the assistant keeps interrupting itself, or
its replies keep being cut with nothing meant for it heard. The device does
nothing different: sending barge-in audio remains optional; it keeps reporting `heard`.

The hold belongs to the turn that called the tool. It starts at the call,
whether or not audio has been sent, and ends when that turn's playback has
ended: the device reports leaving `speaking`, or the playback tail times out.
The next turn is an ordinary one. Nothing is stored.

| During the hold | Effect |
|---|---|
| Microphone audio | Not an onset: no interruption, no capture, no request. |
| `heard`, any wake word | Interrupts the reply as accepted speech does, and what the person says next is captured as the continuation. The hold ends. |
| `cancel` | Stops the turn, as always. The hold ends. |
| `wake` granted (Talk, a new activation) | The hold ends; the activation is heard normally. |
| `stop`, disconnect | Close the attachment, as always. |

- Speech accepted before the call already interrupted the turn: its capture
  goes on and becomes the next request.
- The continuation after an interruption is a new turn, without the hold.
- A turn that also calls `standby` ends as standby says; immediate device mute
  remains in effect until explicitly unmuted.
- An approval's answer is still heard once its question has played.

### `command`

A person at a device with no screen cannot type a command or tap a button for
one, so they ask: "start over", "compress this, you're getting slow". The agent
runs a gateway command for its own conversation. `name` is the command without
a leading slash. `args` is an array of strings, one per argument; omit it for
no arguments, the same as `[]`. For example:

```json
{"name":"new","args":[]}
```

```json
{"name":"compress","args":["here","3"]}
```

The commands and aliases are the ones listed by the `commands` frame (Commands
from a device), including plugin commands; there is no separate allowlist. Unknown commands return
`unknown_command` without asking for approval or sending them to the gateway.
The gateway's slash-access policy still applies. The reply is the tool result,
not speech; the agent says what matters in its own words.
The voice prompt includes this catalog with descriptions, aliases, argument
hints, and subcommands. It tells the agent to call `command` with
`{"name":"new","args":[]}` when the person asks to start a new session or start over.

The person approves every call before it runs. The agent does not decide what a
command does to the conversation: it is asked as for a Hermes approval
(Approvals) with `approval_choice` `ask`, whatever the device's setting. The
`approval` tone plays, then the server, not the agent, says what will happen,
from the description listed by the `commands` frame and `args`:

> Arya wants to run a command for you: start a new session, with fresh
> session ID + history. Okay?

`approval_request` carries the same summary, the command as given, and choices
`once` and `deny`. Answers use the spoken or on-screen flow under Approvals;
approval applies only to this call. Only `once` accepted before the
`approvals.timeout` deadline permits submission to the gateway. Denial,
cancellation, or expiry returns `denied` and runs nothing. Late answers do not
revive the request. This question does not resolve a Hermes execution approval.
When Hermes asks for confirmation of the same gateway command, satisfy that
confirmation once with this call's approval; do not change any approval setting.

A command that starts a new conversation (`new`, or any alias of it) returns
`{"result":"Approved. The new conversation starts when this reply has played."}`
after approval. This acknowledges deferral, not execution. Wait until the
calling turn's final reply has played (the device's `state` leaves `speaking`
for that reply, or its playback tail ends), then submit the command and close
the socket with `4410 conversation_changed` after its reply, as after the
frame. Close only if Hermes actually changed the session; a refusal or a failed
command leaves the socket open. Playback of the approval question or another
turn does not trigger it.
If the socket disconnects or the turn is cancelled or interrupted before the
final reply has played, drop the deferred command.

Model and reasoning changes approved by the voice tool run before the following voice turn.
Other commands are submitted while the turn is running, without first stopping
it. Hermes's mid-run command policy applies: approval does not override a busy
refusal. For example, `compress` can return a busy reply instead of compressing
the conversation. A command queued by the gateway can execute after the turn;
`failed` means no reply was obtained, not that an accepted command was undone.

Tool results are JSON objects with a `result` string, for example
`{"result":"denied"}`:

| Tool result | Meaning |
|---|---|
| The command's reply | The gateway's response, including any access or busy refusal. |
| `Approved. The new conversation starts when this reply has played.` | A new-conversation command is approved and deferred as above. |
| `unknown_command` | Not a command or alias listed by `commands`. Nothing runs. |
| `bad_command` | The name has a leading slash or an invalid form, or `args` is not an array of strings. Nothing runs. |
| `denied` | The person did not approve it. Nothing runs. |
| `failed` | No command reply could be obtained. |
| `not_attached` | No device is connected to ask. Nothing runs. |
| `not_a_device` | The call was made from a chat that is not a voice device. Nothing runs. |

`denied` also includes a `message` telling the agent to acknowledge the lack of
approval and stop; a renewed user request needs a new approval.

## Countdowns

A countdown is a timer that ends with a tone on a device. The device keeps the
time and rings; the server records its countdowns and relays them. Spoken
reminders are ordinary turns from a scheduler plugin and are not countdowns.

A countdown belongs to one device's conversation. The server provides one tool,
which acts only on the device whose conversation calls it:

| `countdown` action | Arguments | Effect |
|---|---|---|
| `set` | The future time as `at` (ISO 8601) or `in_seconds`; `sound` (`alarm-1` to `alarm-4`, default `alarm-1`); `label` (optional) | Sends `countdown` to the device. Returns `countdown_id` and the deadline. |
| `snooze` | `countdown_id`; the new future time as `at` or `in_seconds` | Sends `countdown` again with the same `countdown_id` and the new deadline. Extends a pending countdown; stops a ringing one and starts it counting again. |
| `cancel` | `countdown_id` | Sends `countdown_cancel` to the device, whether the countdown is pending or ringing. |
| `list` | None | Returns the device's countdowns with their label, deadline, and state: `pending` or `ringing`. |

The device comes from the session, so transcript text cannot set it. There is
no device argument. Another room does not operate this device's countdowns; it
asks this device's conversation, for example "stop your alarm" or "set a
five-minute timer", through a session-to-session plugin. The server provides
nothing for that.

| Situation | Result | Outcome |
|---|---|---|
| Device attached | `set` | `countdown` is sent at once. |
| Device not attached | `not_attached` | Nothing is recorded. The caller decides what to do instead. |
| Called from a chat that is not a voice device | `not_a_device` | Nothing is sent. |
| Time not in the future | `bad_time` | Nothing is sent. |
| No such countdown on this device | `unknown_countdown` | Nothing is sent. |

`countdown_ring_timeout_seconds` (default 900) is how long an alarm rings if
nobody ends it. Send it in each `countdown` frame as `ring_seconds`; the device
enforces it.

Keep a countdown until its device sends `countdown` with `ended` for it, or
until its deadline plus the ring timeout has passed. A device's `countdown` with
`ringing` says it is ringing there (client spec, section 10); it started at its
deadline. Send a device every countdown held for it again after `ready`,
including one whose deadline has passed, so one that reconnects or restarts
shows them; the device decides whether it still rings (client spec, section 10).
A device's `ended` for a countdown, whenever it arrives, removes it: one that
was dismissed or rang out while the device was disconnected is reported after
`ready`. Ignore a report for a countdown the server does not hold. The server
does not ring anything itself and does not send a frame at the deadline.

### Still ringing

Once a device reports a countdown ringing, start a turn in that device's
conversation at 1, 2, 4, 8 minutes after its deadline, doubling, until it
ends. With the default timeout that is four turns. Each says which countdowns
are ringing and for how long, so the agent can do more each time: say something
in the room, tell another room, or tell the owner elsewhere.

When several ring on one device, run one sequence for the device, timed from the
earliest deadline among them, and name every ringing countdown in each turn. When that one ends, time the sequence from the next. No turn starts once
none is ringing.

The turn is an ordinary message submitted to the gateway session. Its reply is
spoken on the device like any other, or not at all when the agent calls
`speak_this` with `""`. A snooze starts the sequence again once the countdown
rings again.

### Stopping by voice

The `cancel` wake word does not end a countdown (client spec, section 10).
The server does not listen for a stop phrase. A person ends a ringing
countdown with the device's button or tap, which the server learns from the
device's `countdown` with `ended`, or by asking the assistant.

The assistant's wake word followed by a request is an ordinary turn. The
countdown keeps its place: the agent ends it with `cancel` or `snooze`, or leaves it
ringing.
