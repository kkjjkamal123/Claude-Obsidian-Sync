# Changelog: sync_vault.py

## 1.4.0 (2026-12-23)

### Stronger redaction
- **28 more key formats**, among them xAI, Google AI Studio (`AQ.`), Supabase (`sb_secret_`), Slack app tokens,
  Stripe webhook secrets, PyPI, Docker Hub, DigitalOcean, Vercel, Notion, Atlassian, Sentry, HashiCorp Vault
  and Twilio, plus PGP private key blocks.
- Secrets in more places: escaped JSON (`\"api_key\": \"...\"`), `SOMETHING_KEY=` and `SOMETHING_PASS=`,
  `--password value`, `curl -u user:password`, cookies, `://:password@` and `://token@` in URLs, quoted
  passwords with any punctuation, and "the password is ..." in a sentence.
- **Notes whose transcript is gone are redacted too.** The first sync after an update goes over every
  generated note in the vault; before, only sessions still on disk picked up new formats.
- Mentioning a `BEGIN PRIVATE KEY` line in a sentence no longer removes the rest of the message.

### Nothing you write is lost
- **Edits to a generated note used to be overwritten without a word** the next time its session, memory or
  project changed. Your version is now saved in `Meta/Edited notes/` first.
- A session whose note you made your own (by removing its tags) stays listed in Home and its project.

### One note per session
- A renamed session note is followed; it used to get a second copy under the old name.
- A moved project folder, or a lost cache together with a changed title, no longer creates a second note.
- A lost `cache.json` is rebuilt from the notes in the vault, so sessions whose transcript is gone stay listed.

### Links and layout
- Links in Home and project notes use the note's path, so memory notes of the same name in two projects each
  open their own. Titles with `|` or brackets no longer break the link, and a session whose note you deleted
  is listed by name without a dead link.
- A code block cut off by truncation or an interrupted reply is closed, so the rest of the note renders normally.
- Memory files with inline `tags: [a, b]` get one merged tag list instead of a second `tags` property.

### More robust
- **Half an emoji in a transcript stopped every sync** with a `UnicodeEncodeError`; it is now replaced with `?`.
- A deeply nested damaged line or an odd message id is skipped instead of losing the whole session.
- If the system kills a worker process (out of memory), the sync continues one transcript at a time.
- "Vault is up to date" is shown whenever only the time stamp on Home moved.

### Notes
- Sessions are re-parsed once after the update. Note names do not change.
- 20 more tests (70 in all).

## 1.3.0 (2026-12-15)

### Faster
- **First syncs and `--full` use every core.** Transcripts are parsed in parallel worker processes and
  streamed back in order. A 4.8 GB, 1,500-session history now syncs in 3.8 s instead of 22.2 s; a
  `--full` dry run of a real 290 MB history takes 0.25 s instead of 0.6 s.
- **Redaction is twice as cheap.** Each secret pattern runs only on text that contains its prefix, and the
  noise filters run only on text that can contain a tag.
- **Empty transcripts are skipped once known.** A transcript with no conversation in it used to be
  re-parsed on every run.

### Stronger redaction
- New formats: GitLab (`glpat-`), Stripe (`sk_live_`, `rk_test_`), npm (`npm_`), Groq (`gsk_`), Google
  OAuth (`ya29.`), SendGrid, Telegram bot tokens, Slack and Discord webhooks, `Authorization: Basic`.
- Passwords are caught at 6+ characters and with punctuation (`DB_PASSWORD=Sup3r$ecret!`); other named
  secrets accept `. ~ ! @ # $ % ^ & * =` in their value. Access keys, private keys and credentials count as
  secret names too.
- A PEM private key cut off before its `END` line is redacted to the end of the message.
- Memory descriptions are redacted before they are copied into the project note, and artifact links are
  redacted too.
- Sessions are re-parsed once so existing notes pick up the stronger redaction. Note names do not change.

### Clearer output
- A run prints where it synced, how many sessions were parsed, unchanged or kept, the time taken, and each
  note it created (`+`) or updated (`~`), or "Vault is up to date". Bookkeeping files stay out of the list.
- `-q` is short for `--quiet`.

### More robust
- One transcript the parser cannot handle is reported and retried next run; the rest of the sync completes.
- Records of an unexpected shape (non-object lines, a string `message`, non-text blocks) are skipped.
- An unreadable project folder is reported instead of stopping the sync.
- A full disk or read-only vault ends with a one-line message, and Ctrl-C exits cleanly; finished notes
  are kept and the next run picks up the rest.
- Output never fails on a console that cannot show a character.

### Added
- 13 tests (50 in all): every redaction format in several surroundings, prose and code that must pass
  through untouched, redaction idempotence, end-to-end checks for memory descriptions and artifact links,
  odd records, a failing transcript, parallel parsing and the CLI report.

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
