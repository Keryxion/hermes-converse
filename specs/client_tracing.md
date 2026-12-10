# Arya client tracing

Optional client tracing records decision arrival and device behavior alongside
[server tracing](server_tracing.md). It is off unless enabled; protocol behavior
is independent of tracing.

## What to record

Record a span or event for each wake claim sent and each turn, with these attributes.

| Record | Attributes |
|---|---|
| Connection | `device_name`, `session.id`, how long connecting took, and why it ended: the close code, or that it was lost |
| Wake claim | `device_name`, `session.id`, `claim_id`, `wake_word`, `wake.outcome` |
| Turn | `device_name`, `session.id`, `turn_id`, and the `claim_id` of the wake that started the exchange, if one did. An exchange runs from a granted or timed-out wake until the device next returns to standby. |
| Local detection | Include `arya.wake.model.sha256` and `arya.wake.confidence` from the [wake request](client.md#wake-request-and-decision-frames) on its wake record when available. Omit both on simulated wakes. |
| Playback | `turn_id`, when the first reply audio played, when the last did, and when the state left `speaking` |

For a client that displays assistant reply status, record status changes so a
false `Interrupted` label can be compared with playback for the same `turn_id`:

| Event | Attributes |
|---|---|
| `reply.status_requested` | `turn_id`, `status` (`replying`, `complete`, `interrupted`, or `error`), `reason` (the frame or local action that requested it), `playback.active` (whether speaker audio was still queued or playing), and `playback.drained` (whether playback for this turn finished) |
| `reply.status_displayed` | `turn_id`, `requested` status, and `displayed` status after the transcript model applies it (`none` if no reply row exists) |

Record requested status at the frame/action boundary and displayed status after
updating the conversation, including when a prior interrupted label persists.
Use bounded status/reason values. Drain records queue completion, not hearing.

Set client.kind to macos, ios, echo, or esp32 on the resource. session.id is
ready.session_id; combine it with claim_id to correlate server election records.
A timeout does not prove server receipt. Match turns by turn_id and attach to
frame traceparent when supplied. Preserve the claim through follow-ups/barge-in.

## The outcome of a claim

Record exactly one `wake.outcome` for every claim sent. The record runs from
sending the claim to its outcome, so its duration is how long resolution took.

| `wake.outcome` | Meaning |
|---|---|
| `granted` | A matching `wake_grant` arrived before the deadline. |
| `denied` | A matching `wake_deny` arrived before the deadline. |
| `timeout` | No matching decision within 1000 ms. The client proceeded with the buffered activation, then live audio. |
| `abandoned` | The client gave up first. `wake.reason` says why: `disconnected`, `cancelled`, `buffer_overflow`, or `bad_wake`. |

A decision that arrives late, or for another claim, does not change the
outcome.

## Export

- Off unless enabled. Use each platform's existing OTLP setting and collector
  destination.
- Asynchronous and bounded. When a queue is full, drop telemetry.
- Tracing never delays audio or extends the 1000 ms deadline, whether the
  collector is up or down.
- Never export audio, transcripts, reply text, credentials, or hardware
  identifiers.
