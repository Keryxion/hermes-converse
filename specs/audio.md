# Arya audio

## What the device sends

See [device audio](https://github.com/Keryxion/arya-specs/blob/main/audio.md#what-the-device-sends)
for capture, gain and transport requirements.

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
