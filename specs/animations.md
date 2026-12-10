# Arya state animations

Every client shares voice-state meanings, colors, motion, and prominence.
Geometry, exact timing, and extra text/icons/haptics may adapt to hardware.
Timing below gives defaults. Mute and faults remain visible.

## States

Show one voice state at a time. Microphone transport and turn transitions are
specified in [client.md](client.md#the-turns-state).

| State | Meaning | Color | Size | Motion |
|---|---|---|---|---|
| `booting` | Starting | Neutral | Full | 400 ms fade-in |
| `unconfigured` | Settings/connection required | Blue | Full | Chase, 1.38 s/lap |
| `connecting` | Opening socket/awaiting ready | Blue | Full | 1.6 s breath |
| `reconnecting` | Lost connection; retrying | Orange | Full | Two 180 ms pulses, 180 ms apart, then 1.46 s rest |
| `idle` | No session or wake detector | Neutral | Small | Gentle breath/twinkle |
| `standby` | Connected, awaiting wake/Talk | Neutral | Small | Gentle breath/twinkle |
| `arbitrating` | Awaiting matching wake decision | Orange | Small | 1 s breath, 35–100% brightness |
| `wake_denied` | Timely matching denial | Red | Small | Steady 1.5 s, then standby |
| `listening` | Activation open or approval answer awaited | Green | Full | Steady; microphone meter where available |
| `thinking` | Agent working | Orange | Full | Clockwise 1.2 s chase; breath on single LED |
| `speaking` | Reply playing, including local tail | Speaking blue | Full | Reply-level driven |
| `error` | Connection/auth/capture/playback failure | Fault red | Full | Persistent pulse; text/warning where available |
| `ended` | Session explicitly ended | Neutral | Full | 600 ms fade to idle |

### Prominence

Small states use one fixed part of the indicator. Full states occupy the whole
indicator. Single LEDs distinguish them by brightness. Preserve state color and
motion at either size; [device adaptations](#device-adaptations) define geometry.

Orange travel means thinking; faults pulse and never rotate. Idle/standby motion
stays small and slow. Real level meters show reply audio while speaking;
otherwise unmuted microphone capture, including standby/thinking. Stopped or
unavailable capture shows no microphone activity. Meter motion neither changes
voice state nor implies upstream transport.

### Wake decision text

Show the server's message exactly as sent, subject to display fit:

| Decision | Text and lifetime |
|---|---|
| Denial | Show message throughout wake_denied; absent message shows `Elsewhere`. |
| Grant | Show message for the first 1.5 s of listening; absent message shows nothing. |

Clear text at expiry or state change, whichever comes first. Preserve the
state's color/size/motion. Do not replace a denial message with blame such as
“Denied”; another device is answering.

### Colors

| Token | sRGB |
|---|---|
| Neutral | `#FFFFFF` on dark surfaces; `#111111` on light |
| Orange | `#FF9500` |
| Green | `#34C759` |
| Speaking blue | `#32ADFF` |
| Blue | `#3478F6` |
| Fault red | `#FF3B30` |

Calibrate LED brightness/gamma to these colors. Night mode and ambient dimming
retain color meanings.

## Transitions

Use the client's [voice/playback diagram](client.md#the-turns-state) and
[microphone diagram](client.md#handling-turn_donenext_action). Connection/setup
presentation follows its own lifecycle:

```mermaid
stateDiagram-v2
    [*] --> booting
    booting --> unconfigured: settings required
    booting --> connecting: settings available
    unconfigured --> connecting: configured
    connecting --> connected: ready
    connecting --> error: terminal failure
    state "Connected (voice/playback and microphone diagrams)" as connected
    connected --> reconnecting: transport lost / any connected state
    reconnecting --> connecting: retry
    error --> connecting: retry
    connected --> ended: session explicitly ended
    ended --> idle: fade complete
```

- A wake timeout enters listening without red, subject to the client's abandonment
  guards. Late decisions do not change state or replay cues. Ready grants no wake.
- Manual Talk enters listening directly; idle outbound speech can enter speaking.
- Stay speaking through local drain, deferring later server state until then.
  Approval questions therefore speak, then listen, then think after the answer.
- Stay listening after the person stops until server state changes. Repeated
  thinking frames carry liveness and never change the displayed state.
- Interrupted playback is discarded; apply the client's turn-ending rules.
- New states cancel old state timers, including denial; volume has its own timer.
- Rendering reflects state without delaying audio or making wake/barge-in decisions.

## Animation priorities

In shared main areas use **fault, volume, voice state, ambient effect**, in that
order. Keep a separate mute area where possible. Each indication retains its
own lifetime: state updates continue beneath overlays; expiry reveals the latest
active indication.

| Indication | Presentation |
|---|---|
| Mute | Steady red, softer than fault red; microphone-off label where possible. No green listening or input meter; reply playback may continue. |
| Unmute | Remove mute red when microphone becomes available; show current state. |
| Volume | Neutral proportional bar for 1.5 s after every adjustment, even unchanged. Separate assistant volume uses speaking blue. |
| Fault while muted | Fault text/symbol/pulse plus the mute indication. |
| Countdown ringing | Persistent device alert style alongside voice state, distinct from listening, until stopped. |

Mute uses a red display badge or steady ring/strip segment; remaining area can
show thinking, reply level, or volume. Fault replaces the main area immediately,
including during volume, retaining the mute marker.

On a single LED mute owns the pixel, with a fault pulse for faults. While volume
has priority, show neutral brightness proportional to volume. State changes
under volume are revealed when its 1.5 s timer ends. On Pyramid, both display
and side LEDs keep volume visible for that interval.

Ambient effects, faces, and themes never cover voice state, mute, or faults.
Themes can change geometry/style while retaining colors and meanings.

## Square status indicator

Use one shared design on square displays, including the conversation's top-left
indicator and Pyramid Atom S3R. Pin the compact conversation indicator while
transcripts scroll; it shows state, activity, and mute without scrolling back.

Use a central orb with rounded vertical bars tallest toward the middle, soft
glow, and surrounding rings. Bars and background retain state color; bar height
shows real level. Speaking uses audio actually playing, including its local
tail and silence between words, never packet arrival or queued audio. Otherwise
use unmuted microphone capture. Thinking keeps its chase around the microphone
meter. Mute stops microphone movement immediately, allowing reply metering.

In silence keep a small stationary bar pattern. A subtle slow orb/glow breath
may show life, subordinate to state motion; never simulate audio or turn steady
mute/denial into pulses or obscure reconnect/fault pulses.

Travelling states use separated clockwise arcs around the orb, even on square
screens. Thinking is orange at 1.2 s/lap. Other travelling states use their own
colors/periods. Keep the center readable; breathing stays breathing, faults pulse.
The microphone-off badge stays continuously visible alongside compatible motion.

### Hero presentation

Before conversation, an optional larger orb/bars/rings can accompany a configure,
connect, or talk invitation. Use the compact indicator's rules. The hero can
scroll away; the compact indicator stays visible.

## Device adaptations

| Device | Rendering |
|---|---|
| macOS menu mark | Keep the `)` arc visible. Small states color/animate the dot; full states and mute also affect the arc. Meter sits beside the dot. Legible on light/dark menu bars. |
| Square display | Shared compact indicator; state/microphone label where space allows. Small colors orb only; full also colors rings/glow/background. |
| LED ring | Small occupies a fixed short arc, about a quarter ring; full uses all. Chase clockwise; level modulates extent/brightness retaining state motion/color. Listening indicates talker direction when known. |
| Pyramid | Shared top display and all four side groups show matching state/activity. Small lights part of each group; level modulates extent/brightness. Adapt travel to layout, retaining direction/period. |
| Echo screen band | Unrolled ring with talker centered, using ring colors/timing. |
| Echo face | Attentive listening, searching thinking, mouth moving with reply; state color agrees with band. |
| Single LED (Echo Input, Muse Luxe, Spotpear) | Travel becomes breath/pulse; small is dimmer than full. Connecting keeps the state's Blue breath independent of microphone activity; speaking brightness follows reply audio. |

Reduce Motion removes chase, decorative breath/pulse, and animated level
transitions. Keep static state color with text/icon/shape, visible mute/faults,
and real audio level updates. Use a monotonic clock for animation timing;
rendering never blocks capture, network audio, or playback.

Accompanying sounds are defined in [tones.md](tones.md).
