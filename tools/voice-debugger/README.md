# Voice debugger

Inspect active-conversation recordings produced by hermes-converse. The format is
specified in [specs/recordings.md](../../specs/recordings.md), including sample extraction
and JSONL examples. Idle connections create no entries. Follow-ups and barge-in share
one recording; each card shows its completion reason or Active.

The sidebar groups recordings by day and device. Select one to inspect transcripts,
turn outcomes, wake arbitration, capture/STT diagnostics, microphone and reply waveforms,
spectrograms, levels, and clipping. Expand microphone audio during a reply to inspect echo,
or choose a wall-clock window. Reply clips select their turn's chunks by ID. Audio gaps
remain gaps in timestamps rather than inserted PCM silence. Each clip is limited to 120 seconds.
Missing WAVs mean no captured audio for that direction. Expand JSONL for original events.

Selecting an entry produces a shareable `/voice-debugger/recordings/input-<id>` link.
Viewing and deleting recordings require the existing Hermes WebUI session. Authentication
fails closed if WebUI authentication is disabled or unavailable. Same-origin cookies are
validated with WebUI on every API request; no separate accounts or passwords are stored.
Delete buttons move sets into the recording directory's private `deleted/` directory.
An active recorder starts a fresh set after deletion, without copying deleted audio.

## Run and deploy

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python server.py
```

The service listens on loopback port 8793. Configure `WEBUI_URL` (default
`http://127.0.0.1:8787`), `WEBUI_PATH` (default `/ui`), and optionally `PORT`.
Recordings default to `$HERMES_HOME/logs/converse-recordings`, with `HERMES_HOME`
defaulting to `~/.hermes`; `RECORDINGS_DIR` overrides the directory.

Copy this directory's sources to `~/voice-debugger` on the host, retaining its virtualenv.
Install `deploy/voice-debugger.service` as a user service and configure the reverse proxy
using `deploy/traefik.yml`. Serve WebUI and debugger on the same origin, stripping the
`/voice-debugger` prefix. Restart `voice-debugger` after updates. Enable the writer's
`HERMES_VOICE_DEBUG=1` and `HERMES_CONVERSE_SERVER_RECORDING=1` flags separately.
Writer and reader must be updated together; delete old recordings during this format change.

## Verify

From this directory:

```sh
python -m unittest discover -s tests -v
node --check static/app.js
```

For tests on a standalone deployment, set `RECORDINGS_SPEC` to the deployed
hermes-converse `specs/recordings.md`. For a synthetic browser preview, run
`python tests/demo.py` and open `http://127.0.0.1:18793`. This test-only preview
uses generated tones and a local authentication stub, never production credentials.
