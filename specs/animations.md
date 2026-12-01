# Arya state animations

Every Arya client shows the same voice states with the same meaning, so a
person who knows one device can read any other. Devices differ in what they
can draw: a menu-bar mark, a phone screen, an LED ring, a single LED. Each
device renders a state in the way that suits its hardware.

Consistent on every device:

- The state being shown and what it means.
- The state's color.
- The character of its motion: steady, breathing, pulsing, or travelling.
- Its prominence: a small mark or the full indication (see below).
- Mute and faults are always visible.

Free to differ per device:

- Geometry, size, and the exact shape of the animation.
- Exact timing. The durations below are the defaults; a device adapts them to
  its frame rate and LED count while keeping the motion recognizable.
- Extra channels such as text, icons, level meters, a face, or haptics.

Square status displays use the shared indicator below. A device with both a
status display and LEDs uses both: the display is readable close up, and the
LEDs convey the same state and audio activity across the room.

## States

A device shows one state at a time.

| State | Meaning | Color | Prominence | Animation |
|---|---|---|---|---|
| `booting` | Starting up | Neutral | Full | One 400 ms fade-in |
| `unconfigured` | Connection or settings required | Blue | Full | Travelling chase, 1.38 s per lap, until configured |
| `connecting` | Opening the connection or awaiting `ready` | Blue | Full | Smooth 1.6 s breath |
| `reconnecting` | Connection lost; retrying | Orange | Full | Two 180 ms pulses 180 ms apart, then a 1.46 s rest |
| `idle` | No active session and no wake detector | Neutral | Small | Gently breathing or twinkling |
| `standby` | Connected; waiting for the wake word or manual Talk | Neutral | Small | Gently breathing or twinkling |
| `arbitrating` | Wake word heard; waiting for a matching decision | Orange | Small | Smooth 1 s breath between 35% and 100% brightness |
| `wake_denied` | Matching `wake_deny` received before the deadline | Red | Small | Steady for 1.5 s, then standby |
| `listening` | Wake granted or timed out, manual Talk, follow-up listening, or waiting for an approval answer | Green | Full | Steady, with a meter driven by the microphone level where the device can show one |
| `thinking` | The agent turn has started | Orange | Full | Clockwise circular chase, 1.2 s per lap, on a ring or square display; a breath on a single LED |
| `speaking` | Reply playing, including its local tail | Speaking blue | Full | Prominent within the indicator, driven by the reply audio level where the device can show it |
| `error` | Connection, authentication, capture, or playback failure | Fault red | Full | Persistent pulse, with error text or a warning symbol where available |
| `ended` | Session explicitly ended | Neutral | Full | 600 ms fade to idle |

### Prominence

Every state is shown at one of two sizes, and the size is part of its meaning.

- **Small:** a mark that occupies a small part of the indicator. It says the
  device is present or has noticed something, and that nothing is being asked
  of the person. The states before a turn belongs to this device are small:
  `idle`, `standby`, `arbitrating`, and `wake_denied`.
- **Full:** the whole indicator. It says this device has the turn or needs
  attention: `listening`, `thinking`, `speaking`, setup, connection, and faults.

So a wake reads by size as well as color. The small mark turns orange while the
decision is pending. It then grows to the full green of `listening` if this
device answers, or turns red for 1.5 s and stays small if another device
answered.

