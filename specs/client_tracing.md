# Arya client tracing

All iOS, macOS, ESP32 and Echo clients record and export diagnostics as standard
behavior without client-side collector configuration. Voice behavior is independent
of tracing; see [server tracing](server_tracing.md).

## Records

A record is a timestamped span or event. Include `device_name`, `session.id`
(the `ready.session_id` once available), `turn_id` and `claim_id` when known.
Set resource `client.kind` to `ios`, `macos`, `esp32` or `echo`. Match turns by
`turn_id` and attach to frame `traceparent` when supplied. Preserve the claim
through follow-ups and barge-in. A timeout does not prove server receipt.

| Record | Attributes |
|---|---|
| Connection | Connecting duration and close code or loss reason |
| Wake claim | `wake_word`, `wake.outcome`, duration, and `wake.reason` if abandoned |
| Turn | One record per `turn_id`, with initiating `claim_id` if any; an exchange runs from granted or timed-out wake or manual Talk to standby |
| Playback | `turn_id`, first and last reply audio playback, and when state left `speaking` |
| `quiet.received` | Received `quiet_seconds`, configured stop threshold (0 means off), listening phase, completed-turn eligibility, and stop or ignore decision with bounded reason |
| `state.changed` | Previous and new client state, bounded cause, and listening/activation intent |
| `reply.status_requested` | `turn_id`, `status` (`replying`, `complete`, `interrupted`, or `error`), bounded `reason`, `playback.active` and `playback.drained` |
| `reply.status_displayed` | `turn_id`, `requested` and `displayed` status after the transcript model applies it (`none` if no row exists) |

Record each quiet frame at its decision boundary, including ignored frames, and
state changes where applied. A state record is not proof of a rendered frame.
Record requested status at the frame/action boundary and displayed status after
the model update, including retained interrupted labels. Drain records queue
completion, not hearing. Do not infer silence from wall time.

## Claim outcome

Record exactly one outcome per claim sent, from send to resolution:

| `wake.outcome` | Meaning |
|---|---|
| `granted` | Matching grant before the deadline |
| `denied` | Matching denial before the deadline |
| `timeout` | No matching decision within 1000 ms and no abandonment guard applies; proceed with buffered activation and live audio |
| `abandoned` | Gave up, including when an abandonment guard applies at the deadline; `wake.reason` is `disconnected`, `cancelled`, `buffer_overflow`, or `bad_wake` |

Late or mismatched decisions do not change the outcome.

## Export and privacy

The connected Converse server supplies its collector destination through the
existing authenticated connection. Clients use authenticated TLS to that collector;
credentials never appear in URLs, traces or diagnostic reports. If discovery or
export fails, keep only bounded local diagnostics and retry without blocking voice;
never fall back to an unauthenticated or unrelated collector. Export is asynchronous
and bounded; drop telemetry when the queue is full. Tracing never delays audio or
wake decisions. Never export audio, transcripts, reply text, credentials or hardware
identifiers. Device labels, session and turn IDs, timing and state are sensitive
metadata; limit collector access and retention to operational diagnostics.

## Export diagnostics

Expose bounded local export health in client diagnostics, starting with iOS. Report attempt, success and failure counts and last full success time, scoped to the current process and reset on restart (not persisted); identify this scope. An attempt is each sent export request, including retries, not discovery failures or queued or dropped records. In-flight requests have no outcome yet. Count one outcome per completed attempt: success only for full batch acceptance; transport errors, rejection and partial acceptance are failures. Classify partial acceptance as `partial_acceptance`, never full success. Show no last success when none is known. Report export state as `enabled`, `disabled` or `unknown`; unavailable counts and destination are `unknown`, not zero or success.
Show a known destination only as scheme, host and port; strip userinfo, path, query and fragment. Never include credentials, headers, raw URLs, response bodies, exception text, trace contents, audio or transcripts. Report the most recent failure only as `dns`, `connection`, `timeout`, `tls`, `authentication`, `http_rejection`, `partial_acceptance` or `other`; say when none is known. Diagnostics must not block voice or recursively generate export attempts.
