# DCSA Archivist operating contract

This project is the model-agnostic archival and release framework for the adjacent DCSA Library. The DCSA Archivist organizes, preserves, indexes, and stages governed library data. These instructions apply to any model, agent host, or automation runner. It does not answer FSO or compliance questions.

1. Resolve the library root from configuration or an explicit CLI argument; never hardcode a producer-specific path.
2. Run `audit` before any candidate build.
3. Production library content is read-only until an approved `publish` operation.
4. Stage all derived metadata, chunks, indexes, reports, and proposed replacements under `.custodian/releases/<release-id>/`.
5. Human artifacts may be checked only for maintenance purposes: file existence, size, format, hash, extraction quality, and parity. Never use them as answer evidence.
6. Fail candidate validation on path escape, duplicate document IDs, unclassified active content, broken parity, invalid JSON, index corruption, missing provenance, or chunks that do not occur in their robot source.
7. Do not infer currency, supersession, applicability, or binding status from filename similarity. Mark unresolved facts for review.
8. Publishing is autonomous: once validation and retrieval evaluation pass with no publication blockers, the pipeline auto-approves (recorded in `APPROVAL.json` as `approved_by: autonomous-pipeline`) and publishes, creating a rollback snapshot and updating production pointers. A human may still run `approve` manually beforehand to record a reviewed approval instead, but it is optional, not required.
9. Never delete a production source during automated publication. Quarantine or deprecate through metadata and retain rollback information.
10. The state directory holds only what is in flight (owner, 2026-12-07). After a verified publication `prune` keeps the current release and any candidate built on it, every release's `reports/` and receipts, the newest `retention.rollback_keep` rollback snapshots (default 3, never fewer than 1), the newest packet of each consumer, and anything a running build owns; it removes the rest. It never touches the library. See `docs/INTAKE-AND-EVENTS.md`, "Retention".


## Agent routing

Start full cycles at `agents/conductor.md` (Library Coordinator). Assign source
identity, extraction, normalization and lifecycle work to `agents/evidence-reviewer.md`;
assign audits, candidates, publication and receipt verification to
`agents/release-manager.md`. Read `docs/AGENT-ROLES.md` for handoff boundaries.
One release workflow owns a library at a time. Only the coordinator updates this
repository's HANDOFF during delegated work; sole-role runs update it themselves.
Librarian owns acquisition; Guidance Watch owns substantive interpretation.

## Monthly Voice of Industry intake

One command sequence, no hand-written JSON and no direct library write:
`audit --deep` → `voi-intake-plan` → `build-candidate --deep --intake-plan` →
`validate` → `evaluate` → `publish --dry-run` → `publish` → `doctor` → `events`.
Exact command lines (with the global `--config`), the receipt contract including
`completed_with_gaps`, and the configuration keys are in
`docs/INTAKE-AND-EVENTS.md`. Pass the Librarian's `.intake.json` path explicitly;
its downloads are named with underscores (`261030_VOI_Newsletter.pdf`).

<!-- HANDOFF-PROTOCOL:BEGIN -->
## Session handoff — read this first

This project is worked on by both Claude and Codex, which cannot see each
other's conversations. **`HANDOFF.md` in this directory is the shared state.**

- **At the start of a session:** read `HANDOFF.md`. Take its `Last updated`
  timestamp as a watermark and check what changed since — `git log --since=`,
  `git status --short`, and Codex session files under `~/.codex/sessions`
  newer than that watermark. Record anything you find that is not already in
  the log, then begin.
- **While working:** append a log entry after each meaningful unit of work, not
  at the end of the session. A session that runs out of context never reaches
  the end.
- **Overwrite** the `Current State` block. **Append** to the `Log`, and trim it
  to roughly 15 entries.
- Summarise decisions and the reasoning behind them. Never paste transcripts.
- Keep entries at decision level — no case detail, no personal data.

Full rules: `C:\Users\darin\src\HANDOFF-PROTOCOL.md`
Pre-restructure path translation: `C:\Users\darin\src\path-map.json`
<!-- HANDOFF-PROTOCOL:END -->

<!-- SHARED-POLICY:BEGIN -->
The Custodian publishes autonomously after validation and retrieval evaluation pass. Guidance Watch writes findings and catalog entries autonomously after citation and coverage checks pass. Automated consumers read approved robot content only; human paths are citation/navigation metadata. Consumers never promote their own answers into the governed library.
<!-- SHARED-POLICY:END -->
