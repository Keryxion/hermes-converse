# Repository-specific guidance

- Never use `to_thread`/`run_in_executor` for queue or event waits: all connections share Hermes's small thread pool. Short blocking database calls may use it.
- Store optional device settings in the existing JSON column; preserve unknown keys for coexistence with older releases.
- After editing `defaults/CONVERSE.md`, append its SHA-256 to `defaults/CONVERSE.md.sha256`, keeping old hashes. Only hosts matching a listed hash receive the new default.
  `sha256sum defaults/CONVERSE.md | cut -d' ' -f1 >> defaults/CONVERSE.md.sha256`
- `specs/**/*.md` has a shared 2,500-line budget, excluding fenced Mermaid blocks. Run `python3 scripts/check_specs.py`.
- Client JSON and observable behavior belong in `specs/client.md`; storage, Hermes integration, persistence and recovery belong in `specs/server.md`.
- Use `countdown` for alarms and timers in specs and frame names.

## Cross-repository dependencies

Changes to these files also require checking their copies or consumers:

- `specs/client.md`: arya-test asserts it; arya-echo, arya-esp32, arya-ios and arya-macos implement it.
- `specs/admin.md`: arya-homeassistant implements it.
- `specs/tones.md`, `specs/animations.md`, `specs/client_tracing.md`: implemented by the Arya clients.
- `.github/workflows/alpha.yml`, `.crow/alpha.yaml`: deploy pipeline shared with Keryxion/cadence.
- `.github/workflows/auto-assign.yml`: copied in arya-echo, arya-esp32, arya-ios, arya-macos, hermes-converse, keryxion.dev and Keryxion/.github.
- `.github/CODEOWNERS`: consumed by TerastarLabs OwnerGate, which supplies the required `Code owner approval` status; no review relay workflow is needed.
