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
- New interactive sessions also maintain an Aelios Lite compatible white-box memory vault under
  `$FREEHAND_HOME/memory`. Core and entries stay as readable Markdown with a SQLite FTS5 trigram index, project-scoped
  constant/keyword context is injected automatically, and visible chat is archived without provider fingerprints.
  Native `list_entries`, `recall`, `get_entry`, `search_chat`, `write_entry`, `edit_entry`, and `edit_core` tools are
  available to the model. `/remember`, a six-turn automatic check, and an idle check ask the same model to write
  durable decisions through an isolated sidechain.

### Fixed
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
