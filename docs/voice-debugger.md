# Finding and inspecting voice recordings

Start with the Voice Debugger on the host that handled the conversation:
`https://<host>/voice-debugger/` (for example, `https://sakura.z13.org/voice-debugger/`).
Sign in with that host's Hermes WebUI login. The HTML shell is public; recording
API requests require the WebUI session and return HTTP 401 without it.

## Find the interaction

1. Filter the sidebar by device name, session ID, or recording ID. Recordings are
   grouped by date and device; each entry shows its start and last activity.
   The browser displays dates in its local timezone.
2. Copy the selected recording's URL. Its `input-<32 hex characters>` suffix is
   the file stem, not a session or turn ID:
   `https://sakura.z13.org/voice-debugger/recordings/input-52c4cb3f0c344adcac394ed84dabdad4`.
3. Read capture/transcription diagnostics before the conversation bubbles. A wake
   denial, empty capture, or STT failure can have no reply turn at all.
4. For an interruption, expand **Microphone during this reply · AEC comparison**
   and compare it with reply audio. Use **Inspect a microphone time window** for
   the seconds around the interruption, including the preceding quiet period.
5. Load the **JSONL timeline** for exact decisions and IDs. Join captures to
   turns by `capture_id`, then follow that `turn_id` through playback and finish.

Recording must have been enabled beforehand with `HERMES_VOICE_DEBUG=1` and
`HERMES_CONVERSE_SERVER_RECORDING=1`. See [recording setup](diagnostic-recording.md)
and the [file/event contract](../specs/recordings.md). Preserve relevant files
promptly: the recorder retains at most 20 sets and removes inactive files older
than 24 hours. Reconnects create separate sets; use `session_id` to find related work.

## Read the files directly

When an agent has SSH access but no browser login, read the service user's files
instead of trying to fetch the authenticated API without a session. On Sakura,
the configured SSH alias logs in as `hermes`:

```sh
# Find recent sets; audio and metadata share a stem.
ssh sakura 'ls -lt ~/.hermes/logs/converse-recordings/input-*.jsonl | head -20'

# Preserve the exact set from a debugger URL, including both WAVs when present.
mkdir -p /var/tmp/agent-scratch/voice-debugger
scp 'sakura:.hermes/logs/converse-recordings/input-52c4cb3f0c344adcac394ed84dabdad4*' \
  /var/tmp/agent-scratch/voice-debugger/
```

The recorder's directory is `~/.hermes/logs/converse-recordings` under the service
user. The separate debugger service can override its source with `RECORDINGS_DIR`
or `HERMES_HOME`; inspect its service configuration if files and UI disagree.
If the ID is unknown, inspect the first JSONL line of candidate sets for
`device_name`, `session_id`, and `unix_ms`; file modification time is last write,
not conversation start. `unix_ms` is UTC epoch milliseconds.

Filter out audio, RMS, and per-block VAD first to get a short event timeline:

```sh
cd /var/tmp/agent-scratch/voice-debugger
jq -c 'select(.event != "audio" and .event != "rms" and .frame.type != "vad")' \
  input-52c4cb3f0c344adcac394ed84dabdad4.jsonl

# Then inspect VAD around the suspected interruption (absolute epoch ms).
jq -c 'select(.frame.type == "vad" and
  .unix_ms >= 1796057273800 and .unix_ms <= 1796057275200)' \
  input-52c4cb3f0c344adcac394ed84dabdad4.jsonl
```

Search `~/.hermes/logs/gateway.log*` and `agent.log*` on the same host with `rg`
for the session and turn IDs. `converse timing` gives streamed/final/spoken text
lengths and PCM chunk counts; gateway warnings and agent tool logs explain work
that JSONL does not contain. A completed turn with zero PCM does not prove there
was no model response. Logs can rotate; search the rotated files too.

## Existing API for automation

With an authenticated WebUI session, the debugger exposes these read endpoints
(paths below are relative to `/voice-debugger/`):

| Request | Result |
| --- | --- |
| `GET api/recordings` | Recording summaries, device/session IDs, times, turn counts |
| `GET api/recordings/<id>` | Turns, transcripts, capture activity, arbitration, VAD summary |
| `GET api/recordings/<id>/events` | Full timeline as a JSON array, not JSONL |
| `GET api/recordings/<id>/audio?direction=input&start=<ms>&end=<ms>` | Microphone WAV for an absolute epoch-ms window, capped at 120 seconds |
| `GET api/recordings/<id>/audio?direction=output&start=<ms>&end=<ms>&turn_id=<turn>` | Reply WAV selected by turn |

Add `view=analysis` to an audio request for levels, spectrum, clipping, and duration.
These endpoints already cover discovery and inspection; a CLI or MCP wrapper
can reuse them if repeated investigations justify it. No extra service is needed
for direct file inspection.

## Interpreting VAD, gain, and echo

Each recorded onset block includes Silero `probability`, the probability threshold,
accepted/rejected reason, accumulated `speech_ms`, required duration, microphone
`rms`, server `gain` (linear multiplier), energy `threshold`, and `echo_gate`.
RMS and gates in these VAD frames describe the server's gained copy; the input WAV
and top-level RMS events preserve received audio before server gain. Silero says
whether audio resembles speech; it does not identify the speaker.

During playback, acceptance requires speech probability, enough voiced duration,
the rolling microphone level above the echo gate, and sustained energy above the
energy trigger. The echo gate uses recent microphone levels with a lag; it does
not compare against the outgoing reply waveform. Inspect pauses and resumed
playback as well as the first reply: a quiet interval can lower the reference
before a louder residual echo arrives.

Client AGC may run outside reply playback. When investigating an interruption,
check whether the client held its gain through playback gaps and the final echo,
and excluded speaker echo from AGC learning as required by the
[audio contract](../specs/audio.md). The server learns input
gain while idle and holds it during captures, turns, and playback (`level.py`).
STT separately high-passes and normalizes a whole captured utterance; that happens
after onset and cannot cause a VAD interruption. Verify deployed client processing
when investigating AGC: a server recording cannot reveal gain or AEC changes
upstream of the received PCM.

The saved data explains which gates passed and allows replay of received audio.
It does not include the detector's rolling level or full energy-window state,
separate pre/post-AEC channels, client gain history, or a measured speaker playback
clock. Compare microphone and reply audio before attributing an interruption to
echo. Reply timestamps are server send times; WAV offsets are concatenated sample
positions, with no inserted silence for wall-clock gaps. Device buffering and
half-duplex gaps matter. `processed_unix_ms` measures detector processing, not
the device's capture time.
