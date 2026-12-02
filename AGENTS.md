# Repository guidance

## Keep it simple

- Implement only what the user requested. A possible future feature is not a requirement.
- Do not invent extension negotiation, capability frameworks, modes, credentials,
  identifiers, endpoints, or migration protocols to support a simple change.
- Prefer ordinary JSON fields and existing authentication over new abstractions.
- When asked to remove something, delete it and its scaffolding. Do not replace
  it with an "out of scope," "unsupported," or "maybe later" paragraph.
- Keep spec additions small. Do not turn a roughly 50-line request into a framework.
- Inspect Hermes's existing APIs and behavior before duplicating its functionality.

## Code

- Always use async I/O. A coroutine awaits a queue, event, socket or timer; it
  never blocks the event loop and never parks a thread-pool thread waiting for
  one (`run_in_executor`/`to_thread` around `queue.get()` or `Event.wait()`).
  The default pool is small (a 2-CPU host has 6 threads) and shared by every
  connection. `to_thread` is only for short blocking calls such as a database read.

## Default voice guidance

- After changing `defaults/CONVERSE.md`, add its hash and keep the earlier lines:
  `sha256sum defaults/CONVERSE.md | cut -d' ' -f1 >> defaults/CONVERSE.md.sha256`.
  Hosts whose `CONVERSE.md` matches a listed hash are moved to the new default; a missing line
  leaves them on the old one. `.crow/converse-default.yaml` checks this on every pull request.

## Database storage

- Keep new columns to a minimum. Prefer JSON stored in a settings or attributes
  column for optional, evolving data, so adding a setting does not require a
  schema migration on every release. Reuse an existing JSON column when available.
- Add dedicated columns when needed for queries, indexes, relationships, or
  database constraints. Keep JSON readers tolerant of missing and unknown keys,
  and preserve unknown keys when updating settings so older releases can coexist.
- Name columns explicitly in SQL inserts; do not depend on the table's column
  count or order.

## Specifications

- Keep `specs/**/*.md` within 2,500 total lines, excluding fenced Mermaid blocks;
  run `python3 scripts/check_specs.py`. Keep readable wrapping and examples.
- Give each rule one home and link to it. Edit existing rules instead of adding
  asides; put rationale, history, and repeated test checklists in the PR.
- Tie new requirements and exceptions to a user need or demonstrated failure.
  Trace uncertain requirements through history; code or agent authorship alone
  does not establish intent. Explain requirement removals in the PR.
- Use Mermaid for transitions and tables for conditional rules. Do not hide prose
  in diagrams or move it elsewhere to evade the budget. Explain any requested
  budget increase and why consolidation cannot accommodate the feature.
- The client spec is written from the client's point of view: what JSON to send,
  what JSON comes back, and observable behavior. Show concrete JSON examples.
- Put server storage, Hermes integration, persistence, and recovery details in
  `specs/server.md`, not the client contract.
- State intended behavior directly. Do not qualify it with "currently" or recount
  old implementations and abandoned designs.
- A merged spec is simple, accurate, and not proposed. A proposal lives in a pull
  request until it is decided; do not write "proposed" sections into a spec.
- A spec-only request authorizes documentation changes, not implementation or deployment.
- Keep related PRs consistent, but do not add unrelated features while editing them.
- Do not add new metaphors or names for an existing thing. Keep the spec's word:
  an alarm or a timer is a countdown, in prose and in frame names.

## Shared with other repos

These files have copies or dependents in other Keryxion repositories; a change here also belongs there.

- `specs/client.md`: arya-test asserts it, and arya-echo, arya-esp32, arya-ios and arya-macos implement it; a contract change that stops here fails the live suite on the old contract and leaves the clients on the old protocol.
- `specs/admin.md`: arya-homeassistant implements it; a change to a frame there is a change to the Home Assistant integration.
- `specs/tones.md`, `specs/animations.md` and `specs/client_tracing.md` are implemented by the Arya clients: a change here is client work too.
- `.github/workflows/alpha.yml` and `.crow/alpha.yaml` are the same deploy pipeline as Keryxion/cadence's: a deploy fix here is needed there.
- `.github/workflows/code-owner-approval.yml`, `code-owner-review.yml` and `.github/CODEOWNERS` are the setup in DTTerastar/code-owner-approval's README: the gate changes there and this copy follows it. Only public repos run it, because GitHub cannot enforce a required check on a private one.
- `.github/workflows/auto-assign.yml` is copied in arya-echo, arya-esp32, arya-ios, arya-macos, hermes-converse, keryxion.dev and Keryxion/.github: every repo assigns pull requests the same way, so a fix here goes to all of them.
