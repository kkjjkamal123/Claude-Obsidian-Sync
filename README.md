# Claude Obsidian Sync

Your Claude Code history, as an Obsidian vault you can browse, search and link.

`sync_vault.py` reads every session transcript and memory file Claude Code keeps on disk and turns them
into clean, linked notes: one per conversation, one per project, and a dashboard that ties them together.
It is a single Python file with no dependencies, it redacts secrets before anything reaches the vault, and
it never deletes or overwrites a note you wrote yourself.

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
  streams the results in order. A 4.8 GB synthetic history of 1,500 sessions syncs in under 4 seconds on a
  10-core Mac, and an unchanged re-run of it finishes in under 0.1 seconds.
- **Cheap redaction.** Each secret pattern runs only on text that contains its prefix.

## Safety guarantees

- Nothing in the vault is ever deleted.
- A note is only replaced if this script generated it (its frontmatter has a `claude/...` tag). A
  hand-written note with a clashing name is left alone and reported.
- A session keeps its note name forever, even if its title changes or the cache is lost. Two sessions
  never share a note.
- Sessions whose transcript is gone (another machine, or cleaned up by Claude Code) stay listed in Home
  and their project note.
- Writes are atomic (temp file plus rename), never follow a symlink and never land outside the vault.
- One transcript the parser cannot read is reported and retried next run; the rest of the sync completes.
- One sync at a time: a PID-aware lock in `.sync/sync.lock`, only taken over if its owner has exited.

## Secret redaction

Secrets are replaced with `«redacted-secret»` in prompts, replies, titles, artifact links and memory files
before anything is written. Covered formats:

- **API keys:** Anthropic and OpenAI (`sk-`, `sk-proj-`), Meko (`mko_`), NVIDIA (`nvapi-`), Hugging
  Face (`hf_`), Groq (`gsk_`), Google (`AIza`, `ya29.`), Stripe (`sk_live_`, `rk_test_`), SendGrid,
  Supabase (`sbp_`), AWS key IDs (`AKIA`, `ASIA`)
- **Code hosting:** GitHub (`ghp_`, `gho_`, `github_pat_` and the rest), GitLab (`glpat-`), npm (`npm_`)
- **Chat:** Slack tokens and webhooks, Discord webhooks, Telegram bot tokens
- **Credentials:** PEM private keys (including ones cut off mid-paste), JWTs, `Bearer` and `Basic`
  authorization headers, `user:password@` in URLs
- **Named values:** any `NAME=value` or `"name": "value"` whose name mentions an API key, access key,
  private key, secret, token, credential or password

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

50 tests, all in temporary directories: the real vault and `~/.claude` are never touched.

## Releases

Each [release](https://github.com/kkjjkamal123/Claude-Obsidian-Sync/releases) attaches `sync_vault.py`
as a single download. See [CHANGELOG.md](CHANGELOG.md) for what changed in each version.
