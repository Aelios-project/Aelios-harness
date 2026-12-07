# Changelog

All notable changes to Freehand are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- README translations in Japanese, Korean, French and Spanish, next to the existing Simplified Chinese one. The English
  README remains the reference.
- Aelios Harness derives from FreeHand under AGPL-3.0-only, with the full license in `LICENSE-AGPL.md` and the
  original MIT license preserved in `LICENSE`.
- Harness sessions now keep commands that pass their wait timeout alive as background jobs. The `job` tool lists
  them, reads incremental output with a byte cursor, and stops their process groups. State and logs live under
  `$FREEHAND_HOME/jobs`.
- Harness sessions can open local images or stored media keys with `read_image`. Images are sniffed by magic bytes,
  resized before sending when needed, summarized by the model in hidden `<pic-summary>` blocks, and folded to stable
  text placeholders after the turn so later requests do not carry base64 payloads.
- Claude-Projects-style workspaces: `$FREEHAND_HOME/projects/<slug>` now holds an immutable `project:<slug>` memory scope,
  `instructions.md` and a shared `knowledge/` directory. The web sidebar creates Projects and independent Threads,
  and a Memory / Knowledge workbench panel edits core.md, world-book entries, instructions and knowledge files with
  user actor history. `scripts/smoke_aelios_harness.py` exercises Project -> Thread -> read_image folding ->
  /handoff -> /remember offline.

### Fixed
- Keyword memory notes are now removed without shifting the current image turn out of range, so direct attachments
  are folded to placeholders instead of leaving base64 in the transcript.
- Manual `/remember` now waits behind an in-process background memory sidechain, and runtime lock or sidechain
  failures surface as controlled command errors.
- Automatic and overflow handoff now rebase current-turn image tracking, so an attached image or `read_image` result
  from the same turn is folded to its placeholder instead of leaving base64 in the transcript.
- Background automatic memory no longer makes the Controller report its own session lock as another window; new
  messages and handoff/remember commands wait for the in-process sidechain instead of being rejected.
- Headless `-p --resume` persists the every-N memory counter and runs a due remember pass synchronously before exit.
- Memory panel entry updates enforce the same global-or-current-project scope boundary as entry creation.
- Failed, cancelled and interrupted turns now fold prepared images to their stable placeholders before the next
  request, and `/handoff` refuses to fold a memory note without a real exchange.
- Model memory tools and the `/remember` sidechain are confined to the session's `global` plus current project scope;
  cross-project reads and writes are rejected at the tool boundary.
- Headless runs now receive project instructions/knowledge and the same automatic memory injection, dehydrated
  archive and every-N remember lifecycle as interactive sessions.
- The every-N-turns remember pass now runs from the background idle timer instead of blocking the completed turn.
- Background job ownership now requires matching concrete process start identities; missing or bare PID fallbacks are
  treated as unknown rather than proof that a recycled process is the original job.
- Idle memory timers are cancelled when a session's controller or server closes, and late callbacks safely do nothing
  if their session directory has already been removed.
- The local web server accepts the page's simultaneous script and style requests reliably, avoiding partially loaded
  pages after a reload under load.
- Web settings now apply notification preference updates as soon as saving completes, even if Settings is closed before
  the request finishes.

## [0.1.0] - 2026-12-01

The first public release.

### Added
- An agent harness that leaves the decisions to the model: a runtime description of about 200 words, one `bash` tool
  whose timeout the model sets, and a transcript (`transcript.json`) the model edits to manage its own context. The
  model sees its context size, tokens, cost and elapsed time after every turn.
- Providers: ChatGPT sign-in (Plus or Pro), OpenAI, Anthropic, and OpenAI-compatible services and gateways, with
  presets for OpenRouter, Gemini, DeepSeek, Kimi, Qwen, Z.ai, MiniMax, xAI, Groq and Mistral; `freehand check` tests
  any of them.
- A terminal interface: streaming Markdown, interrupt and steering, sessions and resume, per-turn undo, model
  switching, cost and context display, and HTML export.
- Headless runs (`freehand -p`) with activity on stderr and the final summary on stdout.
- `freehand web`: the same sessions in a browser, with a workbench for files, changes, Git, worktrees, a terminal,
  bundled model brand icons, streamed reply images, and a web preview.
- A beta desktop app (Electron, identifier `com.microsoft.freehand`) around the browser interface, built from source
  (macOS Apple Silicon/Intel and Linux x64; Node 22.12 or later; native Windows coming soon).
- Skills, your own slash commands, `freehand mcp` for MCP servers reached from bash, and a `pre_bash` hook that can
  refuse a command.
- Folder trust: `AGENTS.md`, `CLAUDE.md` and project skills are loaded only in a folder you have trusted.
- Progress updates (on by default in interactive sessions, off in headless runs), optional fixed-threshold context
  compaction and optional next-question suggestions (off by default).
- Installation from GitHub source via `install.sh` and `freehand update` while PyPI publication is pending.
- English and Simplified Chinese READMEs (`README.md`, `README.zh-CN.md`) and third-party license notices
  (`THIRD_PARTY_NOTICES.md`).

### Security
- Freehand has no sandbox and no approval prompt: commands run with your permissions. See the
  [security model](docs/security.md), and [docs/container.md](docs/container.md) to run it in a container.
- Shared macOS/Linux tests, browser tests, Python 3.9 runtime checks, install checks, pinned workflow actions and
  desktop dependency audits gate PyPI and desktop releases.
