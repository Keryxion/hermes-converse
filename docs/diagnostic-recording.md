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
Only the honored grant establishes activation ownership; later pending claims do not replace it.
The client's existing `state: standby` report ends a quiet exchange; quiet ticks only report
elapsed received silence. Turn-tagged standby applies only to its matching exchange; untagged
reports have no activation identity and end the exchange current when received. Standby keeps
the claim on committed and captured speech until its turn starts, keeping the original standby
deadline. A captured utterance also retains its activation identity, so starting an older turn
after another wake is granted cannot take ownership of the newer exchange. Later manual
speech stays unlinked. Server sign-off is bound to its requesting turn
so an older turn cannot end a newer wake or discard its queued speech.
Explicit sign-off still ends the exchange. A successful false-wake
report suppresses the spoken reply and requests standby, so the device goes quiet and stops
listening; see [the tool behavior](../specs/server.md#report_false_wake).

Say “please review this” to append a review marker. `request_review` asks “What should I look at?”
when no reason was given inline, stores the answer as the reason, and saves an empty reason if
there is no answer within 20 seconds. Review questions start their answer window only after
successful playback; active-turn asides and queued server questions both track delivery.
An expired, dropped, or failed question returns `busy` without a marker. If the question cannot
be queued, the tool returns
`busy` without waiting or writing an empty-reason marker; the answer hook and playback guard
are restored. A released or interrupted turn whose question cannot reach the device also
returns `busy`. A review request does not request standby or stop listening.

`turns.jsonl` is the append-only index of completed turns and report markers. Each turn line
includes its session, conversation and device, timestamps, transcript, reply text, recording name, capture/turn
IDs and microphone/reply file pointers. Pending summaries survive reconnects; `recordings` lists
all source sets for a split reply. Eligible-wake source mappings also survive recorder replacement;
false-wake markers name the pinned wake capture's recording. Review markers may name the
latest diagnostic capture from the review turn. Completion records the full normalized reply exactly once,
including buffered and detached text. A turn finishing while detached writes its summary after
the old recorder drains; no audio files are opened or captured while detached.
Markers identify the target capture and reporting turn.
A failed or partial append is rolled back under the index lock before retry. Once appended,
a size-check failure cannot reject the marker. At 16 MiB the index is compacted atomically to
its newest complete lines (about 8 MiB), always retaining the latest row when it fits the
16 MiB cap. Oversized rows are rejected before append; a short compaction write keeps the original log.
After a committed append leaves the index over cap, further appends require successful
compaction first, limiting growth during repeated failures to at most twice the cap.
The turn log has no age-based expiry: its transcript and reply copies can outlive seven days
even when no clips have been exported.
The source recordings still follow ordinary retention; review markers do not retain audio.

Run one gateway process per recording root. When upgrading, stop the old gateway before
starting its replacement: older compactors do not hold the leases used by temporary-file
cleanup. The alpha deployment uses `systemctl restart hermes-gateway` for this ordering.

False-wake reports immediately preserve the targeted wake's pre-roll and microphone capture,
plus only its assistant reply, in `negative-samples/<capture_id>/`. The report turn's audio is
excluded. Clips use the capture's consumed input sample range, including its pre-roll, rather
than endpoint receipt time, so a burst spanning captures cannot include the later report.
Sources without sample boundaries are not archived. A report targeting its own turn does not
create a negative sample. Each saved folder
contains `microphone.wav`, available `reply-<part>.wav` files and `report.json` with original turn
and marker details. A temporary folder is renamed only after all audio and metadata are complete.
These saved captures survive source-recording retention until explicitly deleted. Preservation
runs as a cooperative task: timelines stream in bounded read batches and audio is copied in
bounded chunks outside the process-wide recorder write lock. Other sessions continue recording;
reconnect settlement drains the source writer without waiting for sample preservation.
Each source WAV must match its recorded device/inode identity; a replaced WAV is refused.
Creation and each copy chunk respect the existing free-space reserve. Mute stops pending
preservation before publication; incomplete temporary folders are removed. Startup and hourly
maintenance also remove abandoned staging folders, skipping live builds by their file locks
and retaining published negative samples. Reporting tools return success only after the marker
is appended to `turns.jsonl`; a later source-timeline mirror or compaction failure cannot
undo that commit or prevent preservation from starting. A rejected primary append can be
retried and does not request standby. Successful false-wake silence and standby stay bound
to the original requesting turn and wake target. Commit bookkeeping survives caller cancellation;
a queued report is rejected if its target wake changes. If the requester is replaced during the wait, the
committed marker remains valid and the successor receives no effects. Temporary root-lock contention during staging creation
retries asynchronously for up to five seconds, checking mute and free space on every attempt.

Review requests remain marker-only. The debugger's **Export audio** selects about the preceding
five minutes of turns from the same conversation, including the request turn when present.
It includes reply portions within the window from every reconnect source set. Review exports are
ZIPs of per-turn WAV clips and `manifest.json`, published atomically in `to-review/` and retained
until explicitly deleted. Changing export windows does not change the original recordings or log.

Recording is off by default. Enable it with the consent of people whose audio and text may
be captured. Server mute closes and permanently disarms recording for the process; a restart
resets this. Remove either flag and restart to disable recording.

Files are local, owned by the service user (directory 0700, files 0600). Retain at most 1,000
sets, kept for wake-word training; opening a new set replaces the oldest inactive set. If all
sets are active, under 1 GiB of disk is free (nothing is evicted then), or the bounded writer
queue fills, recording stops accepting data. Files older than 7 days are removed on startup,
hourly and when opening a set, except while in use. This seven-day limit applies to the source
sets, including their transcripts. The separate turn log is size-bounded with no age expiry;
exported training/review clips remain until deleted. A source set is typically 1-3 MB, so a full
directory uses about 1-3 GB. With the service stopped, remove retained files manually. Audio is not uploaded.

Diagnostics also include each wake election's candidates, reported confidence/volume/time,
winner and deciding ranking input; per-block VAD probability, gain, energy threshold,
speech duration and rejection reason; capture endpoint and STT start, skip, error and completion.
These events exist even when no conversation turn is created. Microphone pre-roll bursts use a
bounded 2,048-item queue and the existing PCM byte budget. If either bound is exceeded, the
retained JSONL includes `recording_stopped` followed by `recording_ended`, both with the reason, and the server logs a warning.
