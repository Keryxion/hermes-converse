# Voice diagnostic recordings

A recording contains one active conversation: its wake/capture attempts, turns,
follow-ups, interruptions, and playback. Barge-in stays in the same recording.
Connection setup, idle audio, and rejected background VAD blocks create no files.

## Files and boundaries

Files live under `~/.hermes/logs/converse-recordings`:

- `input-<id>.jsonl`: UTF-8 JSON objects, one per line; `<id>` is 32 lowercase hex characters.
- `input-<id>.wav`: raw received microphone audio, before server input gain.
- `input-<id>-output.wav`: reply audio before transport encoding.

Each WAV is mono, signed 16-bit little-endian PCM. Its rate is in the WAV header
and recording metadata. Opus transport audio is decoded before recording.
A direction with no audio has no WAV; a failed wake can have only JSONL.

The server keeps up to 1,000 working recording sets: a new set replaces the
oldest inactive one, and inactive sets older than 7 days are removed. No set starts with
under 1 GiB of disk free, and then none is evicted.

A wake claim, accepted capture, or turn starts a recording, including up to 1.2 seconds
of buffered microphone audio and events. It ends after standby and playback completion,
once pending captures and turns settle. A new activation after that starts another set.
The server's playback timeout supplies completion when a client does not report it.
A new turn supersedes an early standby report; an older turn's state report cannot end
a newer turn's conversation.

Denied wakes and empty, abandoned, or failed captures are retained. A wake without a
capture ends after 10 seconds. Failed attempts inside an active conversation remain
in that conversation. Disconnect, shutdown, mute, overflow, and the 24-hour recording
limit also end recording. Reconnection starts a separate set on activity; `session_id`
and `turn_id` join resumed work. Replacing or deleting active files starts a fresh set
on the next event, with reason `files_replaced`; removed audio is never copied back.

`turns.jsonl` appends completed turns (detached completion is text-only): session/conversation/device,
`turn_id`, `capture_id`, `start_ms`, `user_end_ms`, `end_ms`, `transcript`, `reply`, `recording`,
`recordings` (reconnect sources), `microphone`, `reply_audio`; markers add diagnostic fields, `unix_ms`, `session_id` and source `recording`.
At 16 MiB, atomically keep about 8 MiB of complete lines, retaining the newest fitting row. Reject rows over 16 MiB.
If compaction fails after commit, keep that row (at most 32 MiB total) and require recovery before appending again. No age expiry.
False-wake reports immediately preserve the targeted wake and reply, excluding its report turn,
in `negative-samples/<capture_id>/` as microphone/reply WAVs and `report.json`, until deleted; input requires consumed sample boundaries. Maintenance prunes unlocked staging only.
Review markers do not retain audio: export the preceding five minutes of conversation turns
into `to-review/` as ZIPs of WAV clips and a manifest while source recordings remain available.

## Events and ownership

Every event has `event` and `unix_ms` (UTC Unix milliseconds). Frame events also have
`received_unix_ms`, the server's observation time, and `frame`, the original JSON object.
`event` is `client`, `server`, or `diagnostic`. Diagnostics are local and do not require
the client to request transcripts. Unknown fields and event types may be ignored.

The first event is `recording_started`: `session_id`, `device_name` (nullable), `vad`
(detector name), `rate` (microphone Hz), `output_rate` (reply Hz), and `reason`
(`wake`, `capture`, `turn`, or `files_replaced`). Its `unix_ms` includes buffered context.
The final event is `recording_ended` with `reason`. No final event means the recording
is open or was interrupted before finalization. A partially written last line is ignored.

Local diagnostic frames describe boundaries explicitly:

| `frame.type` | Fields and meaning |
| --- | --- |
| `capture_started` | `capture_id`, `wake`: accepted capture before transcription; `resumed: true` when files were replaced during capture. `input_start_sample` starts the consumed input range. |
| `endpoint` | `capture_id`, `reason`, `wake`, `pause_ms`, `speech_ms`: captured utterance endpoint. `input_end_sample` ends the consumed input range (exclusive). |
| `stt_started`, `stt_error` | `capture_id`: transcription attempted or failed. |
| `stt_skipped` | `capture_id`, `reason`: transcription was skipped. |
| `stt_completed` | `capture_id`, `text`, `text_chars`: transcription result, possibly empty. |
| `capture_finished` | `capture_id`, `outcome`: `request`, `answer`, `empty`, or `abandoned`. A request awaits its owning turn. |
| `capture_abandoned` | `capture_id`, `reason`: capture raised or was cancelled. |
| `false_wake` | `capture_id`, `claim_id`, `wake_word`, `turn_id`, `device_name`, `conversation_id`, `reason`: marks and preserves the latest eligible wake, at most once per wake, until the next granted wake or 30 seconds after exchange end, whichever comes first. Explicit sign-off or client-reported standby ends the exchange. Find its capture/audio by `capture_id` across timelines; exclude the reporting `turn_id` from the saved capture. |
| `review_requested` | `capture_id`, `turn_id`, `device_name`, `conversation_id`, `reason`: marks a review request; `reason` is supplied inline, collected by one short question, or empty after no answer. A marker does not change standby or create exported files. |
| `turn_started` | `turn_id`, `capture_id` (nullable), `source`: `speech`, `server`, or `resume`. Join capture to turn by ID, never proximity. |
| `turn_finished` | `turn_id`, `outcome`, `next_action`, `playback_pending`, `end_ms`, `transcript`, `reply`: generation/sending ended; full normalized text finalizes the turn log even while detached. Playback may continue. |
| `playback_ended` | `turn_id`, `reason`: `reported`, `timeout`, `interrupted`, or `disconnected`. |
| `transcript` | `turn_id`, `role`, `text`: user text or assistant pieces. User frames include `activation.kind` and `activation.claim_id`. |

