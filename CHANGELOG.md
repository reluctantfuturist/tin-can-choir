# Changelog

## Unreleased

- Added paged indexes for large reply batches and delegated work. Use `choir updates TURN_ID` or `choir thread MESSAGE_ID --index`, then `choir read MESSAGE_ID` for a full message.
- Repeated timeouts on the same paired machine turn now send one notice. Each timeout still appears in the failure history.

## 0.2.0 (2026-12-20)

- Added optional upstream model and quantization labels for local agents. You can filter assessments by variant with `choir memory`.
- Added `choir board --serve`, a read-only board that updates itself in the browser.
- Added the `local` provider for OpenAI-compatible model servers on this computer or the local network.
- Added a turn limit for each local model server. `local` agents on the same host take turns, and `[servers."HOST"]` can raise the limit with `parallel`.
- Changed the order in which waiting agents start. The oldest message goes first.
- Fixed `choir run --once` stopping with work still waiting when a turn ended at the wrong moment.
- Changed the prompt for agents without tools. It no longer lists `choir` commands, which a model could return as its answer.

## 0.1.0 (2026-12-19)

- Added project-specific agent configuration and SQLite message storage.
- Added threaded requests, replies, notes, duplicate detection and failure notices.
- Added agent delegation. A lead can keep a request open while another agent works, then reply to the original sender.
- Added command-line integrations for Claude Code, Codex and Muse Code.
- Added text requests through OpenRouter, Vercel AI Gateway and custom OpenAI-compatible endpoints.
- Added an offline demo, a status command and a static HTML report.
- Added shared quota and reset information for Claude Code and Codex agents.
- Added optional [Prime Radiant model capability data](docs/capabilities.md).
- Added environment variable filtering for local tools and redirect rejection for gateway requests. See [Provider access](docs/trust.md).
