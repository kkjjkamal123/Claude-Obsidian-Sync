# Claude Obsidian Sync

Your Claude Code history, as an Obsidian vault you can browse, search and link.

`sync_vault.py` reads every session transcript and memory file Claude Code keeps on disk and turns them
into clean, linked notes: one per conversation, one per project, and a dashboard that ties them together.
It is a single Python file with no dependencies, it redacts secrets before anything reaches the vault, and
it keeps everything you write: your own notes are left alone, and edits to generated notes are saved.

## What you get

| Path | Contents |
|:--|:--|
| `Home.md` | Dashboard: every project, recent sessions, tool usage |
| `Projects/<project>.md` | Stats, memory index, session table, most-touched files |
| `Sessions/<project>/<date> <title>.md` | One note per conversation: your prompts, Claude's replies, tool calls folded into one line per turn |
| `Memory/<project>/*.md` | Claude's memory files, tagged and redacted |
| `Meta/` | How the vault works, sync log |

Notes carry Obsidian properties (`prompts`, `tool_calls`, `tokens_out`, `branch`) and tags
(`claude/session`, `project/<name>`), and the graph view comes colour-coded by note type.

Sessions stay readable: tool results, thinking blocks, subagent transcripts, background-task
notifications and `!` shell output are left out, and context-compaction summaries fold into a callout.

## Quick start

Python 3.9 or newer, standard library only.

```sh
git clone https://github.com/kkjjkamal123/Claude-Obsidian-Sync.git
cd Claude-Obsidian-Sync
python3 sync_vault.py --dry-run    # preview every note it would create or update
python3 sync_vault.py              # build or refresh the vault
```

Then open the `ClaudeVault` folder in Obsidian (**Open folder as vault**).

A run tells you exactly what happened:

```
Synced ~/Claude-Obsidian-Sync/ClaudeVault
  99 sessions in 38 projects · 2 parsed, 23 unchanged, 74 kept from earlier syncs · 0.1s
  1 note created, 3 updated
  + Sessions/mysite/2026-12-15 Add a dark mode toggle.md
  ~ Projects/mysite.md
  ~ Home.md
```

## Options

| Flag | Default | |
|:--|:--|:--|
| `--vault PATH` | `ClaudeVault/` next to the script, or `$CLAUDE_VAULT` | Vault to write |
| `--claude-dir PATH` | `~/.claude/projects`, or `$CLAUDE_PROJECTS_DIR` | History to read |
| `--full` | off | Re-parse every transcript instead of only the changed ones |
| `--dry-run`, `-n` | off | List every note it would create or update; write nothing |
| `--quiet`, `-q` | off | Print only problems (ideal for hooks) |
| `--version` | | |

`$CLAUDE_PROJECTS_ROOT` (default `~/Documents/Projects/Claude`) is trimmed from project names, so
`-Users-me-Documents-Projects-Claude-mysite` files under `mysite`.

## Fast on any history

- **Incremental.** Transcripts whose size and modification time are unchanged are skipped, and so are
  transcripts known to hold no conversation. A sync after a session takes a fraction of a second.
- **Every core on big jobs.** A first sync, `--full` or a parser upgrade parses transcripts in parallel and
  streams the results in order. A 5 GB synthetic history of 1,500 sessions syncs in 17 seconds on a 10-core
  Mac that is busy with other work, and an unchanged re-run of it finishes in 0.1 seconds.
- **Cheap redaction.** Each secret pattern runs only on text that contains its prefix.

## Safety guarantees

- Nothing in the vault is ever deleted.
- A note is only replaced if this script generated it (its frontmatter has a `claude/...` tag). A
  hand-written note with a clashing name is left alone and reported.
- Edits you make to a generated note are kept: when the sync refreshes that note, your version is saved in
  `Meta/Edited notes/` first (with secrets redacted).
- A session keeps its one note, even if its title changes, its project folder moves or the cache is lost.
  Rename a session note inside its folder and the sync follows the new name. Two sessions never share a note.
- Links in Home and the project notes always lead to the right note, also when two projects have a note of
  the same name.
- Sessions whose transcript is gone (another machine, or cleaned up by Claude Code) stay listed in Home
  and their project note.
- Writes are atomic (temp file plus rename), never follow a symlink and never land outside the vault.
- Damaged lines in a transcript are skipped and the rest of it is kept. A transcript that cannot be read at
  all is reported and retried next run; the rest of the sync completes.
- One sync at a time: a PID-aware lock in `.sync/sync.lock`, only taken over if its owner has exited.

## Secret redaction

Secrets are replaced with `«redacted-secret»` in prompts, replies, titles, artifact links and memory files
before anything is written. Covered formats:

- **AI services:** Anthropic and OpenAI (`sk-`, `sk-proj-`), Google (`AIza`, `AQ.`), xAI, Groq, NVIDIA,
  Hugging Face, Perplexity, Replicate, ElevenLabs, Tavily, Firecrawl, Meko
- **Cloud and services:** AWS key IDs, Google OAuth, DigitalOcean, Vercel, Netlify, Supabase, Neon, Stripe
  keys and webhook secrets, Shopify, Twilio, SendGrid, Resend, Sentry, HashiCorp Vault
- **Code and work tools:** GitHub, GitLab, npm, PyPI, Docker Hub, Atlassian, Linear, Notion, Figma, Postman
- **Chat:** Slack tokens and webhooks, Discord webhooks, Telegram bot tokens
- **Credentials:** PEM and PGP private keys (including ones cut off mid-paste), age keys, JWTs, `Bearer` and
  `Basic` authorization headers, cookies, `user:password@` and `token@` in URLs, `curl -u user:password`
- **Named values:** `NAME=value`, `"name": "value"` (also as escaped JSON) and `--name value` whose name
  mentions an API key, access key, private key, secret, token, credential or password; `SOMETHING_KEY=` and
  `SOMETHING_PASS=`; and "the password is ..." in a sentence

When an update adds formats, the next sync applies them to every note already in the vault, including notes
whose transcript is gone.

The suite in `tests/` checks every format in several surroundings, checks that everyday prose and code
pass through untouched, and checks end to end that a key never lands anywhere in the vault. Redaction is
pattern-based, so keep the vault private like the history it comes from.

## Sync automatically

Add a `SessionEnd` hook to `~/.claude/settings.json` (merge it into the existing `hooks` object):

```json
"SessionEnd": [
  {"hooks": [{"type": "command",
              "command": "python3 /path/to/Claude-Obsidian-Sync/sync_vault.py --quiet"}]}
]
```

The lock makes overlapping runs safe. Run `/hooks` in Claude Code to confirm it loaded.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

70 tests, all in temporary directories: the real vault and `~/.claude` are never touched.

## Releases

Each [release](https://github.com/kkjjkamal123/Claude-Obsidian-Sync/releases) attaches `sync_vault.py`
as a single download. See [CHANGELOG.md](CHANGELOG.md) for what changed in each version.