`turn_finished.outcome` is `completed`, `barged`, `cancelled`, `timed_out`, or `error`.
`next_action` is `listen` or `standby`. `server` frames include `speaking`,
`interrupted`, and `turn_done` with their `turn_id`. Prefer diagnostic transcripts
instead of also appending the wire transcript copies. Capture and turn intervals can overlap.
`vad` and `arbitration` diagnostics preserve detector and election details.

End reasons include `standby`, `wake_denied`, `wake_timeout`, `empty`, `answer`,
`abandoned`, `no_audio_data`, `capture_abandoned`, `stt_error`, `disconnected`,
`shutdown`, `mute`, `max_age`, `queue_full`, `queued_audio_limit`, `writer_error`,
and `recording_unavailable`. Overflow also emits `recording_stopped` with its reason.
Disabling the debug gates prevents further writes, including terminal metadata.

## Audio mapping

`audio_file` records WAV `direction` (`input`/`output`), `file_dev` and `file_ino`; archives reject replacements.
`audio` gives `direction`, `received_unix_ms`, zero-based `offset_samples` and sample count `samples`, and input stream offset `input_start_sample`.
Output events also have `turn_id`; select by this ID to separate adjacent replies,
even when chunks have identical send times. Input is shared context and is not
assigned exclusively to one turn.

After locating the WAV's `data` chunk with a WAV reader, a chunk occupies bytes
`2 * offset_samples` through `2 * (offset_samples + samples)` (exclusive), relative
to the start of PCM data. Do not assume a fixed WAV header length.
Its position in concatenated PCM is `offset_samples / rate` seconds.

For microphone wall-clock selection, approximate each chunk's interval as
`[received_unix_ms - samples * 1000 / rate, received_unix_ms]`. Pre-roll bursts
can arrive together, so receipt time is not a device capture clock. Reply timestamps
are server sends, not measured speaker playback; retain whole reply chunks selected
by turn ID. Use `playback_ended` to extend microphone echo inspection through drain.
WAVs concatenate chunks without inserting silence for wall-clock gaps. WAV headers
are patched on each write; a trailing JSONL audio event is not proof of a complete
file after a crash. Limit reads to samples actually present.

`rms` events report microphone `offset_ms` in concatenated PCM and integer-scale
`rms` over 100 ms. Divide RMS by 32768 before converting to dBFS.

## Examples

Conversation with barge-in (audio payloads omitted):

```jsonl
{"event":"recording_started","unix_ms":1800000000000,"reason":"capture","session_id":"s1","device_name":"Family","vad":"silero","rate":16000,"output_rate":24000}
{"event":"diagnostic","unix_ms":1800000001200,"frame":{"type":"capture_started","capture_id":"c1","wake":false}}
{"event":"audio","unix_ms":1800000001300,"direction":"input","received_unix_ms":1800000001300,"offset_samples":0,"samples":1600}
{"event":"diagnostic","unix_ms":1800000001400,"frame":{"type":"capture_finished","capture_id":"c1","outcome":"request"}}
{"event":"diagnostic","unix_ms":1800000001401,"frame":{"type":"transcript","turn_id":"t1","role":"user","text":"Tell me a story","activation":{"kind":"speech","claim_id":null}}}
{"event":"diagnostic","unix_ms":1800000001402,"frame":{"type":"turn_started","turn_id":"t1","capture_id":"c1","source":"speech"}}
{"event":"server","unix_ms":1800000001500,"frame":{"type":"speaking","turn_id":"t1"}}
{"event":"audio","unix_ms":1800000001500,"direction":"output","received_unix_ms":1800000001500,"offset_samples":0,"samples":2400,"turn_id":"t1"}
{"event":"diagnostic","unix_ms":1800000001550,"frame":{"type":"capture_started","capture_id":"c2","wake":false}}
{"event":"server","unix_ms":1800000001600,"frame":{"type":"interrupted","turn_id":"t1"}}
{"event":"diagnostic","unix_ms":1800000001601,"frame":{"type":"turn_finished","turn_id":"t1","outcome":"barged","next_action":"listen","playback_pending":false}}
{"event":"diagnostic","unix_ms":1800000001700,"frame":{"type":"capture_finished","capture_id":"c2","outcome":"request"}}
{"event":"diagnostic","unix_ms":1800000001701,"frame":{"type":"turn_started","turn_id":"t2","capture_id":"c2","source":"speech"}}
{"event":"server","unix_ms":1800000001800,"frame":{"type":"speaking","turn_id":"t2"}}
{"event":"audio","unix_ms":1800000001800,"direction":"output","received_unix_ms":1800000001800,"offset_samples":2400,"samples":2400,"turn_id":"t2"}
{"event":"diagnostic","unix_ms":1800000001900,"frame":{"type":"turn_finished","turn_id":"t2","outcome":"completed","next_action":"standby","playback_pending":true}}
{"event":"diagnostic","unix_ms":1800000001950,"frame":{"type":"playback_ended","turn_id":"t2","reason":"reported"}}
{"event":"recording_ended","unix_ms":1800000001951,"reason":"standby"}
```
