# Changelog: sync_vault.py

## 1.2.0 (2026-12-08)

### Fixes
- **A Meko API key pasted into a prompt was copied into the vault.** Redaction now also covers Meko
  (`mko_`), NVIDIA (`nvapi-`), Hugging Face (`hf_`), OpenAI project keys (`sk-proj-...`, which contain
  dashes), AWS temporary key IDs (`ASIA`), `user:password@` in URLs, and prefixed names such as
  `AWS_SECRET_ACCESS_KEY=` or `OPENAI_API_KEY=` (the old rule only matched a bare `secret=`/`api_key=`).
- **Output tokens were counted about three times over.** Claude Code writes one line per content block
  (thinking, text, tool call), each repeating the message's usage. Tokens are now counted once per message.
- **Harness messages showed up as things you said:** image-path notes and command caveats (`isMeta`),
  background-task notifications, and the stdout/stderr of `!` shell commands (which can hold environment
  dumps). They are dropped. API error lines are no longer shown as Claude's reply or "Final result".
- **Context-compaction summaries were shown as a huge user prompt** and counted as one. They are now a
  folded "Context compacted" callout.
- Slash commands without `<command-args>` left raw `<command-name>` tags in the note.
- Titles set with `/rename` (`custom-title`) now win over the AI-generated title.
- Project folders are matched case-insensitively, so `~/Documents/Projects/claude/x` files under `x`.
- The cache is written before the size/mtime state, so a crash between the two costs a re-parse instead
  of leaving a stale session entry.
- Sessions parsed by an older version are re-parsed once (the state records a parser version), so
  existing notes pick up these fixes. Note names do not change.

### Added
- `README.md`. Test suite: 37 tests.

## 1.1.0 (2026-11-06)

The script had no version before this; that state is treated as 1.0.0.

### Data-loss fixes
- **A new session could overwrite an older session's note.** Note names were only de-duplicated among
  sessions parsed in the same run, so a new session with the same date and title as an already-synced one
  was written over the older note. Every known note is now claimed up front. If earlier runs had already
  given two sessions the same name, the note keeps the session it actually contains (matched by
  `session_id`) and the other session is renamed.
- **Sessions disappeared from Home and project notes when their transcript was missing.** This vault was
  built on Windows. Run on this Mac, the old script would have rebuilt `Home.md` and every project note
  from the Mac transcripts alone, dropping the 54 Windows-era sessions (and their memories) from the
  indexes. Sessions and memory notes from earlier syncs now stay listed, whether their source is on
  another machine or was cleaned up. Their notes are never touched.
- **Hand-written notes could be overwritten.** A note is now only replaced if this script generated it
  (its frontmatter has a `claude/...` tag). Anything else with a clashing name is left alone and reported.
- **Same-named memories overwrote each other**, and a Mac memory could overwrite a same-named memory note
  from the other machine. Memory notes now record which source file owns them (`.sync/memories.json`).
  A clash gets a suffixed name instead.
- **Note names changed when a session's title changed** (for example when an AI title arrived later),
  leaving a stale duplicate. A session keeps the note name it was first given, also under `--full`. If the
  cache is lost, a session reuses its own note (matched by `session_id`) instead of duplicating it.
- **Non-atomic writes.** A crash or full disk mid-write could leave a truncated note. All writes now go
  through a temp file plus rename.

### Safety
- Writes never follow a symlinked note and never land outside the vault, even through a symlinked folder.
  Names are stripped of path separators and control characters and capped at 200 bytes.
- The lock is now PID-aware. A lock is only taken over if its owner process is dead (the old rule stole
  any lock older than 5 minutes, even from a sync still running), and a run only removes its own lock.
  On Windows the liveness check uses `OpenProcess`, because `os.kill(pid, 0)` there terminates the process.
- The lock is taken on the vault actually being written. `--vault=PATH` used to lock the default vault
  while writing another.
- Memory files are now redacted like transcripts (they were copied verbatim). Redaction also covers PEM
  private keys and `Bearer` tokens.

### Portability
- The default vault is the `ClaudeVault` folder next to the script (or `$CLAUDE_VAULT`). It used to be a
  hard-coded Windows path, which on macOS and Linux created a directory literally named
  `C:\CLAUDE PROJECTS\OBSIDIAN` inside the current directory.
- macOS/Linux project folders get readable names (`-Users-me-Documents-Projects-Claude-mysite` →
  `mysite`). Set the root with `$CLAUDE_PROJECTS_ROOT`. Windows names are unchanged, so existing notes
  keep their names, and the same project from both machines shares one project note.

### Added
- `--dry-run` / `-n`: lists every file that would be created or updated and writes nothing, not even the
  lock or the sync log.
- `--claude-dir PATH` (or `$CLAUDE_PROJECTS_DIR`) to read history from somewhere else. `--version`.
- Home's "Last active" uses each project's latest activity, not the start of its latest session.
- Test suite, standard library only: `python3 -m unittest discover -s tests -v` (29 tests, all in temp
  directories).
