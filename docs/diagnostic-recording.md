# Interaction audio and JSONL diagnostics

Enable recording by setting both environment variables in the gateway service and restarting it:

```sh
HERMES_VOICE_DEBUG=1
HERMES_CONVERSE_SERVER_RECORDING=1
```

Each active conversation writes a file set under `~/.hermes/logs/converse-recordings`:

- `input-<id>.wav`: mono PCM received by the speech detector, before server input gain.
- `input-<id>-output.wav`: mono reply PCM before transport encoding.
- `input-<id>.jsonl`: full client and server interaction frames (including text), audio chunk
  timestamps and sample offsets, and microphone RMS every 100 ms.

A wake claim, accepted capture, or server-initiated turn starts the set with up to 1.2 seconds
of pre-roll. Follow-ups and barge-in stay in the same files. Standby closes the set after
playback finishes and pending captures settle. Idle sockets create no files. Failed wake
and capture attempts are retained; a wake without capture closes after 10 seconds.
Each WAV is created only when its direction receives audio.

The complete decoding contract and JSONL examples are in [the recording spec](../specs/recordings.md).
The `recording_started` event identifies the session, device, detector and both sample rates.
Each `audio` event gives its direction, receipt time and offset in that direction's WAV.
Reply chunks may be sent ahead of playback; their timestamps are send times, not sample end times.
WAV headers are updated on every write so open recordings play to their full written length.
`diagnostic` transcript events contain recognized user text and reply pieces independently of the
client's `transcripts` option. User transcript events include `activation.kind` (`wake` or
`speech`) and `activation.claim_id`, joining the recorded `wake` and `wake_grant` frames.
These local events are not sent to a client that did not request transcripts.
Use `offset_samples / rate` to locate a chunk in the WAV; use `received_unix_ms` to align
microphone and reply audio with the interaction frames. WAVs concatenate received chunks;
wall-clock gaps remain visible in JSONL. Reply timestamps describe server sends, not measured
speaker playback. The microphone is what the client sends after its processing; this does not
capture separate pre-AEC channels from the device.

For VAD or AEC investigation, copy the files with the same ID, listen to the microphone
around the relevant frame, and compare it with the reply waveform and RMS timeline. Recording
continues across turns until standby, up to 24 hours, without a 60-second cutoff.
Reconnects create a new set; `session_id` joins a resumed interaction across sets. If any active
file or the recording directory is deleted or replaced, the next recording event opens a fresh
set, recreating the directory when needed. Deleted audio is not copied into the new set.

To flag a false wake, tell the assistant it was not being called. `report_false_wake` appends
one marker targeting the most recent wake; a wake can only be flagged once. It remains eligible
until another wake is granted or 30 seconds after the exchange ends, whichever comes first.

Say “please review this” to append a review marker. `request_review` asks “What should I look at?”
when no reason was given inline, stores the answer as the reason, and saves an empty reason if
there is no answer within 20 seconds. A review request does not request standby or stop listening.

`turns.jsonl` is the append-only index of completed turns and report markers. Each turn line
includes its session, conversation and device, timestamps, transcript, reply text, recording name, capture/turn
IDs and microphone/reply file pointers. Markers identify the target capture and reporting turn.
At 16 MiB the index is compacted atomically to its newest complete lines (about 8 MiB).
The source recordings still follow ordinary retention; markers do not retain audio indefinitely.

The debugger shows markers and creates files only when **Export audio** is selected.
Negative exports in `negative-samples/` include only the targeted wake's pre-roll and microphone
audio, plus that turn's reply. The report turn is excluded; if the report itself is the wake's
only turn, there is no eligible negative audio. Review exports in `to-review/` include about
the preceding five minutes of turns from the same conversation; the request turn may be included.
Exports are ZIPs containing per-turn WAV clips and `manifest.json`, written by temporary file
and atomic rename. They remain until explicitly deleted. Regrouping at export time does not
change the original recordings or marker log.

Recording is off by default. Enable it with the consent of people whose audio and text may
be captured. Server mute closes and permanently disarms recording for the process; a restart
resets this. Remove either flag and restart to disable recording.

Files are local, owned by the service user (directory 0700, files 0600). Retain at most 1,000
sets, kept for wake-word training; opening a new set replaces the oldest inactive set. If all
sets are active, under 1 GiB of disk is free (nothing is evicted then), or the bounded writer
queue fills, recording stops accepting data. Files older than 7 days are removed on startup,
hourly and when opening a set, except while in use. Household audio and transcripts therefore
stay in working recordings for up to a week; exported training/review clips remain until deleted. A set is typically 1-3 MB, so a full directory uses about
1-3 GB. With the service stopped, remove retained files manually. Audio is not uploaded.

Diagnostics also include each wake election's candidates, reported confidence/volume/time,
winner and deciding ranking input; per-block VAD probability, gain, energy threshold,
speech duration and rejection reason; capture endpoint and STT start, skip, error and completion.
These events exist even when no conversation turn is created. Microphone pre-roll bursts use a
bounded 2,048-item queue and the existing PCM byte budget. If either bound is exceeded, the
retained JSONL includes `recording_stopped` followed by `recording_ended`, both with the reason, and the server logs a warning.
