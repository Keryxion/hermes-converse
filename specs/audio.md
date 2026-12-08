# Arya audio

## What the device sends

Send captured mono audio at input_rate, as PCM16 or Opus according to
[the client transport](client.md#2-the-start-frame-send-first).

- Client AGC may adapt while idle. Hold gain constant from capture or turn start
  through processing, reply playback, pauses, drain, and the final echo, including
  after interruption. Exclude speaker output and its echo from AGC learning.
- Do not add fixed digital gain, compression, limiting, gating, or noise
  suppression that lowers speech.
- Echo cancellation, beamforming, level-preserving format conversion, and
  analog preamp settings are allowed.
- A wake engine needing a different level adjusts only its own copy.
- Opus keeps DTX off and sends every packet while streaming, including silence.

[Client streaming rules](client.md#microphone-streaming-and-barge-in) define
when audio is sent, buffered, and muted.

## What the server does with it

- Learn one gain per device from the quiet room floor while idle, raising quiet
  inputs by at most +40 dB and leaving normal floors unchanged. Persist by
  device_name across reconnects/restarts.
- Hold gain during capture, turns, and replies, preserving speech/echo ratios
  and levels within a word. Digital silence never teaches gain.
- STT receives a separate utterance copy high-passed at 100 Hz and raised by
  one gain toward -3 dBFS, never attenuated and raised at most +40 dB.
  Keep the raw capture unchanged.
- With denoise_model dtln, speech detection and STT get a DTLN-denoised copy of
  16 kHz audio heard while listening; an active turn is interrupted on audio
  without it. Restart DTLN with Silero.
- Traces report received levels beside session input.gain_db.
- Quiet uses received audio, including wake pre-roll: its wake word is speech
  and the silence after it counts.

Speech detection must tolerate device-level differences of 30 dB or more.
At original corpus level, -30 dB, and -40 dB, requests must retain equivalent
onset, endpoint, and transcript; quiet must not end spoken requests. Speech
over replies must interrupt at all three levels while reply echo alone does not.