A small mark keeps its state's color and motion. It is drawn in the same place
in every small state, so the change of color is seen without the mark moving.
Each device chooses what "small" is on its hardware; see
[Device adaptations](#device-adaptations). A device that cannot vary size, such
as a single LED, shows a small state at lower brightness than a full one.

An orange travelling animation always means thinking. Faults pulse and never
rotate: rotation means work is in progress. Idle and
standby motion stays small and slow so it does not look like an input meter.
A level meter always shows real audio: reply output while speaking, otherwise
microphone input whenever capture is running and unmuted, including wake-word
standby and thinking. Meter activity does not change the voice state or imply
that audio is being sent to the server. When capture is stopped or unavailable,
there is no microphone activity to show.

### Wake decision text

A device that can show text shows the server's `message` from the wake
decision ([client.md](client.md)), exactly as sent:

- With `wake_denied`, for as long as that state shows. The message is normally
  the name of the device that is answering, such as "Family". Do not show a
  word like "Denied": the person did nothing wrong, another device is
  answering. When the `wake_deny` has no `message`, show "Elsewhere".
- With `listening`, for its first 1.5 s, when the `wake_grant` has a `message`.
  Show no extra text when it has none.

The text changes nothing else. Each state keeps its color, size, and timing,
and the text clears when its time is up or the state changes, whichever is
first.

### Colors

| Token | sRGB |
|---|---|
| Neutral | `#FFFFFF` on dark surfaces, `#111111` on light surfaces |
| Orange | `#FF9500` |
| Green | `#34C759` |
| Speaking blue | `#32ADFF` |
| Blue | `#3478F6` |
| Fault red | `#FF3B30` |
| Violet | `#AF52DE` |

LED devices apply their own brightness and gamma calibration to reach these
colors. Brightness, night mode, and ambient-light adjustment dim the output
without changing the color's meaning.

## Transitions

```mermaid
stateDiagram-v2
    [*] --> booting
    booting --> connecting
    connecting --> standby: ready / wake mode
    standby --> arbitrating: local wake claim
    arbitrating --> listening: timely matching wake_grant / timeout
    arbitrating --> wake_denied: timely matching wake_deny
    arbitrating --> standby: abandon
    wake_denied --> standby: 1.5 s, if no newer event
    standby --> listening: manual Talk
    listening --> thinking: state thinking
    listening --> standby: quiet / no request
    thinking --> speaking: state speaking
    speaking --> listening: drained, hands-free, no next_action
    speaking --> standby: drained + next_action standby
    speaking --> standby: drained, PTT released, no next_action
    speaking --> listening: drained, state listening
    thinking --> listening: interrupted by speech, audio discarded
    speaking --> listening: interrupted by speech, audio discarded
    thinking --> standby: cancelled, in standby
    speaking --> standby: cancelled, in standby
    standby --> speaking: outbound reply
    connecting --> error: terminal failure
    listening --> reconnecting: transport lost
    thinking --> reconnecting: transport lost
    speaking --> reconnecting: transport lost
    reconnecting --> connecting: retry
```

The frames named here are defined in [client.md](client.md).

- A wake timeout is not a denial: enter listening without showing red, unless
  the activation was abandoned under the safety rules in [client.md](client.md).
  Late decisions do not change the state or replay a cue.
- `ready` alone does not grant a wake. Manual Talk enters listening without
  arbitration. An outbound reply enters speaking directly from standby.
- Listening that manual Talk or the action button opened waits four times the
  quiet threshold for the person's first request, so they have time to compose
  their thoughts; after that, `quiet` returns to standby as usual.
- Stay in speaking until local playback has drained, even after `turn_done`.
  Apply `next_action` after the drain; do not show green while reply audio is
  still queued.
- During a turn, show the state the server sends in its `state` frame. One that
  arrives while reply audio is still playing applies once that audio has
  drained. So an approval shows speaking while its question plays, listening
  while the server waits for the answer, and thinking once it is answered.
- Stay in listening after the user stops speaking, until a `state` of
  `thinking` arrives. No frame marks the end of speech.
- A `thinking` frame keeps thinking alive. It never changes the state.
- `interrupted` discards queued audio. The state that follows is in the client
  spec ("Handling `turn_done.next_action`"): speech that interrupted leads to
  listening; the device's own `cancel` leaves it as it was. It is not an error.
- A new voice state replaces the old one immediately and cancels timers owned
  by that state, including the 1.5 s denial timer. Volume has its own deadline.
- Animation only reflects state. It never delays audio, grants a wake, or
  decides that speech is an interruption.

## Animation priorities

When several indications are active, show the highest-priority one on each
area they share. In the main animation area, the order is **fault, volume,
voice state, ambient effect**. Keep a separate area for microphone mute where
the hardware allows it. A single LED uses the mute and fault rules below.

Each indication keeps its own lifetime. A volume adjustment starts or renews
its timer, a voice transition updates the current voice state, and unmuting
clears the mute marker. Whenever one changes or expires, select again from
the indications still active.

- **Muted:** steady red, softer than fault red, with a microphone-off label
  where text is available. Never show green listening while muted, and stop the
  input meter. Reply playback may continue, with the mute indication kept
  visible. A single LED shows the mute red.
- **Unmuted:** remove the red once the microphone is available and show the
  current state.
- **Error while muted:** keep the mute indication and show the error with text,
  a symbol, or the fault pulse.
- **Do Not Disturb:** violet badge, or a 1.76 s violet pulse on entry. This is
  not microphone mute.
- **Volume:** neutral proportional bar for 1.5 s. Assistant volume, where it is
  a separate control, uses a speaking-blue bar.

**Volume temporarily replaces the voice animation.** From each volume adjustment,
show the latest level for 1.5 s, even if the level is unchanged. Apply voice
state changes underneath. For example, if listening becomes thinking during
an adjustment, keep showing volume on both the Pyramid display and its side
LEDs. When the deadline expires, show thinking, or speaking if a reply has
since started. The same rule applies if the user adjusts volume during thinking.

**Mute stays visible alongside compatible indications.** Reserve a red badge
on a display or a steady red segment on a ring or strip. Use the remaining
area for the orange thinking chase, blue speaking animation, or volume level
as applicable. While muted and listening, show the microphone-off indication
and stop the input meter. A fault takes the main area immediately, even during
a volume adjustment; keep the mute marker visible.

On a single LED, mute takes the pixel; pulse fault red for a fault while muted.
When volume has priority on that LED, show neutral brightness proportional
to the level.

## Other indications

A device shows these only if it has the feature.

| Indication | Color | Animation |
|---|---|---|
| Identify | Rainbow | 2 s color cycle |
| Bluetooth pairing | Blue | Chase, about 1 s per lap |
| Outgoing call | Green | 900 ms orbit |
| Incoming call | Green | 1.3 s pulse |
| Active call | Green | 2.4 s travelling wave |
| Call ended | Green | 1.5 s fade, then the current state |
| Countdown ringing | Device's alert style | Persistent until stopped; distinct from listening |
| Factory reset confirmation | Orange | 830 ms pulse |
| Sign-in pending | Blue | 1.8 s breath |

Ambient light effects, face blinks and glances, and user themes never cover a
voice state, mute, or a fault. A theme may change geometry and style; it keeps
the state colors and meanings.

## Square status indicator

Use the same design on every square status display, including the top-left
conversation indicator and the Atom S3R display on top of the pyramid. In a
conversation, keep the compact indicator pinned and visible as the transcript
scrolls. It carries the complete state, audio activity, and mute indication;
the user never needs to scroll back to a larger animation to read them.

The center is a small orb containing rounded vertical bars, tallest toward the
middle, with a soft glow and surrounding rings. The bars take the current
state color and visibly change height with the real audio level. Keep the
background's state color; audio activity is shown by the bars.

While speaking, drive the bars from reply audio actually playing, including
the local playback tail, rather than from packets arriving or being queued.
Otherwise, drive them from the unmuted microphone whenever capture is running.
During thinking, microphone activity moves the bars while the thinking chase
continues around them. While speaking, show reply audio exclusively, including
silence between words. Muting stops microphone-driven movement immediately;
reply audio may still move the bars.

In silence, retain a small, stationary bar pattern. A subtle, slow breath of
the orb or glow shows that the indicator is alive, distinct from audio-driven
bar movement. Keep this breath subordinate to the state's motion: it must not
turn steady mute or denial into a pulse, or obscure reconnecting or fault
pulses. Silence never produces simulated audio activity.

Travelling states use multiple separated arcs chasing clockwise around a
circular path surrounding the center, even though the display is square.
Thinking uses orange arcs and a 1.2 s lap. Setup, pairing, and call indications
that travel use the same circular chase geometry with their specified colors
and periods. Keep the center readable throughout the chase. Breathing states
still breathe; faults pulse and never chase.

Mute is a separate, continuously visible microphone-off badge or symbol using
mute red. It coexists with the state animation, reply meter, and any fault
indication. The mute rules above still apply: muted listening never shows green.

### Hero presentation

Before a conversation starts, a larger version of the same orb, bars, and rings
may accompany a clear invitation to configure the server, connect, or talk,
as appropriate to the state. It uses the same colors, audio source, chase,
and mute rules as the compact indicator. It may scroll away with the
conversation; the compact indicator remains visible.

## Device adaptations

The narrow menu-area mark uses its own geometry, with the same state meanings,
colors, audio-source rules, and mute visibility as the square indicator.

| Device | Rendering |
|---|---|
| macOS menu mark | The `)` arc stays visible in every state. The dot takes the state color and animation: a small state colors the dot alone, and a full state such as thinking, or mute, also colors and animates the arc. The level meter sits beside the dot. The mark stays legible on light and dark menu bars. |
| Square status display | The shared compact indicator above, with a state and microphone-status label where space permits. A small state colors the center orb alone; a full state also takes the rings, glow, and background. |
| LED ring (Voice PE, Echo) | A small state lights a short arc, about a quarter of the ring, at one fixed position; a full state uses the whole ring. Travelling states chase clockwise around the ring. Audio level modulates the extent or brightness of the indication while retaining its state color and motion. Where the device knows the talker's direction, listening points toward the talker. |
| Pyramid top display and side LEDs | The Atom S3R top display shows the shared square indicator. All four side LED groups show the same state and audio activity at the same time as the display, using level-driven extent or brightness within each group. A small state lights a small part of each group. Adapt travelling motion to the LED layout while preserving its direction and period. |
| Echo screen band | The ring unrolled into a band with the talker at the center, using the ring's colors and timing. |
| Echo face | Eyes and mouth express the state: attentive while listening, searching while thinking, mouth moving with the reply while speaking. The face uses the state color and agrees with the band. |
| Single LED (Echo Input, Muse Luxe, Spotpear) | Travelling states breathe or pulse instead. Color and brightness carry the state: a small state is dimmer than a full one. Connecting uses Blue with a smooth 1.6 s breath independent of microphone activity. Speaking uses Speaking blue, with brightness driven by reply audio level. |

When Reduce Motion is enabled, remove chasing, decorative breathing, and
pulsing. Show a static state color with text, an icon, or a shape; keep mute
and faults visible. Retain a level indication that updates with real audio,
without decorative motion or animated transitions between levels.

Animations run from a monotonic clock so their periods do not depend on frame
rate. Rendering never blocks audio capture, network audio, or playback.

The tones that accompany these states are in [tones.md](tones.md).
